import asyncio
import base64
import hashlib
import http.client
import json
import secrets
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import Mock, patch

import aiohttp
from aiohttp import web
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from bridge.credentials import Credentials
from bridge.relay import (
    ACCESS_CONTEXT,
    CLOCK_WINDOW,
    MAX_REPLAYS,
    REQUEST_CONTEXT,
    RESPONSE_CONTEXT,
    Relay,
    client_access,
    normalize_endpoint,
    prepare,
    relay_pairing_fields,
    relay_reachable,
    relay_settings,
    set_endpoint,
)
from bridge.server import Bridge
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
        self.bindings_path = self.dir / "bindings.json"
        prepare(self.dir, self.bindings_path)
        self.bindings = json.loads(self.bindings_path.read_text(encoding="utf-8"))
        self.settings = relay_settings(self.dir)
        self.settings["endpoint"] = "https://t3-watch-relay.example.workers.dev"
        self.fields = relay_pairing_fields(self.dir, self.settings)
        raw_der = base64.urlsafe_b64decode(self.fields["relay_key"] + "=" * (-len(self.fields["relay_key"]) % 4))
        self.public_key = serialization.load_der_public_key(raw_der)

    def test_prepare_pairing_fields_and_endpoint_validation(self):
        self.assertEqual(len(self.bindings["WATCH_HOST_ACCESS"]), 64)
        self.assertEqual(len(self.bindings["WATCH_CLIENT_ACCESS"]), 64)
        self.assertEqual(self.settings["host_access"], self.bindings["WATCH_HOST_ACCESS"])
        self.assertEqual(self.settings["pending_client_access"], self.bindings["WATCH_CLIENT_ACCESS"])
        self.assertNotIn("client_access", self.settings)
        self.assertEqual(self.fields["endpoint"], "https://t3-watch-relay.example.workers.dev")
        self.assertTrue(500 <= len(self.fields["relay_key"]) <= 640)
        self.assertNotIn("relay_access", self.fields)
        raw_der = base64.urlsafe_b64decode(self.fields["relay_key"] + "=" * (-len(self.fields["relay_key"]) % 4))
        self.assertEqual(client_access(raw_der), hashlib.sha256(ACCESS_CONTEXT + raw_der).hexdigest())
        self.assertEqual((self.dir / "relay.key").stat().st_mode & 0o777, 0o600)

        activated = set_endpoint(self.dir, "https://t3-watch-relay.example.workers.dev:443/")
        self.assertEqual(activated["endpoint"], "https://t3-watch-relay.example.workers.dev")
        self.assertNotIn("pending_client_access", activated)
        self.assertEqual(activated["client_access"], self.bindings["WATCH_CLIENT_ACCESS"])
        self.assertEqual(relay_settings(self.dir), activated)
        active_fields = relay_pairing_fields(self.dir, activated)
        self.assertEqual(active_fields["relay_access"], self.bindings["WATCH_CLIENT_ACCESS"])

        second_bindings = self.dir / "bindings-2.json"
        prepare(self.dir, second_bindings)
        self.assertEqual(json.loads(second_bindings.read_text(encoding="utf-8")), self.bindings)
        self.assertEqual(relay_settings(self.dir), activated)

        with tempfile.TemporaryDirectory() as empty_dir:
            with self.assertRaises(ValueError):
                set_endpoint(Path(empty_dir), "https://t3-watch-relay.example.workers.dev")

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
        bridge = Bridge(self.credentials, FakeUsage(), approvals)
        self.addCleanup(bridge.close)
        relay = Relay(bridge, self.settings)
        bootstrap = self.credentials.issue("Smoke Watch")
        token = "a" * 64

        ident, aes_key, pkt = seal_packet(self.public_key, "/v1/pair", bootstrap, {"token": token})
        reply = relay.exchange(pkt)
        decoded = unseal_reply(aes_key, reply)
        self.assertEqual(decoded, {"id": ident, "status": 200, "data": {"ok": True}})

        # Re-using the same AES key / wrong direction AAD fails decryption.
        with self.assertRaises(InvalidTag):
            unseal_reply(aes_key, reply, aad=REQUEST_CONTEXT)

        # Replay of the exact POST packet id returns encrypted 409 relay_replay.
        replayed = unseal_reply(aes_key, relay.exchange(pkt))
        self.assertEqual(replayed["id"], ident)
        self.assertEqual(replayed["status"], 409)
        self.assertEqual(replayed["data"]["code"], "relay_replay")

        # Clock skew outside window returns encrypted 422 relay_clock_skew with server_time.
        for offset in (-CLOCK_WINDOW - 5, CLOCK_WINDOW + 5):
            skew_id, skew_key, skew_pkt = seal_packet(
                self.public_key, "/v1/state", token, ts=int(time.time()) + offset,
            )
            now = int(time.time())
            skewed = unseal_reply(skew_key, relay.exchange(skew_pkt))
            self.assertEqual((skewed["id"], skewed["status"]), (skew_id, 422))
            self.assertEqual(skewed["data"]["code"], "relay_clock_skew")
            self.assertIsInstance(skewed["data"]["server_time"], int)
            self.assertLessEqual(abs(skewed["data"]["server_time"] - now), 5)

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

    def test_post_only_replay_cache_and_busy_limit(self):
        approvals = FakeApprovals()
        bridge = Bridge(self.credentials, FakeUsage(), approvals)
        self.addCleanup(bridge.close)
        relay = Relay(bridge, self.settings)
        token = "e" * 64
        self.assertTrue(self.credentials.pair(self.credentials.issue("Watch"), token))

        # GET /v1/state is read-only/idempotent and does not record or reject identical frame IDs.
        fixed_get_id = str(uuid.uuid4())
        _, get_key_1, get_pkt_1 = seal_packet(self.public_key, "/v1/state", token, ident=fixed_get_id)
        _, get_key_2, get_pkt_2 = seal_packet(self.public_key, "/v1/state", token, ident=fixed_get_id)
        self.assertEqual(unseal_reply(get_key_1, relay.exchange(get_pkt_1))["status"], 200)
        self.assertEqual(unseal_reply(get_key_2, relay.exchange(get_pkt_2))["status"], 200)
        self.assertEqual(relay.replays, {})

        # Identical frame ID on POST returns 409 relay_replay without re-running the decision.
        fixed_post_id = str(uuid.uuid4())
        _, post_key, post_pkt = seal_packet(
            self.public_key, "/v1/approvals/decision", token, {"id": "example", "decision": "deny"}, ident=fixed_post_id,
        )
        self.assertEqual(unseal_reply(post_key, relay.exchange(post_pkt))["status"], 200)
        replayed = unseal_reply(post_key, relay.exchange(post_pkt))
        self.assertEqual(replayed["status"], 409)
        self.assertEqual(replayed["data"]["code"], "relay_replay")
        self.assertEqual(approvals.decisions, [("example", "deny")])

        # Full replay cache of MAX_REPLAYS unexpired entries returns 503 relay_busy.
        future = time.monotonic() + 60
        relay.replays = {f"frame-{i}": future for i in range(MAX_REPLAYS)}
        approvals.pending["second"] = {
            "id": "second", "thread": "Thread", "command": "pwd", "requested_at": "2026-11-26T19:01:00Z",
        }
        _, busy_key, busy_pkt = seal_packet(
            self.public_key, "/v1/approvals/decision", token, {"id": "second", "decision": "approve"},
        )
        busy = unseal_reply(busy_key, relay.exchange(busy_pkt))
        self.assertEqual(busy["status"], 503)
        self.assertEqual(busy["data"]["code"], "relay_busy")
        self.assertIn("second", approvals.pending)

        # Once the oldest entry expires, mark() evicts it and allows the POST through.
        relay.replays = {"expired-0": time.monotonic() - 1, **{f"frame-{i}": future for i in range(MAX_REPLAYS - 1)}}
        _, ok_key, ok_pkt = seal_packet(
            self.public_key, "/v1/approvals/decision", token, {"id": "second", "decision": "approve"},
        )
        accepted = unseal_reply(ok_key, relay.exchange(ok_pkt))
        self.assertEqual(accepted["status"], 200)
        self.assertNotIn("expired-0", relay.replays)
        self.assertEqual(approvals.decisions[-1], ("second", "approve"))

    def test_chat_reads_through_the_encrypted_relay(self):
        messages = Mock()
        messages.read.return_value = {
            "messages": [{"id": "msg", "role": "assistant", "text": "Build complete"}],
            "has_older": False,
        }
        bridge = Bridge(self.credentials, FakeUsage(), FakeApprovals(), messages=messages)
        self.addCleanup(bridge.close)
        relay = Relay(bridge, self.settings)
        token = "a" * 64
        self.assertTrue(self.credentials.pair(self.credentials.issue("Watch"), token))
        path = "/v1/threads/messages/chat%3Athread"

        _, key, packet = seal_packet(self.public_key, path, "b" * 64)
        self.assertEqual(unseal_reply(key, relay.exchange(packet))["status"], 401)
        status_token = "c" * 64
        self.assertTrue(self.credentials.pair(self.credentials.issue("Status watch", read_only=True), status_token))
        _, key, packet = seal_packet(self.public_key, path, status_token)
        reply = unseal_reply(key, relay.exchange(packet))
        self.assertEqual(reply["status"], 403)
        self.assertEqual(reply["data"]["code"], "chat_pairing_required")
        messages.read.assert_not_called()

        ident, key, packet = seal_packet(self.public_key, path, token)
        self.assertEqual(unseal_reply(key, relay.exchange(packet)), {
            "id": ident, "status": 200, "data": messages.read.return_value,
        })
        messages.read.assert_called_once_with("chat:thread")
        self.assertEqual(relay.replays, {})

    def test_relay_reachable(self):
        active_settings = set_endpoint(self.dir, "https://t3-watch-relay.example.workers.dev")
        bridge = Bridge(self.credentials, FakeUsage(), FakeApprovals())
        self.addCleanup(bridge.close)
        relay = Relay(bridge, active_settings)
        seen = []

        def make_conn_factory(mode):
            class FakeResponse:
                def __init__(self, status, data):
                    self.status = status
                    self._data = data

                def read(self, _limit=None):
                    return self._data

            class FakeHTTPSConnection:
                def __init__(self, host, timeout=None):
                    self.host = host
                    self.timeout = timeout
                    self._response = None
                    self.closed = False

                def request(self, method, path, body=None, headers=None):
                    seen.append((self.host, method, path, headers, self))
                    if mode == "network_error":
                        raise OSError("connection refused")
                    if mode == "http_error":
                        raise http.client.HTTPException("bad response")
                    if mode == "bad_status":
                        self._response = FakeResponse(503, b"")
                        return
                    if mode == "bad_reply":
                        self._response = FakeResponse(200, b"corrupt")
                        return
                    if mode == "wrong_inner_status":
                        aes = AESGCM(relay.key.decrypt(body[1:385], OAEP))
                        req = json.loads(aes.decrypt(body[385:397], body[397:], REQUEST_CONTEXT))
                        self._response = FakeResponse(200, relay.seal(aes, req["id"], 200, {"ok": True}))
                        return
                    reply = relay.exchange(body)
                    self._response = FakeResponse(200, reply)

                def getresponse(self):
                    return self._response

                def close(self):
                    self.closed = True

            return FakeHTTPSConnection

        with patch("bridge.relay.http.client.HTTPSConnection", make_conn_factory("ok")):
            self.assertTrue(relay_reachable(self.dir, active_settings))
        host, method, path, headers, conn = seen[-1]
        self.assertEqual((host, method, path), ("t3-watch-relay.example.workers.dev", "POST", "/v1/rpc"))
        self.assertEqual(headers["Authorization"], f"Bearer {active_settings['client_access']}")
        self.assertEqual(headers["Content-Type"], "application/octet-stream")
        self.assertTrue(conn.closed)

        # Fallback to deterministic client_access(der) when client_access is absent from settings.
        fallback_settings = {"endpoint": active_settings["endpoint"], "host_access": active_settings["host_access"]}
        with patch("bridge.relay.http.client.HTTPSConnection", make_conn_factory("ok")):
            self.assertTrue(relay_reachable(self.dir, fallback_settings))
        raw_der = base64.urlsafe_b64decode(self.fields["relay_key"] + "=" * (-len(self.fields["relay_key"]) % 4))
        self.assertEqual(seen[-1][3]["Authorization"], f"Bearer {client_access(raw_der)}")

        for failure_mode in ("bad_status", "network_error", "http_error", "bad_reply", "wrong_inner_status"):
            with self.subTest(mode=failure_mode):
                with patch("bridge.relay.http.client.HTTPSConnection", make_conn_factory(failure_mode)):
                    self.assertFalse(relay_reachable(self.dir, active_settings))
                self.assertTrue(seen[-1][4].closed)

    def test_synthetic_relay_worker_roundtrip_and_reconnect(self):
        asyncio.run(self._run_synthetic_relay())

    async def _run_synthetic_relay(self):
        approvals = FakeApprovals()
        bridge = Bridge(self.credentials, FakeUsage(), approvals)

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
        relay = Relay(bridge, local_settings)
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
            bridge.close()


if __name__ == "__main__":
    unittest.main()
