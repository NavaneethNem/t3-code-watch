"""Outbound transport for the watch's encrypted requests."""

import asyncio
import base64
import binascii
import hashlib
import http.client
import json
import logging
import re
import secrets
import ssl
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .credentials import HEX, tls_files
from .host import write_private

LOG = logging.getLogger("t3-watch-bridge")
REQUEST_CONTEXT = b"t3-watch-relay:v1:request"
RESPONSE_CONTEXT = b"t3-watch-relay:v1:response"
ACCESS_CONTEXT = b"t3-watch-relay:v1:access\0"
MAX_REQUEST = 4096
MAX_RESPONSE = 1_048_000
CLOCK_WINDOW = 120
ROUTES = {
    "/v1/pair": "POST",
    "/v1/state": "GET",
    "/v1/approvals/decision": "POST",
    "/v1/threads/permissions": "POST",
    "/v1/threads/model": "POST",
}
FRAME_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\Z")
OAEP = padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None)


def load_key(directory):
    key = serialization.load_pem_private_key((directory / "relay.key").read_bytes(), password=None)
    if not isinstance(key, rsa.RSAPrivateKey) or key.key_size != 3072:
        raise ValueError("Incorrect relay key.")
    return key


def public_der(key):
    return key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)


def client_access(key_der):
    return hashlib.sha256(ACCESS_CONTEXT + key_der).hexdigest()


def relay_settings(directory):
    path = directory / "relay.json"
    if path.exists():
        settings = json.loads(path.read_text(encoding="utf-8"))
        if not HEX.fullmatch(settings["host_access"]):
            raise ValueError("Incorrect relay access key.")
        if settings.get("endpoint"):
            settings["endpoint"] = normalize_endpoint(settings["endpoint"])
        return settings
    return None


def normalize_endpoint(address):
    url = urlsplit(address)
    if (url.scheme != "https" or not url.hostname or url.username is not None
            or url.password is not None or url.path not in ("", "/") or url.query or url.fragment
            or url.port not in (None, 443) or not re.fullmatch(r"[A-Za-z0-9.-]+", url.hostname)):
        raise ValueError("Use the public HTTPS relay origin.")
    return f"https://{url.hostname}"


def prepare(directory, bindings):
    key_file = directory / "relay.key"
    if not key_file.exists():
        key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
        flags = serialization.PrivateFormat.PKCS8
        with key_file.open("xb") as handle:
            handle.write(key.private_bytes(serialization.Encoding.PEM, flags, serialization.NoEncryption()))
        key_file.chmod(0o600)
    settings = relay_settings(directory)
    if settings is None:
        settings = {"host_access": secrets.token_hex(32)}
        write_private(directory / "relay.json", settings)
    write_private(Path(bindings), {
        "WATCH_HOST_ACCESS": settings["host_access"],
        "WATCH_CLIENT_ACCESS": client_access(public_der(load_key(directory))),
    })


def relay_pairing_fields(directory, settings):
    der = public_der(load_key(directory))
    return {"endpoint": settings["endpoint"], "relay_key": base64.urlsafe_b64encode(der).decode("ascii").rstrip("=")}


class Relay:
    def __init__(self, directory, settings, address):
        self.key = load_key(directory)
        self.endpoint = settings["endpoint"]
        self.host_access = settings["host_access"]
        self.address = ("127.0.0.1" if address[0] == "0.0.0.0" else address[0], address[1])
        cert, _ = tls_files(directory)
        self.local_tls = ssl.create_default_context(cafile=str(cert))
        self.local_tls.check_hostname = False
        self.replays = {}
        self.guard = threading.Lock()

    def start(self):
        threading.Thread(target=lambda: asyncio.run(self.run()), name="t3-watch-relay", daemon=True).start()

    def mark(self, ident, now):
        with self.guard:
            self.replays = {key: cutoff for key, cutoff in self.replays.items() if cutoff > now}
            if ident in self.replays or len(self.replays) >= 4096:
                return False
            self.replays[ident] = now + CLOCK_WINDOW * 2
            return True

    def exchange(self, packet):
        if not 414 <= len(packet) <= MAX_REQUEST or packet[0] != 1:
            return None
        try:
            aes = AESGCM(self.key.decrypt(packet[1:385], OAEP))
            plaintext = aes.decrypt(packet[385:397], packet[397:], REQUEST_CONTEXT)
            request = json.loads(plaintext)
            if not isinstance(request, dict):
                return None
            ident = request.get("id")
            issued = request.get("ts")
            path = request.get("path")
            token = request.get("token")
            body = request.get("body")
            if (not isinstance(ident, str) or not FRAME_ID.fullmatch(ident) or type(issued) is not int
                    or not isinstance(path, str) or path not in ROUTES or not isinstance(token, str)
                    or not HEX.fullmatch(token) or (body is not None and not isinstance(body, dict))):
                return None
            now = int(time.time())
            if abs(now - issued) > CLOCK_WINDOW or not self.mark(ident, now):
                return self.seal(aes, ident, 409, {"error": "Request expired or already received."})
        except (ValueError, TypeError, UnicodeError, InvalidTag, RecursionError):
            return None

        connection = http.client.HTTPSConnection(*self.address, timeout=11, context=self.local_tls)
        try:
            raw = None if body is None else json.dumps(body, separators=(",", ":"))
            connection.request(ROUTES[path], path, raw, {
                "Authorization": "Bearer " + token, "Content-Type": "application/json",
            })
            response = connection.getresponse()
            status = response.status
            payload = response.read(MAX_RESPONSE)
            data = json.loads(payload)
            if not isinstance(data, dict):
                raise ValueError("Invalid local response.")
        except (OSError, ValueError, http.client.HTTPException):
            status, data = 502, {"error": "The watch bridge could not reach T3 Code."}
        finally:
            connection.close()
        return self.seal(aes, ident, status, data)

    @staticmethod
    def seal(aes, ident, status, data):
        raw = json.dumps({"id": ident, "status": status, "data": data}, ensure_ascii=True, separators=(",", ":")).encode()
        if len(raw) > MAX_RESPONSE:
            raw = json.dumps({"id": ident, "status": 502, "data": {"error": "The bridge response is too large."}}).encode()
        nonce = secrets.token_bytes(12)
        return b"\x01" + nonce + aes.encrypt(nonce, raw, RESPONSE_CONTEXT)

    async def respond(self, socket, message):
        try:
            obj = json.loads(message)
            ident = obj["id"]
            if not FRAME_ID.fullmatch(ident):
                return
            request = base64.b64decode(obj["request"], validate=True)
            response = await asyncio.to_thread(self.exchange, request)
            data = base64.b64encode(response).decode("ascii") if response else ""
            await socket.send_json({"id": ident, "response": data})
        except (TypeError, KeyError, ValueError, binascii.Error, aiohttp.ClientError, ConnectionError):
            pass

    async def run(self):
        delay = 1
        trace = aiohttp.TraceConfig()

        async def block_redirect(*_):
            raise ValueError("Unexpected relay redirect.")

        trace.on_request_redirect.append(block_redirect)
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=10, sock_read=15)
        async with aiohttp.ClientSession(timeout=timeout, trace_configs=[trace]) as session:
            while True:
                pending = set()
                try:
                    async with session.ws_connect(
                        self.endpoint + "/host", headers={"Authorization": "Bearer " + self.host_access},
                        heartbeat=25, max_msg_size=6000, compress=0,
                    ) as socket:
                        LOG.info("Remote watch relay connected")
                        delay = 1
                        async for message in socket:
                            if message.type == aiohttp.WSMsgType.TEXT and len(pending) < 12:
                                task = asyncio.create_task(self.respond(socket, message.data))
                                pending.add(task)
                                task.add_done_callback(pending.discard)
                except (ValueError, OSError, aiohttp.ClientError, asyncio.TimeoutError) as exc:
                    LOG.info("Remote watch relay reconnecting (%s)", type(exc).__name__)
                finally:
                    if pending:
                        await asyncio.gather(*pending, return_exceptions=True)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30)
