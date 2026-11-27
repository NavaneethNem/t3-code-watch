import asyncio
import base64
import hashlib
import json
import secrets
import ssl
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path

import aiohttp
from aiohttp import web
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from bridge.approvals import StaleApproval, UnsupportedDecision
from bridge.credentials import Credentials, tls_files
from bridge.relay import (
    ACCESS_CONTEXT,
    CLOCK_WINDOW,
    REQUEST_CONTEXT,
    RESPONSE_CONTEXT,
    Relay,
    client_access,
    normalize_endpoint,
    prepare,
    relay_pairing_fields,
    relay_settings,
)
from bridge.server import Bridge, Server
from tests.test_bridge import FakeApprovals, FakeUsage

OAEP = padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None)


def seal_packet(public_key, path, token, body=None, *, ident=None, ts=None, aad=REQUEST_CONTEXT):
    ident = ident or str(uuid.uuid4())
    ts = int(time.time()) if ts is None else ts
    payload = {"id": ident, "ts": ts, "path": path, "token": token}
    if body is not None:
        payload["body"] = body
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    aes_key = secrets.token_bytes(32)
    nonce = secrets.token_bytes(12)
    wrapped = public_key.encrypt(aes_key, OAEP)
    ciphertext = AESGCM(aes_key).encrypt(nonce, raw, aad)
    return ident, aes_key, b"\x01" + wrapped + nonce + ciphertext


def unseal_reply(aes_key, reply, *, aad=RESPONSE_CONTEXT):
    assert len(reply) >= 29 and reply[0] == 1
    plain = AESGCM(aes_key).decrypt(reply[1:13], reply[13:], aad)
    return json.loads(plain)


class RelayTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.dir = Path(directory.name)
        self.credentials = Credentials(self.dir)
        cert, key = tls_files(self.dir, create=True)
        self.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.tls.load_cert_chain(cert, key)
        self.bindings_path = self.dir / "bindings.json"
        prepare(self.dir, self.bindings_path)
        self.bindings = json.loads(self.bindings_path.read_text(encoding="utf-8"))
        self.settings = relay_settings(self.dir)
        self.settings["endpoint"] = "https://t3-watch-relay.example.workers.dev"
        self.fields = relay_pairing_fields(self.dir, self.settings)
        raw_der = base64.urlsafe_b64decode(self.fields["relay_key"] + "=" * (-len(self.fields["relay_key"]) % 4))
        self.public_key = serialization.load_der_public_key(raw_der)

    def test_prepare_pairing_fields_and_endpoint_validation(self):
        self.assertEqual(self.fields["endpoint"], "https://t3-watch-relay.example.workers.dev")
        self.assertTrue(500 <= len(self.fields["relay_key"]) <= 640)
        raw_der = base64.urlsafe_b64decode(self.fields["relay_key"] + "=" * (-len(self.fields["relay_key"]) % 4))
        self.assertEqual(client_access(raw_der), self.bindings["WATCH_CLIENT_ACCESS"])
        self.assertEqual(hashlib.sha256(ACCESS_CONTEXT + raw_der).hexdigest(), self.bindings["WATCH_CLIENT_ACCESS"])
        self.assertEqual((self.dir / "relay.key").stat().st_mode & 0o777, 0o600)
        self.assertEqual(normalize_endpoint("https://t3-watch-relay.example.workers.dev:443/"),
                         "https://t3-watch-relay.example.workers.dev")
        for bad in (
            "http://t3-watch-relay.example.workers.dev",
            "https://t3-watch-relay.example.workers.dev:8443",
            "https://t3-watch-relay.example.workers.dev/path",
            "https://t3-watch-relay.example.workers.dev?q=1",
            "https://user@t3-watch-relay.example.workers.dev",
        ):
            with self.assertRaises(ValueError):
                normalize_endpoint(bad)

    def test_exchange_roundtrip_tamper_replay_and_clock_skew(self):
        approvals = FakeApprovals()
        bridge = Bridge(self.credentials, FakeUsage(), approvals, StaleApproval, UnsupportedDecision)
        with Server(("127.0.0.1", 0), self.tls, bridge) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                relay = Relay(self.dir, self.settings, server.server_address)
                bootstrap = self.credentials.issue("Smoke Watch")
                token = "a" * 64

                ident, aes_key, pkt = seal_packet(self.public_key, "/v1/pair", bootstrap, {"token": token})
                reply = relay.exchange(pkt)
                decoded = unseal_reply(aes_key, reply)
                self.assertEqual(decoded, {"id": ident, "status": 200, "data": {"ok": True}})

                # Re-using the same AES key / wrong direction AAD fails decryption.
                with self.assertRaises(InvalidTag):
                    unseal_reply(aes_key, reply, aad=REQUEST_CONTEXT)

                # Replay of the exact packet id returns encrypted 409.
                replayed = unseal_reply(aes_key, relay.exchange(pkt))
                self.assertEqual(replayed["id"], ident)
                self.assertEqual(replayed["status"], 409)

                # Clock skew outside window returns encrypted 409.
                skew_id, skew_key, skew_pkt = seal_packet(
                    self.public_key, "/v1/state", token, ts=int(time.time()) - CLOCK_WINDOW - 5,
                )
                skewed = unseal_reply(skew_key, relay.exchange(skew_pkt))
                self.assertEqual((skewed["id"], skewed["status"]), (skew_id, 409))

                # Tamper checks: flipped tag/ciphertext, wrong AAD, bad version, wrong key, disallowed route.
                bad_tag = bytearray(pkt)
                bad_tag[-1] ^= 0xFF
                self.assertIsNone(relay.exchange(bytes(bad_tag)))

                bad_rsa = bytearray(pkt)
                bad_rsa[10] ^= 0xFF
                self.assertIsNone(relay.exchange(bytes(bad_rsa)))

                bad_ver = b"\x02" + pkt[1:]
                self.assertIsNone(relay.exchange(bad_ver))

                _, _, wrong_aad = seal_packet(self.public_key, "/v1/state", token, aad=RESPONSE_CONTEXT)
                self.assertIsNone(relay.exchange(wrong_aad))

                other_key = rsa.generate_private_key(public_exponent=65537, key_size=3072).public_key()
                _, _, wrong_key_pkt = seal_packet(other_key, "/v1/state", token)
                self.assertIsNone(relay.exchange(wrong_key_pkt))

                _, _, bad_path_pkt = seal_packet(self.public_key, "/etc/passwd", token)
                self.assertIsNone(relay.exchange(bad_path_pkt))

                # State + explicit deny decision roundtrip.
                st_id, st_key, st_pkt = seal_packet(self.public_key, "/v1/state", token)
                state = unseal_reply(st_key, relay.exchange(st_pkt))
                self.assertEqual(state["id"], st_id)
                self.assertEqual(state["status"], 200)
                self.assertEqual(state["data"]["approvals"][0]["id"], "example")

                dec_id, dec_key, dec_pkt = seal_packet(
                    self.public_key, "/v1/approvals/decision", token, {"id": "example", "decision": "deny"},
                )
                decided = unseal_reply(dec_key, relay.exchange(dec_pkt))
                self.assertEqual((decided["id"], decided["status"]), (dec_id, 200))
                self.assertEqual(approvals.decisions, [("example", "deny")])
            finally:
                server.shutdown()
                thread.join()
                bridge.close()

    def test_synthetic_relay_worker_roundtrip_and_reconnect(self):
        asyncio.run(self._run_synthetic_relay())

    async def _run_synthetic_relay(self):
        approvals = FakeApprovals()
        bridge = Bridge(self.credentials, FakeUsage(), approvals, StaleApproval, UnsupportedDecision)
        server = Server(("127.0.0.1", 0), self.tls, bridge)
        serving = threading.Thread(target=server.serve_forever, daemon=True)
        serving.start()

        host_access = self.bindings["WATCH_HOST_ACCESS"]
        watch_access = self.bindings["WATCH_CLIENT_ACCESS"]
        state_box = {"host_ws": None, "pending": {}, "connected_events": []}

        async def handle_host(request):
            if request.headers.get("Authorization") != f"Bearer {host_access}":
                return web.Response(status=404)
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            state_box["host_ws"] = ws
            event = asyncio.Event()
            event.set()
            state_box["connected_events"].append(event)
            try:
                async for msg in ws:
                    if msg.type != aiohttp.WSMsgType.TEXT:
                        continue
                    data = json.loads(msg.data)
                    fut = state_box["pending"].pop(data.get("id"), None)
                    if fut and not fut.done():
                        fut.set_result(data.get("response", ""))
            finally:
                if state_box["host_ws"] is ws:
                    state_box["host_ws"] = None
                for fut in state_box["pending"].values():
                    if not fut.done():
                        fut.set_result(None)
                state_box["pending"].clear()
            return ws

        async def handle_rpc(request):
            if request.headers.get("Authorization") != f"Bearer {watch_access}":
                return web.Response(status=404)
            if request.headers.get("Content-Type") != "application/octet-stream":
                return web.Response(status=415)
            ws = state_box["host_ws"]
            if ws is None or ws.closed:
                return web.Response(status=503)
            packet = await request.read()
            if len(packet) < 29 or len(packet) > 4096:
                return web.Response(status=400)
            req_id = str(uuid.uuid4())
            fut = asyncio.get_running_loop().create_future()
            state_box["pending"][req_id] = fut
            await ws.send_json({"id": req_id, "request": base64.b64encode(packet).decode("ascii")})
            raw_resp = await asyncio.wait_for(fut, timeout=5)
            if not isinstance(raw_resp, str) or len(raw_resp) < 40:
                return web.Response(status=502)
            return web.Response(
                body=base64.b64decode(raw_resp),
                content_type="application/octet-stream",
            )

        app = web.Application()
        app.router.add_get("/host", handle_host)
        app.router.add_post("/v1/rpc", handle_rpc)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]

        local_settings = {"endpoint": f"http://127.0.0.1:{port}", "host_access": host_access}
        relay = Relay(self.dir, local_settings, server.server_address)
        relay_task = asyncio.create_task(relay.run())

        try:
            for _ in range(40):
                if state_box["host_ws"] is not None:
                    break
                await asyncio.sleep(0.05)
            self.assertIsNotNone(state_box["host_ws"])

            async with aiohttp.ClientSession() as client:
                rpc_url = f"http://127.0.0.1:{port}/v1/rpc"

                # Unauthorized RPC -> 404.
                async with client.post(rpc_url, data=b"x" * 32, headers={
                    "Authorization": "Bearer " + "0" * 64,
                    "Content-Type": "application/octet-stream",
                }) as resp:
                    self.assertEqual(resp.status, 404)

                # Encrypted pair + state + deny via synthetic Worker.
                bootstrap = self.credentials.issue("Synthetic Watch")
                token = "c" * 64
                _, k1, p1 = seal_packet(self.public_key, "/v1/pair", bootstrap, {"token": token})
                async with client.post(rpc_url, data=p1, headers={
                    "Authorization": f"Bearer {watch_access}",
                    "Content-Type": "application/octet-stream",
                }) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(unseal_reply(k1, await resp.read())["data"], {"ok": True})

                # Tampered ciphertext -> Worker returns 502.
                bad = bytearray(p1)
                bad[-2] ^= 0xFF
                async with client.post(rpc_url, data=bytes(bad), headers={
                    "Authorization": f"Bearer {watch_access}",
                    "Content-Type": "application/octet-stream",
                }) as resp:
                    self.assertEqual(resp.status, 502)

                # Simulate WebSocket drop -> 503 offline, then automatic reconnect -> 200.
                await state_box["host_ws"].close()
                for _ in range(20):
                    if state_box["host_ws"] is None:
                        break
                    await asyncio.sleep(0.02)
                _, k2, p2 = seal_packet(self.public_key, "/v1/state", token)
                async with client.post(rpc_url, data=p2, headers={
                    "Authorization": f"Bearer {watch_access}",
                    "Content-Type": "application/octet-stream",
                }) as resp:
                    self.assertEqual(resp.status, 503)

                for _ in range(50):
                    if state_box["host_ws"] is not None:
                        break
                    await asyncio.sleep(0.1)
                self.assertIsNotNone(state_box["host_ws"])

                _, k3, p3 = seal_packet(self.public_key, "/v1/state", token)
                async with client.post(rpc_url, data=p3, headers={
                    "Authorization": f"Bearer {watch_access}",
                    "Content-Type": "application/octet-stream",
                }) as resp:
                    self.assertEqual(resp.status, 200)
                    body = unseal_reply(k3, await resp.read())
                    self.assertEqual(body["status"], 200)
                    self.assertEqual(body["data"]["approvals"][0]["id"], "example")
        finally:
            relay_task.cancel()
            try:
                await relay_task
            except asyncio.CancelledError:
                pass
            await runner.cleanup()
            server.shutdown()
            server.server_close()
            serving.join()
            bridge.close()


if __name__ == "__main__":
    unittest.main()
