import hashlib
import http.client
import json
import ssl
import tempfile
import threading
import unittest
from pathlib import Path

from bridge.approvals import StaleApproval, UnsupportedDecision
from bridge.credentials import Credentials, tls_files
from bridge.server import Bridge, Server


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

    def test_pinned_https_pair_state_and_explicit_one_time_decision(self):
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        cert, key = tls_files(self.credentials.directory, create=True)
        tls.load_cert_chain(cert, key)
        client_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        client_tls.check_hostname = False
        client_tls.verify_mode = ssl.CERT_NONE
        fingerprint = hashlib.sha256(ssl.PEM_cert_to_DER_cert(cert.read_text())).digest()
        approvals = FakeApprovals()
        bridge = Bridge(self.credentials, FakeUsage(), approvals, StaleApproval, UnsupportedDecision)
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
                self.assertEqual(call("POST", "/v1/approvals/decision", token, decision)[0], 409)
                self.assertEqual(call("GET", "/v1/state", token)[1]["approvals"], [])
                self.assertEqual(approvals.decisions, [("example", "deny")])
            finally:
                server.shutdown()
                serving.join()
                bridge.close()


if __name__ == "__main__":
    unittest.main()
