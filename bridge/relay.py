"""Outbound transport for the watch's encrypted requests."""

import asyncio
import base64
import binascii
import hashlib
import http.client
import json
import logging
import random
import re
import secrets
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .credentials import HEX
from .host import write_private
from .server import MAX_REQUEST as MAX_BODY, error, route_method

LOG = logging.getLogger("t3-watch-bridge")
REQUEST_CONTEXT = b"t3-watch-relay:v1:request"
RESPONSE_CONTEXT = b"t3-watch-relay:v1:response"
ACCESS_CONTEXT = b"t3-watch-relay:v1:access\0"
MAX_REQUEST = 4096
MAX_RESPONSE = 1_048_000
CLOCK_WINDOW = 120
MAX_REPLAYS = 4096
STABLE_CONNECTION_SECONDS = 60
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
        host_access = settings.get("host_access")
        if not isinstance(host_access, str) or not HEX.fullmatch(host_access):
            raise ValueError("Incorrect relay access key.")
        for key in ("client_access", "pending_client_access"):
            if key in settings:
                value = settings[key]
                if not isinstance(value, str) or not HEX.fullmatch(value):
                    raise ValueError("Incorrect relay client access key.")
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
    access = settings.get("client_access") or settings.get("pending_client_access")
    if access is None:
        access = settings["pending_client_access"] = secrets.token_hex(32)
        write_private(directory / "relay.json", settings)
    write_private(Path(bindings), {
        "WATCH_HOST_ACCESS": settings["host_access"],
        "WATCH_CLIENT_ACCESS": access,
    })


def set_endpoint(directory, url):
    """Save the normalized relay endpoint and promote any staged client secret."""
    settings = relay_settings(directory)
    if settings is None:
        raise ValueError("Prepare relay credentials before setting the URL.")
    settings["endpoint"] = normalize_endpoint(url)
    pending = settings.pop("pending_client_access", None)
    if pending and not settings.get("client_access"):
        settings["client_access"] = pending
    write_private(directory / "relay.json", settings)
    return settings


def relay_pairing_fields(directory, settings):
    der = public_der(load_key(directory))
    fields = {"endpoint": settings["endpoint"], "relay_key": base64.urlsafe_b64encode(der).decode("ascii").rstrip("=")}
    if settings.get("client_access"):
        fields["relay_access"] = settings["client_access"]
    return fields


def relay_reachable(directory, settings):
    """Check the public relay and host by sending a deliberately unpaired read."""
    key = load_key(directory).public_key()
    access = settings.get("client_access") or client_access(key.public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo,
    ))
    ident = str(uuid.uuid4())
    raw = json.dumps({"id": ident, "ts": int(time.time()), "path": "/v1/state",
                      "token": secrets.token_hex(32)}).encode()
    material = secrets.token_bytes(32)
    aes = AESGCM(material)
    nonce = secrets.token_bytes(12)
    packet = b"\x01" + key.encrypt(material, OAEP) + nonce + aes.encrypt(nonce, raw, REQUEST_CONTEXT)
    host = urlsplit(settings["endpoint"]).hostname
    conn = http.client.HTTPSConnection(host, timeout=5)
    try:
        conn.request("POST", "/v1/rpc", packet, {
            "Authorization": "Bearer " + access,
            "Content-Type": "application/octet-stream",
            "User-Agent": "T3-Code-Watch/1.2.0",
        })
        response = conn.getresponse()
        if response.status != 200:
            return False
        reply = response.read(4096)
        if len(reply) < 29 or reply[0] != 1:
            return False
        result = json.loads(aes.decrypt(reply[1:13], reply[13:], RESPONSE_CONTEXT))
        return isinstance(result, dict) and result.get("id") == ident and result.get("status") == 401
    except (OSError, ValueError, InvalidTag, http.client.HTTPException):
        return False
    finally:
        conn.close()


class Relay:
    def __init__(self, bridge, settings):
        self.bridge = bridge
        self.key = load_key(bridge.credentials.directory)
        self.endpoint = settings["endpoint"]
        self.host_access = settings["host_access"]
        self.replays = {}
        self.guard = threading.Lock()

    def start(self):
        threading.Thread(target=lambda: asyncio.run(self.run()), name="t3-watch-relay", daemon=True).start()

    def mark(self, ident):
        now = time.monotonic()
        with self.guard:
            while self.replays:
                oldest = next(iter(self.replays))
                if self.replays[oldest] > now:
                    break
                del self.replays[oldest]
            if ident in self.replays:
                return error(409, "Relay request already received.", "relay_replay")
            if len(self.replays) >= MAX_REPLAYS:
                return error(503, "Relay is busy. Refresh and try again.", "relay_busy")
            self.replays[ident] = now + CLOCK_WINDOW * 2
        return None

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
                    or not isinstance(path, str) or not isinstance(token, str)
                    or not HEX.fullmatch(token) or (body is not None and not isinstance(body, dict))):
                return None
            method = route_method(path)
            if method is None:
                return None
            now = int(time.time())
            if abs(now - issued) > CLOCK_WINDOW:
                return self.seal(aes, ident, 422, {
                    "error": "The watch time differs from the host. Check the watch clock.",
                    "code": "relay_clock_skew",
                    "server_time": now,
                })
            if body is not None and len(json.dumps(body, separators=(",", ":")).encode()) > MAX_BODY:
                return self.seal(aes, ident, 400, {"error": "Invalid request."})
        except (ValueError, TypeError, UnicodeError, InvalidTag, RecursionError):
            return None

        try:
            status, data = self.bridge.handle(
                method, path, token, body,
                before_write=(lambda: self.mark(ident)) if method == "POST" else None,
            )
        except Exception as exc:
            LOG.warning("Relay dispatch failed (%s)", type(exc).__name__)
            status, data = error(503, "The watch bridge could not process this request.", "relay_dispatch_unavailable")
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
                connected_at = None
                try:
                    async with session.ws_connect(
                        self.endpoint + "/host", headers={"Authorization": "Bearer " + self.host_access},
                        heartbeat=25, max_msg_size=6000, compress=0,
                    ) as socket:
                        LOG.info("Remote watch relay connected")
                        connected_at = time.monotonic()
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
                if connected_at is not None and time.monotonic() - connected_at >= STABLE_CONNECTION_SECONDS:
                    delay = 1
                await asyncio.sleep(delay + random.uniform(0, 0.2 * delay))
                delay = min(delay * 2, 30)
