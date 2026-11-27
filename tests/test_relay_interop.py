import base64
import json
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from bridge.credentials import Credentials
from bridge.relay import Relay, load_key, prepare, public_der, relay_settings
from bridge.server import Bridge
from tests.test_bridge import FakeApprovals, FakeUsage

ROOT = Path(__file__).resolve().parents[1]
REQUEST_ID = "53e5c1b8-854d-4429-a7ac-098943a4e7b9"
MATERIAL = bytes(range(32))
# Protocol v1 with nonce 14..1f, request ID above, and JSON {"ok":true}.
GOLDEN_RESPONSE = base64.b64decode(
    "ARQVFhcYGRobHB0eH0H82388VdlltcI/UgQmKQ3JMhNtOahIJNC9mGdKRJ4fY2U80IKsKS9TOHo5e/9mNFJyFC"
    "evaqYunsDYsIvkNIH9lvAvHkSvjxjGOFwGg1JKm6CqqjY5BVvizH02kQ=="
)


@unittest.skipUnless(shutil.which("javac") and shutil.which("java"), "Java compiler and runtime required")
class RelayInteropTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        classes = tempfile.TemporaryDirectory()
        cls.addClassCleanup(classes.cleanup)
        cls.classes = classes.name
        subprocess.run(
            ["javac", "--release", "11", "-d", cls.classes,
             ROOT / "watch/src/dev/t3code/watch/RelayCrypto.java",
             ROOT / "tests/java/RelayInterop.java"],
            check=True, timeout=30,
        )

    def java(self, operation, *parts):
        payload = b"\n".join([operation.encode("ascii"), *(base64.b64encode(part) for part in parts)]) + b"\n"
        result = subprocess.run(
            ["java", "-cp", self.classes, "dev.t3code.watch.RelayInterop"],
            input=payload, capture_output=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        return base64.b64decode(result.stdout)

    def test_python_and_java_agree_on_v1_golden_response(self):
        with patch("bridge.relay.secrets.token_bytes", return_value=bytes(range(20, 32))):
            self.assertEqual(Relay.seal(AESGCM(MATERIAL), REQUEST_ID, 200, {"ok": True}), GOLDEN_RESPONSE)
        self.assertEqual(json.loads(self.java("open", MATERIAL, GOLDEN_RESPONSE)), {
            "id": REQUEST_ID, "status": 200, "data": {"ok": True},
        })

    def test_java_pair_request_round_trips_through_python_relay(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            credentials = Credentials(root)
            prepare(root, root / "bindings.json")
            settings = relay_settings(root)
            settings["endpoint"] = "https://example.invalid"
            bridge = Bridge(credentials, FakeUsage(), FakeApprovals())
            self.addCleanup(bridge.close)
            relay = Relay(bridge, settings)
            token = "9" * 64
            body = json.dumps({
                "id": REQUEST_ID,
                "ts": int(time.time()),
                "path": "/v1/pair",
                "token": credentials.issue("Java interoperability"),
                "body": {"token": token},
            }).encode()
            packet = self.java("wrap", public_der(load_key(root)), MATERIAL, bytes(range(12)), body)
            response = relay.exchange(packet)
            self.assertIsNotNone(response)
            self.assertEqual(json.loads(self.java("open", MATERIAL, response)), {
                "id": REQUEST_ID, "status": 200, "data": {"ok": True},
            })
            self.assertTrue(credentials.authorized(token))
