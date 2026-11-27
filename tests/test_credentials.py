import contextlib
import hashlib
import sqlite3
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from bridge.credentials import (
    BOOTSTRAP_LIFETIME,
    CERT_LIFETIME_DAYS,
    DEVICE_LIFETIME,
    LAST_SEEN_INTERVAL,
    Credentials,
    tls_days_remaining,
    tls_files,
    tls_public_key_pin,
)


class CredentialsTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)

    def test_device_scope_and_revoke_by_id_do_not_affect_other_same_label_devices(self):
        credentials = Credentials(self.directory)
        read_only = credentials.issue("Galaxy Watch 6", read_only=True)
        writable = credentials.issue("Galaxy Watch 6")
        monitor_token, control_token = "a" * 64, "b" * 64
        self.assertTrue(credentials.can_pair(read_only, monitor_token))
        self.assertEqual(credentials.devices(), [])
        self.assertFalse(credentials.authorized(monitor_token))
        self.assertTrue(credentials.pair(read_only, monitor_token))
        self.assertTrue(credentials.pair(writable, control_token))
        self.assertTrue(credentials.can_pair(read_only, monitor_token))
        self.assertFalse(credentials.can_pair(read_only, control_token))
        self.assertTrue(credentials.authorized(monitor_token))
        self.assertFalse(credentials.authorized(monitor_token, write=True))
        self.assertTrue(credentials.authorized(control_token, write=True))

        devices = credentials.devices()
        self.assertEqual(len({device.id for device in devices}), 2)
        monitor = next(device for device in devices if device.read_only)
        self.assertEqual(credentials.revoke_device(monitor.id), 1)
        self.assertFalse(credentials.can_pair(read_only, monitor_token))
        self.assertFalse(credentials.authorized(monitor_token))
        self.assertTrue(credentials.authorized(control_token, write=True))
        self.assertEqual(credentials.revoke_device(monitor.id), 0)
        self.assertNotIn(control_token.encode("ascii"), credentials.db.read_bytes())

    def test_last_seen_is_throttled_and_expired_credentials_cannot_authorize(self):
        with patch("bridge.credentials.time.time", return_value=1000) as clock:
            credentials = Credentials(self.directory)
            bootstrap = credentials.issue("Watch")
            token = "a" * 64
            self.assertTrue(credentials.pair(bootstrap, token))
            clock.return_value += BOOTSTRAP_LIFETIME
            self.assertFalse(credentials.can_pair(bootstrap, token))
            self.assertTrue(credentials.authorized(token, touch=False))
            self.assertIsNone(credentials.devices()[0].last_seen)
            self.assertTrue(credentials.authorized(token))
            seen = int(clock.return_value)
            self.assertEqual(credentials.devices()[0].last_seen, seen)
            clock.return_value += LAST_SEEN_INTERVAL - 1
            self.assertTrue(credentials.authorized(token))
            self.assertEqual(credentials.devices()[0].last_seen, seen)
            clock.return_value += 1
            self.assertTrue(credentials.authorized(token))
            self.assertEqual(credentials.devices()[0].last_seen, seen + LAST_SEEN_INTERVAL)
            clock.return_value = 1000 + DEVICE_LIFETIME
            self.assertFalse(credentials.authorized(token))

    def test_migrates_previous_schema_without_changing_tokens(self):
        token = "a" * 64
        token_hash = hashlib.sha256(token.encode("ascii")).hexdigest()
        with contextlib.closing(sqlite3.connect(self.directory / "devices.sqlite")) as old, old:
            old.execute("CREATE TABLE watch (token TEXT PRIMARY KEY, label TEXT NOT NULL, created INTEGER NOT NULL)")
            old.execute("INSERT INTO watch VALUES (?, ?, ?)", (token_hash, "Existing watch", 1000))
        with patch("bridge.credentials.time.time", return_value=2000) as clock:
            credentials = Credentials(self.directory)
            self.assertTrue(credentials.authorized(token, write=True))
            migrated = credentials.devices()[0]
            self.assertEqual(migrated.created, 1000)
            self.assertEqual(migrated.expires_at, 2000 + DEVICE_LIFETIME)
            clock.return_value += 60
            self.assertEqual(Credentials(self.directory).devices()[0], migrated)

    def test_certify_renewal_preserves_key_pin_and_changes_only_certificate(self):
        past = datetime.now(UTC) - timedelta(days=CERT_LIFETIME_DAYS + 1)
        with patch("bridge.credentials.datetime") as clock:
            clock.now.return_value = past
            cert, key = tls_files(self.directory, create=True)
        original_cert, original_key = cert.read_bytes(), key.read_bytes()
        original_pin = tls_public_key_pin(self.directory)
        self.assertLess(tls_days_remaining(self.directory), 0)
        self.assertEqual(tls_files(self.directory, create=True), (cert, key))
        self.assertEqual(cert.read_bytes(), original_cert)

        self.assertEqual(tls_files(self.directory, renew=True), (cert, key))
        self.assertNotEqual(cert.read_bytes(), original_cert)
        self.assertEqual(key.read_bytes(), original_key)
        self.assertEqual(tls_public_key_pin(self.directory), original_pin)
        self.assertGreater(tls_days_remaining(self.directory), CERT_LIFETIME_DAYS - 2)
        self.assertEqual(cert.stat().st_mode & 0o777, 0o600)
        self.assertEqual(key.stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
