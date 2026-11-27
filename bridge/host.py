import fcntl
import json
import os
import shutil
import subprocess
import tempfile
import time
from datetime import datetime
from pathlib import Path

from .t3 import T3Client, T3Error

SCOPES = ("orchestration:read", "orchestration:operate")


def write_private(path, data):
    fd, name = tempfile.mkstemp(prefix=".write-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
            handle.write("\n")
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


class HostT3:
    """Keep a limited local T3 credential current without passing it to the watch."""

    def __init__(self, directory):
        self.path = directory / "t3-session.json"
        self.lock = directory / "t3-session.lock"

    def client(self):
        try:
            with self.lock.open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                try:
                    saved = json.loads(self.path.read_text(encoding="utf-8"))
                    expires = datetime.fromisoformat(saved["expiresAt"]).timestamp()
                    if expires > time.time() + 3 * 86400:
                        return T3Client(saved["token"], timeout=8)
                except (OSError, KeyError, TypeError, ValueError):
                    pass
                t3 = shutil.which("t3") or str(Path.home() / ".t3/bin/t3")
                args = [t3, "auth", "session", "issue", "--label", "T3 Code Watch Bridge",
                        "--ttl", "30d", "--json"]
                for scope in SCOPES:
                    args.extend(("--scope", scope))
                result = subprocess.run(args, capture_output=True, text=True, timeout=12, check=True)
                issued = json.loads(result.stdout)
                if set(issued["scopes"]) != set(SCOPES):
                    raise ValueError("Incorrect T3 credential scope.")
                saved = {key: issued[key] for key in ("token", "expiresAt", "sessionId")}
                client = T3Client(saved["token"], timeout=8)
                write_private(self.path, saved)
                return client
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
            raise T3Error("Could not obtain a scoped local T3 Code session.") from exc

    def get(self, path):
        return self.client().get(path)

    def rpc(self, method, payload):
        return self.client().rpc(method, payload)

    def dispatch(self, command):
        return self.client().dispatch(command)
