import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from bridge.__main__ import cli, run
from bridge.credentials import CERT_LIFETIME_DAYS, Credentials, tls_files, tls_public_key_pin
from bridge.relay import relay_settings


class CliTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.xdg_home = Path(tmp.name)
        self.state_dir = self.xdg_home / "t3-watch-bridge"
        env = patch.dict(os.environ, {"XDG_STATE_HOME": str(self.xdg_home)})
        env.start()
        self.addCleanup(env.stop)

    def invoke(self, *argv):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with patch.object(sys, "argv", ["t3-watchctl", *argv]), redirect_stdout(stdout), redirect_stderr(stderr):
            run(cli())
        return stdout.getvalue(), stderr.getvalue()

    def _network(self):
        return json.loads((self.state_dir / "network.json").read_text(encoding="utf-8"))

    def test_init_and_renew_preserves_spki_pin(self):
        out, _ = self.invoke("init")
        self.assertEqual(out, "")
        self.assertEqual(self._network(), {
            "bind": "0.0.0.0",
            "port": 38463,
            "endpoint": None,
            "explicit_bind": False,
        })
        cert_file = self.state_dir / "bridge.crt"
        key_file = self.state_dir / "bridge.key"
        original_cert = cert_file.read_bytes()
        original_key = key_file.read_bytes()
        original_pin = tls_public_key_pin(self.state_dir)

        renew_out, _ = self.invoke("init", "--renew")
        self.assertIn("Renewed LAN TLS certificate (", renew_out)
        self.assertIn(f"pin {original_pin}", renew_out)
        self.assertEqual(tls_public_key_pin(self.state_dir), original_pin)
        self.assertEqual(key_file.read_bytes(), original_key)
        self.assertNotEqual(cert_file.read_bytes(), original_cert)
        self.assertEqual(self._network()["bind"], "0.0.0.0")

    def test_relay_prepare_set_url_and_init_lan_bind_behavior(self):
        self.invoke("init")
        bindings_file = self.xdg_home / "bindings.json"
        self.invoke("relay", "prepare", str(bindings_file))
        bindings = json.loads(bindings_file.read_text(encoding="utf-8"))
        staged = relay_settings(self.state_dir)
        self.assertEqual(staged["host_access"], bindings["WATCH_HOST_ACCESS"])
        self.assertEqual(staged["pending_client_access"], bindings["WATCH_CLIENT_ACCESS"])
        self.assertNotIn("client_access", staged)
        self.assertEqual(self._network()["bind"], "0.0.0.0")

        self.invoke("relay", "set-url", "https://t3-watch-relay.example.workers.dev:443/")
        active = relay_settings(self.state_dir)
        self.assertEqual(active["endpoint"], "https://t3-watch-relay.example.workers.dev")
        self.assertNotIn("pending_client_access", active)
        self.assertEqual(active["client_access"], bindings["WATCH_CLIENT_ACCESS"])
        self.assertEqual(self._network()["bind"], "127.0.0.1")
        self.assertFalse(self._network()["explicit_bind"])

        # Default pair emits relay fields once endpoint is configured.
        relay_uri, _ = self.invoke("pair")
        relay_query = parse_qs(urlsplit(relay_uri.strip()).query)
        self.assertEqual(relay_query["endpoint"], ["https://t3-watch-relay.example.workers.dev"])
        self.assertEqual(relay_query["relay_access"], [bindings["WATCH_CLIENT_ACCESS"]])
        self.assertIn("relay_key", relay_query)
        self.assertNotIn("public_key_pin", relay_query)

        # --lan pair warns on stderr while bridge binds 127.0.0.1.
        with patch("bridge.__main__.local_endpoint", return_value="https://192.168.1.50:38463"):
            _, err = self.invoke("pair", "--lan")
        self.assertIn("binds 127.0.0.1 (relay-only)", err)

        # init --lan switches bind to 0.0.0.0 with explicit_bind=True and keeps it on subsequent runs.
        self.invoke("init", "--lan")
        self.assertEqual(self._network()["bind"], "0.0.0.0")
        self.assertTrue(self._network()["explicit_bind"])
        self.invoke("init")
        self.assertEqual(self._network()["bind"], "0.0.0.0")
        self.assertTrue(self._network()["explicit_bind"])

        # Re-running relay set-url must not override an explicit LAN bind.
        self.invoke("relay", "set-url", "https://t3-watch-relay.example.workers.dev")
        self.assertEqual(self._network()["bind"], "0.0.0.0")

        with self.assertRaises(ValueError):
            self.invoke("init", "--lan", "--bind", "127.0.0.1")

    def test_pair_lan_read_only_devices_and_revoke(self):
        self.invoke("init")
        empty_devices, _ = self.invoke("devices")
        self.assertEqual(empty_devices.strip(), "No paired watches.")

        with patch("bridge.__main__.local_endpoint", return_value="https://192.168.1.50:38463"):
            ro_uri, ro_err = self.invoke("pair", "--lan", "--read-only", "--label", "Galaxy Watch 6")
        self.assertEqual(ro_err, "")
        parsed = urlsplit(ro_uri.strip())
        self.assertEqual(parsed.scheme, "t3watch")
        self.assertEqual(parsed.netloc, "pair")
        query = parse_qs(parsed.query)
        self.assertEqual(query["endpoint"], ["https://192.168.1.50:38463"])
        self.assertEqual(query["public_key_pin"], [tls_public_key_pin(self.state_dir)])

        ro_bootstrap = query["bootstrap"][0]
        with patch("bridge.__main__.local_endpoint", return_value="https://192.168.1.50:38463"):
            rw_uri, _ = self.invoke("pair", "--lan", "--label", "Galaxy Watch 6")
        rw_bootstrap = parse_qs(urlsplit(rw_uri.strip()).query)["bootstrap"][0]

        credentials = Credentials(self.state_dir)
        ro_token, rw_token = "a" * 64, "b" * 64
        self.assertTrue(credentials.pair(ro_bootstrap, ro_token))
        self.assertTrue(credentials.pair(rw_bootstrap, rw_token))
        self.assertTrue(credentials.authorized(ro_token))
        self.assertFalse(credentials.authorized(ro_token, write=True))
        self.assertTrue(credentials.authorized(rw_token, write=True))

        devices_out, _ = self.invoke("devices")
        lines = [line for line in devices_out.splitlines() if line.strip()]
        self.assertIn("ACCESS", lines[0])
        self.assertEqual(len(lines), 3)
        ro_device = next(device for device in credentials.devices() if device.read_only)
        rw_device = next(device for device in credentials.devices() if not device.read_only)
        self.assertTrue(any(ro_device.id in line and " ro " in line for line in lines[1:]))
        self.assertTrue(any(rw_device.id in line and " rw " in line for line in lines[1:]))

        # Revoke read-only device by ID without disturbing the other same-label device.
        rev_id_out, _ = self.invoke("revoke", ro_device.id)
        self.assertEqual(rev_id_out.strip(), f"Revoked 1 paired device credential(s) for {ro_device.id}.")
        self.assertFalse(credentials.authorized(ro_token))
        self.assertTrue(credentials.authorized(rw_token, write=True))

        # Revoke remaining device by label.
        rev_label_out, _ = self.invoke("revoke", "Galaxy Watch 6")
        self.assertEqual(rev_label_out.strip(), "Revoked 1 paired device credential(s) for Galaxy Watch 6.")
        self.assertFalse(credentials.authorized(rw_token))
        after_out, _ = self.invoke("devices")
        self.assertEqual(after_out.strip(), "No paired watches.")

    def test_doctor_checks_cert_days_and_relay_reachability(self):
        self.invoke("init")
        bindings_file = self.xdg_home / "bindings.json"
        self.invoke("relay", "prepare", str(bindings_file))
        self.invoke("relay", "set-url", "https://t3-watch-relay.example.workers.dev")

        class FakeHostT3:
            def __init__(self, _directory):
                pass

            def get(self, _path):
                return {"threads": [{"id": "t1"}]}

            def rpc(self, _method, _payload):
                return {
                    "providers": [{
                        "instanceId": "codex",
                        "displayName": "Codex",
                        "driver": "codex",
                        "enabled": True,
                        "usageLimits": {
                            "checkedAt": datetime.now(UTC).isoformat(),
                            "windows": [{"id": "primary", "kind": "session", "label": "Session", "usedPercent": 12.5}],
                        },
                    }],
                }

        with patch("bridge.__main__.HostT3", FakeHostT3), patch("bridge.relay.relay_reachable", return_value=True):
            ok_out, _ = self.invoke("doctor")
        self.assertIn("T3 Code connected. 1 thread(s), 1 provider(s).", ok_out)
        self.assertIn("Codex · Session · 12.5% used (fresh)", ok_out)
        self.assertIn("LAN TLS certificate valid for", ok_out)
        self.assertIn("Local bridge bound to 127.0.0.1:38463 (relay-only).", ok_out)
        self.assertIn("Remote relay reachable at https://t3-watch-relay.example.workers.dev.", ok_out)

        with patch("bridge.__main__.HostT3", FakeHostT3), patch("bridge.relay.relay_reachable", return_value=False):
            down_out, _ = self.invoke("doctor")
        self.assertIn(
            "WARNING: Remote relay configured at https://t3-watch-relay.example.workers.dev, but live check failed.",
            down_out,
        )

        # Expiring (< 30 days) and expired (< 0 days) certificate warnings.
        near_expiry = datetime.now(UTC) - timedelta(days=CERT_LIFETIME_DAYS - 10)
        with patch("bridge.credentials.datetime") as clock:
            clock.now.return_value = near_expiry
            tls_files(self.state_dir, renew=True)
        with patch("bridge.__main__.HostT3", FakeHostT3), patch("bridge.relay.relay_reachable", return_value=True):
            warn_out, _ = self.invoke("doctor")
        self.assertIn("WARNING: LAN TLS certificate expires in", warn_out)
        self.assertIn("Run: t3-watchctl init --renew", warn_out)

        expired = datetime.now(UTC) - timedelta(days=CERT_LIFETIME_DAYS + 2)
        with patch("bridge.credentials.datetime") as clock:
            clock.now.return_value = expired
            tls_files(self.state_dir, renew=True)
        with patch("bridge.__main__.HostT3", FakeHostT3), patch("bridge.relay.relay_reachable", return_value=True):
            expired_out, _ = self.invoke("doctor")
        self.assertIn("WARNING: LAN TLS certificate expired", expired_out)
        self.assertIn("Run: t3-watchctl init --renew", expired_out)


if __name__ == "__main__":
    unittest.main()
