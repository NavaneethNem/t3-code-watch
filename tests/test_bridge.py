import hashlib
import http.client
import json
import socket
import ssl
import tempfile
import threading
import time
import unittest
from pathlib import Path

from bridge.approvals import StaleApproval, UnsupportedDecision
from bridge.credentials import Credentials, tls_files
from bridge.server import MAX_CONNECTIONS, Bridge, Server


class FakeApprovals:
    def __init__(self):
        self.pending = {"example": {"id": "example", "thread": "Watch verification",
                                    "command": "printf '%s\\n' 'Wear OS preview'",
                                    "cwd": "/tmp/t3-watch-verification", "requested_at": "2026-11-26T19:00:00Z"}}
        self.decisions = []

    def list_pending(self):
        return list(self.pending.values())

    def decide(self, request_id, decision):
        if self.pending.pop(request_id, None) is None:
            raise StaleApproval()
        self.decisions.append((request_id, decision))


class FakeUsage:
    def __init__(self, percent=90, state="fresh"):
        self.windows = [self.window("codex", "secondary", percent, state)]

    @staticmethod
    def window(provider_id, window_id, percent, state="fresh", observed_at="2026-11-26T20:00:00Z"):
        return {"provider_id": provider_id, "window_id": window_id,
                "used_percent": percent, "status": state, "observed_at": observed_at}

    def snapshot(self):
        return list(self.windows)

    def active_usage(self, rows):
        return {
            "provider_id": "antigravity",
            "provider": "Antigravity",
            "driver": "antigravity",
            "model": "gemini-4-hydrogen",
            "title": "Antigravity · Gemini",
            "working": True,
            "session": {"label": "Session", "used_percent": 3.0, "status": "fresh"},
            "weekly": {"label": "Weekly", "used_percent": 22.0, "status": "fresh"},
        }


class BridgeTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.credentials = Credentials(Path(directory.name))

    def test_pair_single_use_idempotence_expiry_and_revocation(self):
        bootstrap = self.credentials.issue("Watch")
        token = "1" * 64
        self.assertFalse(self.credentials.authorized(bootstrap))
        self.assertTrue(self.credentials.pair(bootstrap, token))
        self.assertTrue(self.credentials.pair(bootstrap, token))
        self.assertFalse(self.credentials.pair(bootstrap, "2" * 64))
        self.assertTrue(self.credentials.authorized(token))
        self.assertNotIn(token.encode(), self.credentials.db.read_bytes())
        self.assertEqual(self.credentials.revoke("Watch"), 1)
        self.assertFalse(self.credentials.authorized(token))
        self.assertFalse(self.credentials.pair(bootstrap, token))
        expired = self.credentials.issue("Expired")
        with self.credentials.connect() as conn:
            conn.execute("UPDATE enrollment SET expiration=1")
        self.assertFalse(self.credentials.pair(expired, token))

    def _tls_contexts(self):
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        cert, key = tls_files(self.credentials.directory, create=True)
        tls.load_cert_chain(cert, key)
        client_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        client_tls.check_hostname = False
        client_tls.verify_mode = ssl.CERT_NONE
        fingerprint = hashlib.sha256(ssl.PEM_cert_to_DER_cert(cert.read_text())).digest()
        return tls, client_tls, fingerprint

    def test_pinned_https_pair_state_and_explicit_one_time_decision(self):
        tls, client_tls, fingerprint = self._tls_contexts()
        approvals = FakeApprovals()
        bridge = Bridge(self.credentials, FakeUsage(), approvals)
        with Server(("127.0.0.1", 0), tls, bridge) as server:
            serving = threading.Thread(target=server.serve_forever, daemon=True)
            serving.start()
            try:
                def call(method, path, token="", body=None):
                    conn = http.client.HTTPSConnection(*server.server_address, context=client_tls, timeout=6)
                    with self.subTest(path=path):
                        conn.connect()
                        self.assertEqual(hashlib.sha256(conn.sock.getpeercert(binary_form=True)).digest(), fingerprint)
                        try:
                            conn.request(method, path, json.dumps(body) if body is not None else None,
                                         {"Authorization": "Bearer " + token, "Content-Type": "application/json"})
                            response = conn.getresponse()
                            return response.status, json.loads(response.read())
                        finally:
                            conn.close()

                bootstrap = self.credentials.issue("Round watch")
                token = "b" * 64
                self.assertEqual(call("GET", "/v1/state", bootstrap)[0], 401)
                self.assertEqual(call("POST", "/v1/pair", bootstrap, {"token": token})[0], 200)
                self.assertEqual(call("GET", "/v1/state", token)[1]["approvals"][0]["id"], "example")
                self.assertEqual(call("GET", "/v1/state", token)[1]["active_usage"]["title"], "Antigravity · Gemini")
                self.assertEqual(approvals.decisions, [])
                decision = {"id": "example", "decision": "deny"}
                self.assertEqual(call("POST", "/v1/approvals/decision", bootstrap, decision)[0], 401)
                self.assertEqual(call("POST", "/v1/approvals/decision", token, decision)[0], 200)
                status, stale_body = call("POST", "/v1/approvals/decision", token, decision)
                self.assertEqual(status, 409)
                self.assertEqual(stale_body["code"], "approval_stale")
                self.assertEqual(call("GET", "/v1/state", token)[1]["approvals"], [])
                self.assertEqual(approvals.decisions, [("example", "deny")])
            finally:
                server.shutdown()
                serving.join()
                bridge.close()

    def test_state_fetches_shell_once_and_forwards_to_readers(self):
        shell_payload = {"threads": [{"id": "t1"}], "archivedThreads": []}
        shell_calls = 0
        seen = {}

        class ShellApprovals:
            def list_pending(self, *, shell=None):
                seen["approvals"] = shell
                return [{"id": "req-1"}]

        class ShellPermissions:
            def list_threads(self, *, shell=None):
                seen["threads"] = shell
                return [{"id": "t1", "title": "Thread"}]

            def list_catalog(self):
                return [{"id": "codex", "name": "Codex", "models": []}]

        class ShellUsage(FakeUsage):
            def active_usage(self, rows, *, shell=None):
                seen["active_usage"] = shell
                return super().active_usage(rows)

        def get_shell():
            nonlocal shell_calls
            shell_calls += 1
            return shell_payload

        bridge = Bridge(
            self.credentials,
            ShellUsage(),
            ShellApprovals(),
            permissions=ShellPermissions(),
            get_shell=get_shell,
        )
        self.addCleanup(bridge.close)
        first = bridge.state()
        second = bridge.state()
        self.assertIs(first, second)
        self.assertEqual(shell_calls, 1)
        self.assertIs(seen["approvals"], shell_payload)
        self.assertIs(seen["threads"], shell_payload)
        self.assertIs(seen["active_usage"], shell_payload)
        self.assertEqual(first["approvals"], [{"id": "req-1"}])
        self.assertEqual(first["threads"], [{"id": "t1", "title": "Thread"}])
        self.assertEqual(first["catalog"], [{"id": "codex", "name": "Codex", "models": []}])
        self.assertEqual(first["active_usage"]["title"], "Antigravity · Gemini")

    def test_state_reports_errors_when_get_shell_fails(self):
        called = []

        class GuardedApprovals:
            def list_pending(self, *, shell=None):
                called.append("approvals")
                return []

        class GuardedPermissions:
            def list_threads(self, *, shell=None):
                called.append("threads")
                return []

            def list_catalog(self):
                return [{"id": "codex", "name": "Codex", "models": []}]

        class GuardedUsage(FakeUsage):
            def active_usage(self, rows, *, shell=None):
                called.append("active_usage")
                return super().active_usage(rows)

        def failing_shell():
            raise RuntimeError("T3 offline")

        bridge = Bridge(
            self.credentials,
            GuardedUsage(),
            GuardedApprovals(),
            permissions=GuardedPermissions(),
            get_shell=failing_shell,
        )
        self.addCleanup(bridge.close)
        with self.assertLogs("t3-watch-bridge", level="WARNING") as logs:
            state = bridge.state()
        self.assertTrue(any("T3 thread snapshot unavailable" in msg for msg in logs.output))
        self.assertEqual(called, [])
        self.assertEqual(state["approvals"], [])
        self.assertEqual(state["approvals_error"], "T3 Code approvals are temporarily unavailable.")
        self.assertEqual(state["threads_error"], "T3 Code threads are temporarily unavailable.")
        self.assertNotIn("threads", state)
        self.assertNotIn("active_usage", state)
        self.assertNotIn("usage_error", state)
        self.assertEqual(len(state["usage"]), 1)
        self.assertEqual(state["catalog"], [{"id": "codex", "name": "Codex", "models": []}])

    def test_concurrent_decide_invalidates_inflight_state_refresh(self):
        entered = threading.Event()
        release = threading.Event()
        refresh_count = 0

        class SlowApprovals(FakeApprovals):
            def list_pending(self):
                nonlocal refresh_count
                refresh_count += 1
                if refresh_count == 1:
                    entered.set()
                    release.wait(timeout=5)
                    return [{"id": "example", "command": "date"}]
                return super().list_pending()

        bridge = Bridge(self.credentials, FakeUsage(), SlowApprovals())
        self.addCleanup(bridge.close)
        result = {}

        def load_state():
            result["first"] = bridge.state()

        worker = threading.Thread(target=load_state)
        worker.start()
        self.assertTrue(entered.wait(timeout=5))
        status, body = bridge.decision({"id": "example", "decision": "deny"})
        self.assertEqual((status, body), (200, {"ok": True}))
        self.assertEqual(bridge.revision, 1)
        release.set()
        worker.join(timeout=5)

        self.assertEqual(result["first"]["approvals"], [{"id": "example", "command": "date"}])
        self.assertIsNone(bridge.cached)
        second = bridge.state()
        self.assertEqual(refresh_count, 2)
        self.assertEqual(second["approvals"], [])

    def test_read_only_token_allows_state_and_forbids_all_writes(self):
        tls, client_tls, _ = self._tls_contexts()
        calls = []

        class RecordingApprovals(FakeApprovals):
            def decide(self, request_id, decision):
                calls.append(("decide", request_id, decision))
                super().decide(request_id, decision)

        class RecordingPermissions:
            def list_threads(self):
                return [{"id": "t1", "title": "Thread"}]

            def set_mode(self, thread_id, mode):
                calls.append(("set_mode", thread_id, mode))

            def set_model(self, thread_id, provider_id, model_id, option_id="", option_value=""):
                calls.append(("set_model", thread_id, provider_id, model_id, option_id, option_value))

        bridge = Bridge(self.credentials, FakeUsage(), RecordingApprovals(), permissions=RecordingPermissions())
        with Server(("127.0.0.1", 0), tls, bridge) as server:
            serving = threading.Thread(target=server.serve_forever, daemon=True)
            serving.start()
            try:
                def call(method, path, bearer, body=None):
                    conn = http.client.HTTPSConnection(*server.server_address, context=client_tls, timeout=5)
                    try:
                        conn.request(
                            method,
                            path,
                            json.dumps(body) if body is not None else None,
                            {"Authorization": "Bearer " + bearer, "Content-Type": "application/json"},
                        )
                        resp = conn.getresponse()
                        return resp.status, json.loads(resp.read())
                    finally:
                        conn.close()

                bootstrap = self.credentials.issue("Viewer", read_only=True)
                token = "c" * 64
                self.assertEqual(call("POST", "/v1/pair", bootstrap, {"token": token})[0], 200)
                status, state = call("GET", "/v1/state", token)
                self.assertEqual(status, 200)
                self.assertEqual(state["approvals"][0]["id"], "example")

                for path, payload in (
                    ("/v1/approvals/decision", {"id": "example", "decision": "deny"}),
                    ("/v1/threads/permissions", {"id": "t1", "mode": "full-access"}),
                    ("/v1/threads/model", {"id": "t1", "provider_id": "codex", "model": "gpt-6.2-sol"}),
                ):
                    with self.subTest(path=path):
                        status, body = call("POST", path, token, payload)
                        self.assertEqual(status, 403)
                        self.assertEqual(body["code"], "watch_read_only")
                self.assertEqual(calls, [])
            finally:
                server.shutdown()
                serving.join()
                bridge.close()

    def test_decision_error_codes_stale_and_unsupported(self):
        class ErrorApprovals:
            def list_pending(self):
                return []

            def decide(self, request_id, _decision):
                if request_id == "stale":
                    raise StaleApproval("stale")
                raise UnsupportedDecision("unsupported")

        bridge = Bridge(self.credentials, FakeUsage(), ErrorApprovals())
        self.addCleanup(bridge.close)
        token = "f" * 64
        self.assertTrue(self.credentials.pair(self.credentials.issue("Watch"), token))

        bridge.state()
        self.assertIsNotNone(bridge.cached)
        status, body = bridge.handle("POST", "/v1/approvals/decision", token, {"id": "stale", "decision": "approve"})
        self.assertEqual(status, 409)
        self.assertEqual(body["code"], "approval_stale")
        self.assertIsNone(bridge.cached)

        bridge.state()
        self.assertIsNotNone(bridge.cached)
        status, body = bridge.handle(
            "POST", "/v1/approvals/decision", token, {"id": "unsupported", "decision": "approve"},
        )
        self.assertEqual(status, 409)
        self.assertEqual(body["code"], "approval_unsupported")
        self.assertIsNone(bridge.cached)

    def test_slow_loris_deadline_closes_stalled_clients_without_leaking_slots(self):
        tls, client_tls, _ = self._tls_contexts()
        bridge = Bridge(self.credentials, FakeUsage(), FakeApprovals())
        token = "d" * 64
        self.assertTrue(self.credentials.pair(self.credentials.issue("Watch"), token))
        with Server(("127.0.0.1", 0), tls, bridge, connection_deadline=0.2) as server:
            serving = threading.Thread(target=server.serve_forever, daemon=True)
            serving.start()
            try:
                started = time.monotonic()
                with socket.create_connection(server.server_address, timeout=3.0) as raw:
                    try:
                        data = raw.recv(1024)
                    except ConnectionError:
                        data = b""
                    self.assertEqual(data, b"")
                self.assertLess(time.monotonic() - started, 1.5)

                started = time.monotonic()
                with socket.create_connection(server.server_address, timeout=3.0) as raw:
                    with client_tls.wrap_socket(raw, server_hostname="localhost") as conn:
                        conn.sendall(b"GET /v1/state HTTP/1.1\r\nHost: localhost\r\n")
                        try:
                            data = conn.recv(1024)
                        except (ConnectionError, ssl.SSLError):
                            data = b""
                        self.assertEqual(data, b"")
                self.assertLess(time.monotonic() - started, 1.5)

                acquired = []
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    while len(acquired) < MAX_CONNECTIONS and server.slots.acquire(blocking=False):
                        acquired.append(True)
                    if len(acquired) == MAX_CONNECTIONS:
                        break
                    for _ in acquired:
                        server.slots.release()
                    acquired.clear()
                    time.sleep(0.02)
                try:
                    self.assertEqual(len(acquired), MAX_CONNECTIONS)
                finally:
                    for _ in acquired:
                        server.slots.release()

                conn = http.client.HTTPSConnection(*server.server_address, context=client_tls, timeout=3)
                try:
                    conn.request("GET", "/v1/state", headers={"Authorization": "Bearer " + token})
                    resp = conn.getresponse()
                    self.assertEqual(resp.status, 200)
                finally:
                    conn.close()
            finally:
                server.shutdown()
                serving.join()
                bridge.close()


if __name__ == "__main__":
    unittest.main()
