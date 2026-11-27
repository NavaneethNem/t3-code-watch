import fcntl
import hashlib
import math
import os
import re
import secrets
import sqlite3
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

HEX = re.compile(r"[0-9a-f]{64}\Z")
BOOTSTRAP_LIFETIME = 900
DEVICE_LIFETIME = 365 * 86_400
LAST_SEEN_INTERVAL = 60
CERT_LIFETIME_DAYS = 730


def state_dir():
    root = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state"))
    return root / "t3-watch-bridge"


def private_dir(path):
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_symlink() or path.stat().st_uid != os.getuid():
        raise ValueError("The bridge state directory must be owned by this user.")
    path.chmod(0o700)
    return path


def digest(value):
    return hashlib.sha256(value.encode("ascii")).hexdigest()


def valid_token(value):
    return isinstance(value, str) and HEX.fullmatch(value) is not None


@dataclass(frozen=True)
class Device:
    id: str
    label: str
    created: int
    last_seen: int | None
    expires_at: int
    read_only: bool


class Credentials:
    def __init__(self, directory):
        self.directory = private_dir(directory)
        self.db = directory / "devices.sqlite"
        with self.connect() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS enrollment (
                    bootstrap TEXT PRIMARY KEY,
                    expiration INTEGER NOT NULL,
                    label TEXT NOT NULL,
                    issued TEXT
                );
                CREATE TABLE IF NOT EXISTS watch (
                    token TEXT PRIMARY KEY,
                    label TEXT NOT NULL,
                    created INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS enrollment_options (
                    bootstrap TEXT PRIMARY KEY REFERENCES enrollment(bootstrap) ON DELETE CASCADE,
                    read_only INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS device_info (
                    token TEXT PRIMARY KEY REFERENCES watch(token) ON DELETE CASCADE,
                    id TEXT NOT NULL UNIQUE,
                    last_seen INTEGER,
                    expires_at INTEGER NOT NULL,
                    read_only INTEGER NOT NULL
                );
            """)
            conn.execute("BEGIN IMMEDIATE")
            # Separate metadata keeps the original token rows and existing pairings intact.
            conn.execute("""
                INSERT INTO device_info (token, id, expires_at, read_only)
                SELECT watch.token, lower(hex(randomblob(16))), ?, 0
                FROM watch LEFT JOIN device_info USING (token)
                WHERE device_info.id IS NULL
            """, (int(time.time()) + DEVICE_LIFETIME,))
        self.db.chmod(0o600)

    @contextmanager
    def connect(self):
        conn = sqlite3.connect(self.db, timeout=5)
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            with conn:
                yield conn
        finally:
            conn.close()

    def issue(self, label, read_only=False):
        now = int(time.time())
        raw = secrets.token_hex(32)
        bootstrap_hash = digest(raw)
        with self.connect() as conn:
            conn.execute("DELETE FROM enrollment WHERE expiration <= ?", (now,))
            conn.execute(
                "INSERT INTO enrollment (bootstrap, expiration, label) VALUES (?, ?, ?)",
                (bootstrap_hash, now + BOOTSTRAP_LIFETIME, label),
            )
            if read_only:
                conn.execute("INSERT INTO enrollment_options VALUES (?, 1)", (bootstrap_hash,))
        return raw

    @staticmethod
    def _pairing(conn, bootstrap_hash, token_hash, now):
        row = conn.execute("""
            SELECT enrollment.label, enrollment.issued, coalesce(enrollment_options.read_only, 0)
            FROM enrollment LEFT JOIN enrollment_options USING (bootstrap)
            WHERE bootstrap = ? AND expiration > ?
        """, (bootstrap_hash, now)).fetchone()
        if row is None:
            return None
        label, issued, read_only = row
        if issued is not None:
            return row if issued == token_hash and Credentials._device(conn, token_hash, now) else None
        if conn.execute("SELECT 1 FROM watch WHERE token = ?", (token_hash,)).fetchone():
            return None
        return row

    def can_pair(self, bootstrap, token):
        if not valid_token(bootstrap) or not valid_token(token) or bootstrap == token:
            return False
        with self.connect() as conn:
            return self._pairing(conn, digest(bootstrap), digest(token), int(time.time())) is not None

    def pair(self, bootstrap, token):
        if not valid_token(bootstrap) or not valid_token(token) or bootstrap == token:
            return False
        now = int(time.time())
        bootstrap_hash = digest(bootstrap)
        token_hash = digest(token)
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = self._pairing(conn, bootstrap_hash, token_hash, now)
            if row is None:
                return False
            label, issued, read_only = row
            if issued is None:
                conn.execute("INSERT INTO watch VALUES (?, ?, ?)", (token_hash, label, now))
                conn.execute("""
                    INSERT INTO device_info (token, id, expires_at, read_only) VALUES (?, ?, ?, ?)
                """, (token_hash, secrets.token_hex(16), now + DEVICE_LIFETIME, read_only))
                conn.execute("UPDATE enrollment SET issued = ? WHERE bootstrap = ?", (token_hash, bootstrap_hash))
            return True

    @staticmethod
    def _device(conn, token_hash, now):
        return conn.execute("""
            SELECT read_only, last_seen
            FROM device_info JOIN watch USING (token)
            WHERE token = ? AND expires_at > ?
        """, (token_hash, now)).fetchone()

    def authorized(self, token, write=False, touch=True):
        if not valid_token(token):
            return False
        now = int(time.time())
        token_hash = digest(token)
        with self.connect() as conn:
            device = self._device(conn, token_hash, now)
            if device is None or (write and device[0]):
                return False
            last_seen = device[1]
            if touch and (last_seen is None or now - last_seen >= LAST_SEEN_INTERVAL):
                conn.execute("""
                    UPDATE device_info SET last_seen = ?
                    WHERE token = ? AND (last_seen IS NULL OR last_seen <= ?)
                """, (now, token_hash, now - LAST_SEEN_INTERVAL))
            return True

    def revoke(self, label):
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM enrollment WHERE label = ?", (label,))
            return conn.execute("DELETE FROM watch WHERE label = ?", (label,)).rowcount

    def revoke_device(self, device_id):
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT token FROM device_info WHERE id = ?", (device_id,)).fetchone()
            if row is None:
                return 0
            token, = row
            conn.execute("DELETE FROM enrollment WHERE issued = ?", (token,))
            return conn.execute("DELETE FROM watch WHERE token = ?", (token,)).rowcount

    def devices(self):
        with self.connect() as conn:
            rows = conn.execute("""
                SELECT id, label, created, last_seen, expires_at, read_only
                FROM watch JOIN device_info USING (token) ORDER BY created DESC, id
            """)
            return [Device(id_, label, created, last_seen, expires_at, bool(read_only))
                    for id_, label, created, last_seen, expires_at, read_only in rows]


def _replace_private(path, content):
    fd, temp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def _new_certificate(key):
    now = datetime.now(UTC)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "T3 Code Watch Bridge")])
    return (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=CERT_LIFETIME_DAYS))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.KeyUsage(
            digital_signature=True, content_commitment=False, key_encipherment=False,
            data_encipherment=False, key_agreement=False, key_cert_sign=False,
            crl_sign=False, encipher_only=False, decipher_only=False,
        ), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .sign(key, hashes.SHA256())
    )


def tls_files(directory, create=False, renew=False):
    """Find or create the LAN certificate; replace it explicitly without rotating its key."""
    cert, key = directory / "bridge.crt", directory / "bridge.key"
    if not (create or renew):
        if cert.is_file() and key.is_file():
            return cert, key
        raise ValueError("The bridge TLS certificate or key is missing. Run t3-watchctl init.")

    private_dir(directory)
    fd = os.open(directory / ".tls.lock", os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(fd, "wb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if cert.is_file() and key.is_file() and not renew:
            return cert, key
        if key.is_file():
            private_key = serialization.load_pem_private_key(key.read_bytes(), password=None)
        elif cert.exists() or renew:
            raise ValueError("The bridge TLS key is missing. Restore it to preserve existing watch pins.")
        else:
            private_key = ec.generate_private_key(ec.SECP256R1())
            _replace_private(key, private_key.private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
            ))
        replacement = _new_certificate(private_key)
        _replace_private(cert, replacement.public_bytes(serialization.Encoding.PEM))
    return cert, key


def _certificate(directory):
    cert, _ = tls_files(directory)
    return x509.load_pem_x509_certificate(cert.read_bytes())


def tls_days_remaining(directory):
    remaining = _certificate(directory).not_valid_after_utc - datetime.now(UTC)
    return math.floor(remaining.total_seconds() / 86_400)


def tls_public_key_pin(directory):
    der = _certificate(directory).public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return hashlib.sha256(der).hexdigest()
