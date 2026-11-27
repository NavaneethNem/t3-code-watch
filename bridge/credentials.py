import hashlib
import os
import re
import secrets
import sqlite3
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path

HEX = re.compile(r"[0-9a-f]{64}\Z")
BOOTSTRAP_LIFETIME = 900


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
            """)
        self.db.chmod(0o600)

    @contextmanager
    def connect(self):
        conn = sqlite3.connect(self.db, timeout=5)
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def issue(self, label):
        now = int(time.time())
        raw = secrets.token_hex(32)
        with self.connect() as conn:
            conn.execute("DELETE FROM enrollment WHERE expiration <= ?", (now,))
            conn.execute(
                "INSERT INTO enrollment (bootstrap, expiration, label) VALUES (?, ?, ?)",
                (digest(raw), now + BOOTSTRAP_LIFETIME, label),
            )
        return raw

    def pair(self, bootstrap, token):
        if not HEX.fullmatch(bootstrap) or not HEX.fullmatch(token) or bootstrap == token:
            return False
        now = int(time.time())
        bootstrap_hash = digest(bootstrap)
        token_hash = digest(token)
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT label, issued FROM enrollment WHERE bootstrap = ? AND expiration > ?",
                (bootstrap_hash, now),
            ).fetchone()
            if row is None:
                return False
            label, issued = row
            if issued is not None:
                return issued == token_hash and self.authorized_in(conn, token_hash)
            if self.authorized_in(conn, token_hash):
                return False
            conn.execute("INSERT INTO watch VALUES (?, ?, ?)", (token_hash, label, now))
            conn.execute("UPDATE enrollment SET issued = ? WHERE bootstrap = ?", (token_hash, bootstrap_hash))
            return True

    @staticmethod
    def authorized_in(conn, token_hash):
        return conn.execute("SELECT 1 FROM watch WHERE token = ?", (token_hash,)).fetchone() is not None

    def authorized(self, token):
        if not HEX.fullmatch(token):
            return False
        with self.connect() as conn:
            return self.authorized_in(conn, digest(token))

    def revoke(self, label):
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM enrollment WHERE label = ?", (label,))
            return conn.execute("DELETE FROM watch WHERE label = ?", (label,)).rowcount

    def devices(self):
        with self.connect() as conn:
            return conn.execute("SELECT label, created FROM watch ORDER BY created DESC").fetchall()


def tls_files(directory, create=False):
    cert, key = directory / "bridge.crt", directory / "bridge.key"
    if cert.exists() and key.exists():
        return cert, key
    if cert.exists() or key.exists():
        raise ValueError("The TLS certificate or key is missing. Restore the pair before starting the bridge.")
    if not create:
        raise ValueError("Run the host installer to create a TLS certificate and key.")
    temp_cert, temp_key = directory / ".bridge.crt.tmp", directory / ".bridge.key.tmp"
    try:
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
             "-noenc", "-days", "730", "-subj", "/CN=T3 Code Watch Bridge",
             "-addext", "basicConstraints=critical,CA:FALSE",
             "-addext", "keyUsage=critical,digitalSignature",
             "-addext", "extendedKeyUsage=serverAuth", "-out", str(temp_cert), "-keyout", str(temp_key)],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        temp_key.chmod(0o600)
        temp_cert.chmod(0o600)
        temp_key.replace(key)
        temp_cert.replace(cert)
    finally:
        temp_key.unlink(missing_ok=True)
        temp_cert.unlink(missing_ok=True)
    return cert, key
