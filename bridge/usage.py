"""Read T3's provider quota windows without accessing provider credentials."""

import hashlib
import json
import math
import os
import re
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path


_DEFAULT_MAX_AGE = timedelta(minutes=6)
_CACHE_MAX_BYTES = 4 * 1024 * 1024
_AGY_REFRESH_SECONDS = 120
_ACTIVE_STATUSES = frozenset(("running", "starting", "preparing", "queued", "waiting"))
_CLI_ENV = (
    "HOME", "USER", "PATH", "LANG", "LC_ALL", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
    "XDG_CACHE_HOME", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS", "SSL_CERT_FILE",
    "SSL_CERT_DIR", "DISPLAY", "WAYLAND_DISPLAY",
)


def _agy_limits(output, observed):
    if not isinstance(output, dict) or output.get("status") != "SUCCESS" or output.get("num_turns") != 0:
        return None
    command = output.get("command") or {}
    if command.get("name") != "usage" or output.get("conversation_id"):
        return None
    windows = []
    for group in (command.get("data") or {}).get("groups", []):
        name = _text(group.get("name"))
        if not name:
            continue
        for bucket in group.get("buckets", []):
            bucket_id = _text(bucket.get("id"))
            label = _text(bucket.get("name"))
            remaining = bucket.get("remaining_fraction")
            if not bucket_id or not label or type(remaining) not in (int, float) or not 0 <= remaining <= 1:
                continue
            kind = {"5h": "session", "weekly": "weekly", "monthly": "monthly"}.get(bucket.get("window"), "other")
            entry = {"id": bucket_id, "kind": kind, "label": f"{name} · {label.removesuffix(' Remaining')}",
                     "usedPercent": round((1 - remaining) * 100, 4)}
            resets_at = _date(bucket.get("reset_time"))
            if resets_at is not None:
                entry["resetsAt"] = resets_at.isoformat()
            windows.append(entry)
    return {"checkedAt": observed.isoformat(), "windows": windows} if windows else None


def _agy_binary(config, provider):
    """Resolve only the single, explicit external CLI in its default account scope."""
    if (provider.get("driver") != "antigravity" or provider.get("enabled") is not True
            or provider.get("installed") is not True or provider.get("status") != "ready"):
        return None
    auth = provider.get("auth") or {}
    if auth.get("status") != "authenticated" or auth.get("type") != "oauth-personal":
        return None
    settings = (config.get("settings") or {}).get("providerInstances") or {}
    peers = [key for key, entry in settings.items() if entry.get("driver") == "antigravity"]
    if peers != [provider.get("instanceId")]:
        return None
    instance = settings[peers[0]]
    if instance.get("environment"):
        return None
    binary = (instance.get("config") or {}).get("binaryPath")
    if not isinstance(binary, str):
        return None
    path = Path(binary)
    return path if path.is_absolute() and path.name == "agy" and path.is_file() and os.access(path, os.X_OK) else None


def _probe_agy(binary, profile):
    env = {key: os.environ[key] for key in _CLI_ENV if key in os.environ}
    env.update(GEMINI_HOME=str(profile), AGY_ACP_FORCE_FILE_STORAGE="1", BROWSER="/bin/false")
    with tempfile.TemporaryDirectory(prefix="t3-watch-agy-") as cwd:
        def run(*args, timeout):
            return subprocess.run([str(binary), *args], cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                  capture_output=True, text=True, timeout=timeout, check=True).stdout

        version = re.fullmatch(r"1\.(\d+)\.(\d+)", run("--version", timeout=3).strip())
        if version is None or int(version[1]) < 5:
            return None
        output = json.loads(run("-p", "/usage", "--output-format", "json", timeout=15))
    return _agy_limits(output, datetime.now(timezone.utc))


class _AgyUsage:
    def __init__(self, state_dir):
        self.state_dir = state_dir
        self.lock = threading.Lock()
        self.key = None
        self.after = -math.inf
        self.limits = None
        self.running = False
        self._done = threading.Event()
        self._done.set()

    def get(self, config, provider, *, wait=False):
        binary = _agy_binary(config, provider)
        if binary is None:
            with self.lock:
                self.key, self.limits, self.after = None, None, -math.inf
            return None
        instance = provider["instanceId"]
        try:
            key = (instance, binary.resolve(strict=True))
        except OSError:
            return None
        with self.lock:
            if self.key != key:
                self.key, self.limits, self.after = key, None, -math.inf
            if not self.running and time.monotonic() >= self.after:
                self.running = True
                self._done.clear()
                threading.Thread(target=self._refresh, args=(key, binary), daemon=True,
                                 name="t3-watch-agy-quota").start()
            done = self._done
            limits = self.limits
        if wait and not done.is_set():
            done.wait(timeout=18)
            with self.lock:
                if self.key == key:
                    limits = self.limits
        return limits

    def _refresh(self, key, binary):
        limits = None
        try:
            digest = hashlib.sha256(key[0].encode()).hexdigest()
            profile = self.state_dir / "providers" / "antigravity" / digest
            if profile.is_dir():
                limits = _probe_agy(binary, profile)
        except (OSError, ValueError, TypeError, AttributeError, subprocess.SubprocessError):
            pass
        finally:
            with self.lock:
                if self.key == key:
                    if limits is not None:
                        self.limits = limits
                    self.after = time.monotonic() + _AGY_REFRESH_SECONDS
                self.running = False
                self._done.set()


def _text(value):
    return value.strip()[:160] if isinstance(value, str) and value.strip() else None


def _date(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(timezone.utc) if parsed.tzinfo is not None else None


def _percent(value):
    if type(value) in (int, float) and 0 <= value <= 100 and math.isfinite(value):
        return value
    return None


def _rows(provider, now, max_age, offline):
    provider_id = _text(provider.get("instanceId"))
    if not provider_id or provider.get("enabled") is not True:
        return []
    base = {
        "provider_id": provider_id,
        "provider": _text(provider.get("displayName")) or provider_id,
        "driver": _text(provider.get("driver")) or provider_id,
    }
    limits = provider.get("usageLimits")
    limits = limits if isinstance(limits, dict) else {}
    observed = _date(limits.get("checkedAt"))
    if observed:
        base["observed_at"] = observed.isoformat()
    windows = limits.get("windows")
    windows = windows if isinstance(windows, list) else []
    issue = limits.get("unavailable")
    stale = (
        offline
        or bool(issue)
        or provider.get("availability") == "unavailable"
        or observed is None
        or observed > now + timedelta(seconds=30)
        or now - observed > max_age
    )
    rows = []
    for window in windows:
        if not isinstance(window, dict):
            continue
        used_percent = _percent(window.get("usedPercent"))
        label = _text(window.get("label"))
        window_id = _text(window.get("id"))
        if used_percent is None or not label or not window_id:
            continue
        resets_at = _date(window.get("resetsAt"))
        reset_passed = resets_at is not None and resets_at <= now
        invalid_reset = "resetsAt" in window and resets_at is None
        row = {
            **base,
            "window_id": window_id,
            "kind": _text(window.get("kind")) or "other",
            "label": label,
            "used_percent": used_percent,
            "status": "stale" if stale or reset_passed or invalid_reset else "fresh",
        }
        if resets_at:
            row["resets_at"] = resets_at.isoformat()
        model = _text(window.get("model"))
        if model:
            row["model"] = model
        rows.append(row)
    if not rows:
        rows.append({**base, "label": "Limits unavailable", "status": "unavailable"})
    return rows


def windows_for_model(windows, provider_id, model):
    """Return the reported windows that could constrain this T3 model."""
    rows = [row for row in windows if row.get("provider_id") == provider_id and "used_percent" in row]
    model = model.lower()
    family = "gemini" if model == "antigravity-default" else model.partition("-")[0]

    def applies(row):
        explicit_model = row.get("model")
        if explicit_model:
            return explicit_model.lower() == model
        window_id = row.get("window_id", "")
        driver = row.get("driver", provider_id)
        if driver == "antigravity":
            pool, _, suffix = window_id.partition("-")
            if pool == "3p":
                return family in {"claude", "gpt"}
            if pool in {"gemini", "claude", "gpt"} and pool != family:
                return False
            if pool == "gemini":
                variant = suffix.partition("-")[0]
                if variant in {"argon", "carbon", "neon", "hydrogen"}:
                    return model.startswith(f"gemini-4-{variant}") or (
                        variant == "hydrogen" and model == "antigravity-default"
                    )
                # Carbon and Argon have dedicated meters when the account reports them.
                for variant in ("argon", "carbon"):
                    if model.startswith(f"gemini-4-{variant}"):
                        return not any(
                            item.get("window_id", "").startswith(f"gemini-{variant}-")
                            for item in rows
                        )
        if driver == "claudeAgent" and window_id.startswith("seven_day_"):
            scope = window_id.removeprefix("seven_day_")
            return model.removeprefix("claude-").replace("-", "_").startswith(scope)
        if driver == "opencode" and window_id.startswith("go_"):
            return model.startswith("opencode-go/")
        if driver == "cursor":
            other_models = not model.startswith(("auto", "default", "grok", "composer"))
            if other_models:
                return window_id == "apiPercentUsed"
            return window_id in {"apiPercentUsed", "autoPercentUsed"}
        return True

    return [row for row in rows if applies(row)]


def quota_pressure(windows, provider_id, model):
    """Return the current pressure from applicable, fresh provider reports."""
    rows = [row for row in windows_for_model(windows, provider_id, model) if row.get("status") == "fresh"]
    if not rows:
        return None
    if rows[0].get("driver", provider_id) == "cursor" and model.lower().startswith(
        ("auto", "default", "grok", "composer")
    ):
        # Both alternative pools must be constrained for Cursor's automatic modes.
        pools = {row["window_id"]: row["used_percent"] for row in rows}
        if not {"apiPercentUsed", "autoPercentUsed"} <= pools.keys():
            return None
        return min(pools["apiPercentUsed"], pools["autoPercentUsed"])
    return max(row["used_percent"] for row in rows)


def _parse_ts(value):
    parsed = _date(value)
    return parsed.timestamp() if parsed is not None else -1.0


def _is_subagent(thread):
    lineage = thread.get("lineage")
    return isinstance(lineage, dict) and bool(
        lineage.get("parentThreadId") or lineage.get("kind") == "subagent"
    )


def _select_active_thread(threads):
    """Choose the currently working thread, or else the most recently run thread."""
    candidates = []
    for thread in threads or ():
        if not isinstance(thread, dict):
            continue
        if thread.get("deletedAt") is not None or thread.get("archivedAt") is not None:
            continue
        selection = thread.get("modelSelection")
        if not isinstance(selection, dict):
            continue
        provider_id = _text(selection.get("instanceId"))
        model = _text(selection.get("model"))
        if not provider_id or not model:
            continue
        working = (
            thread.get("activeRunId") is not None
            or thread.get("pendingRuntimeRequest") is not None
            or bool(thread.get("pendingBackgroundTasks"))
            or thread.get("activityRunStatus") is not None
            or thread.get("status") in _ACTIVE_STATUSES
        )
        run_ts = max(
            _parse_ts(thread.get("activityRunStartedAt")),
            _parse_ts(thread.get("latestRunCompletedAt")),
            _parse_ts(thread.get("latestRunStartedAt")),
            _parse_ts(thread.get("latestRunRequestedAt")),
        )
        has_run = run_ts >= 0 or thread.get("latestRunId") is not None
        fallback_ts = max(
            _parse_ts(thread.get("latestUserMessageAt")),
            _parse_ts(thread.get("lastVisitedAt")),
            _parse_ts(thread.get("updatedAt")),
            _parse_ts(thread.get("createdAt")),
        )
        sort_key = (
            1 if working else 0,
            1 if working and not _is_subagent(thread) else 0,
            1 if has_run else 0,
            run_ts if working or has_run else -1.0,
            fallback_ts,
        )
        candidates.append((sort_key, provider_id, model, working))
    if not candidates:
        return None
    _, provider_id, model, working = max(candidates, key=lambda item: item[0])
    return {"provider_id": provider_id, "model": model, "working": working}


def _active_title(provider_name, driver, provider_id):
    if driver == "antigravity":
        return "Antigravity · Gemini"
    if driver == "codex":
        return "Codex"
    return provider_name or provider_id


def _pick_window(rows, kinds):
    matching = [row for row in rows if row.get("kind") in kinds and "used_percent" in row]
    if not matching:
        return None
    fresh = [row for row in matching if row.get("status") == "fresh"]
    pool = fresh or matching
    chosen = max(pool, key=lambda row: row["used_percent"])
    entry = {
        "label": "Session" if chosen.get("kind") == "session" else "Weekly",
        "used_percent": chosen["used_percent"],
        "status": chosen["status"],
    }
    if chosen.get("resets_at"):
        entry["resets_at"] = chosen["resets_at"]
    if chosen.get("observed_at"):
        entry["observed_at"] = chosen["observed_at"]
    return entry


def active_usage_summary(rows, threads):
    """Return session and weekly limits for the working or most recently used model."""
    selected = _select_active_thread(threads)
    if selected is None:
        return None
    provider_id = selected["provider_id"]
    model = selected["model"]
    provider_rows = [row for row in rows if row.get("provider_id") == provider_id]
    driver = (provider_rows[0].get("driver") if provider_rows else None) or provider_id
    provider_name = (provider_rows[0].get("provider") if provider_rows else None) or provider_id

    if driver == "antigravity":
        gemini_model = (
            model if (model.lower().startswith("gemini") or model.lower() == "antigravity-default")
            else "gemini-4-hydrogen"
        )
        applicable = [
            row for row in windows_for_model(rows, provider_id, gemini_model)
            if not row.get("window_id", "").startswith("3p-")
        ]
    else:
        applicable = windows_for_model(rows, provider_id, model)

    session = _pick_window(applicable, ("session",))
    weekly = _pick_window(applicable, ("weekly",)) or _pick_window(applicable, ("monthly",))
    result = {
        "provider_id": provider_id,
        "provider": provider_name,
        "driver": driver,
        "model": model,
        "title": _active_title(provider_name, driver, provider_id),
        "working": selected["working"],
    }
    if session is not None:
        result["session"] = session
    if weekly is not None:
        result["weekly"] = weekly
    return result


class Usage:
    """Use the server's live provider snapshot, with explicitly stale disk fallback."""

    def __init__(self, rpc=None, cache_dir=None, read_interval=15, get=None):
        self._rpc = rpc
        self._get = get
        t3_home = Path(os.environ.get("T3CODE_HOME", Path.home() / ".t3"))
        self._cache_dir = Path(cache_dir) if cache_dir else t3_home / "caches"
        self._read_interval = read_interval
        self._agy = _AgyUsage(t3_home / "userdata")
        self._lock = threading.Lock()
        self._last_read = -math.inf
        self._config = None
        self._last_good_config = None

    def _live_config(self):
        if self._rpc is None:
            return None
        with self._lock:
            if time.monotonic() - self._last_read >= self._read_interval:
                try:
                    config = self._rpc("server.getConfig", {})
                    if not isinstance(config, dict) or not isinstance(config.get("providers"), list):
                        config = None
                except (OSError, RuntimeError, ValueError):
                    config = None
                self._config = config
                if config is not None:
                    self._last_good_config = config
                self._last_read = time.monotonic()
            return self._config

    def providers(self):
        """Live provider capabilities for the bridge's local policy decisions."""
        config = self._live_config()
        return config["providers"] if config is not None else []

    def config(self):
        """Return the cached live server configuration when available."""
        return self._live_config()

    def provider_disabled_for_project(self, project_id, provider_id):
        """Check for a project explicitly opting out of the destination provider."""
        config = self._live_config() or {}
        override = config.get("settings", {}).get("projectSettingsOverrides", {}).get(project_id, {})
        return override.get("providerInstances", {}).get(provider_id, {}).get("enabled") is False

    def _disk_providers(self):
        for path in sorted(self._cache_dir.glob("*.json")):
            try:
                if path.is_symlink() or not path.is_file() or path.stat().st_size > _CACHE_MAX_BYTES:
                    continue
                provider = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(provider, dict) and provider.get("instanceId") == path.stem:
                yield provider

    def snapshot(self, *, wait=False):
        config = self._live_config()
        remembered = config or self._last_good_config
        now = datetime.now(timezone.utc)
        max_age = _DEFAULT_MAX_AGE
        if remembered is not None:
            providers = remembered["providers"]
            settings = remembered.get("settings")
            if isinstance(settings, dict):
                interval = settings.get("providerHealthRefreshInterval")
                if type(interval) in (int, float) and 0 < interval <= 900_000:
                    max_age = max(max_age, timedelta(milliseconds=interval) + timedelta(minutes=1))
        else:
            providers = self._disk_providers()
        rows = []
        for provider in providers:
            if not isinstance(provider, dict):
                continue
            reported = _rows(provider, now, max_age, offline=config is None)
            if (config is not None and provider.get("driver") == "antigravity" and reported
                    and not any(row["status"] == "fresh" for row in reported)):
                native_cli = self._agy.get(config, provider, wait=wait)
                if native_cli is not None:
                    reported = _rows({**provider, "usageLimits": native_cli}, now, max_age, offline=False)
            rows.extend(reported)
        return rows or [{"provider": "T3 Code", "label": "Limits unavailable", "status": "unavailable"}]

    def active_usage(self, rows):
        """Resolve session and weekly limits for the working or most recently used model."""
        if self._get is None:
            return None
        try:
            shell = self._get("/api/orchestration/shell?omitIdleSubagents=1")
        except (OSError, RuntimeError, ValueError):
            return None
        if not isinstance(shell, dict):
            return None
        return active_usage_summary(rows, shell.get("threads", []))
