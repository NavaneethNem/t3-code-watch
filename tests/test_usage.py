import json
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from bridge.usage import (
    Usage,
    _AgyUsage,
    _agy_binary,
    _agy_limits,
    _probe_agy,
    active_usage_summary,
    quota_pressure,
    windows_for_model,
)


def reported_provider(windows, *, driver="codex", instance="work", observed=None, issue=None):
    return {
        "instanceId": instance,
        "driver": driver,
        "displayName": "Work",
        "enabled": True,
        "auth": {"email": "account@example.test"},
        "usageLimits": {
            "checkedAt": (observed or datetime.now(timezone.utc)).isoformat(),
            "windows": windows,
            "unavailable": issue,
        },
    }


def window(name, percent, **fields):
    return {"id": name, "kind": "session", "label": name, "usedPercent": percent, **fields}


class UsageTests(unittest.TestCase):
    def test_uses_zero_turn_antigravity_usage_report(self):
        response = {
            "status": "SUCCESS", "conversation_id": "", "num_turns": 0,
            "command": {"name": "usage", "data": {"groups": [{
                "name": "Gemini Models", "buckets": [
                    {"id": "gemini-weekly", "window": "weekly", "name": "Weekly Limit Remaining",
                     "remaining_fraction": 0.225, "reset_time": "2080-11-27T09:30:45Z"},
                    {"id": "broken", "window": "5h", "name": "Invalid", "remaining_fraction": -0.5},
                ],
            }] }},
        }
        observed = datetime.now(timezone.utc)
        limits = _agy_limits(response, observed)
        provider = reported_provider([], driver="antigravity", instance="antigravity")
        provider["usageLimits"] = limits
        rows = Usage(rpc=lambda *_: {"providers": [provider]}).snapshot()
        self.assertEqual(quota_pressure(rows, "antigravity", "gemini-4-hydrogen"), 77.5)
        self.assertEqual(rows[0]["observed_at"], observed.isoformat())
        self.assertEqual(rows[0]["resets_at"], "2080-11-27T09:30:45+00:00")
        self.assertIsNone(_agy_limits({**response, "num_turns": 1}, observed))

    def test_antigravity_cli_probe_requires_known_default_scope(self):
        with tempfile.TemporaryDirectory() as directory:
            binary = Path(directory, "agy")
            binary.touch(mode=0o700)
            entry = {"driver": "antigravity", "enabled": True, "config": {"binaryPath": str(binary)}}
            provider = {
                "driver": "antigravity", "instanceId": "antigravity", "status": "ready",
                "enabled": True, "installed": True,
                "auth": {"status": "authenticated", "type": "oauth-personal"},
            }
            def config(instances):
                return {"settings": {"providerInstances": instances}}
            self.assertEqual(_agy_binary(config({"antigravity": entry}), provider), binary)
            self.assertIsNone(_agy_binary(config({"antigravity": entry, "work": entry}), provider))
            custom_env = {**entry, "environment": [{"key": "XDG_CONFIG_HOME", "value": "/elsewhere"}]}
            self.assertIsNone(_agy_binary(config({"antigravity": custom_env}), provider))

    def test_can_read_explicit_destination_provider_opt_out(self):
        config = {
            "providers": [],
            "settings": {"projectSettingsOverrides": {"private": {
                "providerInstances": {"antigravity": {"enabled": False}},
            }}},
        }
        usage = Usage(rpc=lambda *_: config)
        self.assertTrue(usage.provider_disabled_for_project("private", "antigravity"))
        self.assertFalse(usage.provider_disabled_for_project("other", "antigravity"))

    def test_projects_live_limits_without_account_metadata(self):
        active = reported_provider([window("primary", 83.25)])
        unavailable = reported_provider([], driver="antigravity", instance="gemini")
        disabled = {**active, "instanceId": "disabled", "enabled": False}
        usage = Usage(rpc=lambda *_: {"providers": [active, unavailable, disabled]})
        first, second = usage.snapshot()
        self.assertEqual((first["status"], first["used_percent"]), ("fresh", 83.25))
        self.assertEqual(second["status"], "unavailable")
        self.assertNotIn("used_percent", second)
        self.assertNotIn("account@example.test", json.dumps(usage.snapshot()))

    def test_offline_cache_marks_limits_stale(self):
        active = reported_provider([window("primary", 99)])
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, "work.json").write_text(json.dumps(active), encoding="utf-8")
            rows = Usage(cache_dir=directory).snapshot()
        self.assertEqual(rows[0]["status"], "stale")
        self.assertIsNone(quota_pressure(rows, "work", "gpt-6-sol"))

    def test_expired_window_and_failed_probe_are_stale(self):
        yesterday = datetime.now(timezone.utc) - timedelta(days=1)
        expired = reported_provider([window("primary", 99, resetsAt=yesterday.isoformat())])
        failed = reported_provider([window("weekly", 97)], instance="old", issue={"reason": "probeFailed"})
        old = reported_provider([window("primary", 98)], instance="stale", observed=yesterday)
        usage = Usage(rpc=lambda *_: {"providers": [expired, failed, old]})
        self.assertEqual([row["status"] for row in usage.snapshot()], ["stale"] * 3)

    def test_antigravity_only_uses_applicable_model_pools(self):
        active = reported_provider(
            [window("gemini-weekly", 35), window("gemini-carbon-wtu-weekly", 93), window("3p-weekly", 94)],
            driver="antigravity",
        )
        rows = Usage(rpc=lambda *_: {"providers": [active]}).snapshot()
        self.assertEqual(quota_pressure(rows, "work", "gemini-4-hydrogen"), 35)
        self.assertEqual(quota_pressure(rows, "work", "gemini-4-carbon"), 93)
        self.assertEqual(quota_pressure(rows, "work", "claude-opus-4-6"), 94)

    def test_cursor_automatic_modes_need_both_alternative_pools(self):
        active = reported_provider(
            [window("totalPercentUsed", 100), window("apiPercentUsed", 92), window("autoPercentUsed", 20)],
            driver="cursor",
        )
        rows = Usage(rpc=lambda *_: {"providers": [active]}).snapshot()
        self.assertEqual(quota_pressure(rows, "work", "composer-2.5"), 20)
        self.assertEqual(quota_pressure(rows, "work", "claude-opus-5-5"), 92)
        self.assertEqual(len(windows_for_model(rows, "work", "composer-2.5")), 2)

    def test_active_usage_summary_prefers_working_or_latest_run_and_matches_model_pool(self):
        rows = [
            {"provider_id": "codex", "provider": "Codex", "driver": "codex",
             "window_id": "primary", "kind": "session", "label": "Session", "used_percent": 100, "status": "fresh"},
            {"provider_id": "codex", "provider": "Codex", "driver": "codex",
             "window_id": "secondary", "kind": "weekly", "label": "Weekly", "used_percent": 69, "status": "fresh"},
            {"provider_id": "antigravity", "provider": "Antigravity", "driver": "antigravity",
             "window_id": "gemini-5h", "kind": "session", "label": "Gemini Models · Five Hour Limit",
             "used_percent": 4.2, "status": "fresh"},
            {"provider_id": "antigravity", "provider": "Antigravity", "driver": "antigravity",
             "window_id": "gemini-weekly", "kind": "weekly", "label": "Gemini Models · Weekly Limit",
             "used_percent": 23.5, "status": "fresh"},
            {"provider_id": "antigravity", "provider": "Antigravity", "driver": "antigravity",
             "window_id": "3p-5h", "kind": "session", "label": "Claude and GPT models · Five Hour Limit",
             "used_percent": 99, "status": "fresh"},
            {"provider_id": "antigravity", "provider": "Antigravity", "driver": "antigravity",
             "window_id": "3p-weekly", "kind": "weekly", "label": "Claude and GPT models · Weekly Limit",
             "used_percent": 98, "status": "fresh"},
        ]
        threads = [
            {
                "id": "old-codex",
                "status": "completed",
                "latestRunCompletedAt": "2026-11-26T18:00:00Z",
                "updatedAt": "2026-11-26T20:00:00Z",
                "modelSelection": {"instanceId": "codex", "model": "gpt-6.2-sol"},
            },
            {
                "id": "recent-agy",
                "status": "completed",
                "latestRunCompletedAt": "2026-11-26T19:00:00Z",
                "updatedAt": "2026-11-26T19:00:00Z",
                "modelSelection": {"instanceId": "antigravity", "model": "gemini-4-hydrogen"},
            },
        ]
        summary = active_usage_summary(rows, threads)
        self.assertEqual(summary["provider_id"], "antigravity")
        self.assertEqual(summary["title"], "Antigravity · Gemini")
        self.assertFalse(summary["working"])
        self.assertEqual(summary["session"]["used_percent"], 4.2)
        self.assertEqual(summary["weekly"]["used_percent"], 23.5)

        for model, family in (("claude-opus-4-6", "Claude"), ("gpt-oss-120b", "GPT")):
            with self.subTest(model=model):
                threads[1]["modelSelection"] = {"instanceId": "antigravity", "model": model}
                filtered = active_usage_summary(rows, threads)
                self.assertEqual(filtered["title"], f"Antigravity · {family}")
                self.assertEqual(filtered["session"]["used_percent"], 99)
                self.assertEqual(filtered["weekly"]["used_percent"], 98)

        missing_pool = active_usage_summary(
            [row for row in rows if not row["window_id"].startswith("3p-")], threads,
        )
        self.assertNotIn("session", missing_pool)
        self.assertNotIn("weekly", missing_pool)

        # An actively running Codex thread takes precedence over an older idle Antigravity thread.
        threads[0]["activeRunId"] = "run-now"
        threads[0]["status"] = "running"
        working = active_usage_summary(rows, threads)
        self.assertEqual(working["provider_id"], "codex")
        self.assertEqual(working["title"], "Codex")
        self.assertTrue(working["working"])
        self.assertEqual((working["session"]["used_percent"], working["weekly"]["used_percent"]), (100, 69))

        # Unavailable provider metrics stay unavailable instead of falling back to Codex.
        threads[0]["modelSelection"] = {"instanceId": "claudeAgent", "model": "claude-sonnet-4-6"}
        unavailable = active_usage_summary(rows, threads)
        self.assertEqual(unavailable["provider_id"], "claudeAgent")
        self.assertNotIn("session", unavailable)
        self.assertNotIn("weekly", unavailable)

    def test_active_usage_summary_preserves_monthly_label_and_prefers_fresh_window(self):
        threads = [{"modelSelection": {"instanceId": "work", "model": "claude-sonnet-4-6"}}]
        session = {"provider_id": "work", "window_id": "session", "kind": "session", "used_percent": 40,
                   "status": "fresh"}
        monthly = {"provider_id": "work", "window_id": "month", "kind": "monthly", "used_percent": 60,
                   "status": "fresh"}
        weekly = {"provider_id": "work", "window_id": "week", "kind": "weekly", "used_percent": 30,
                  "status": "fresh"}
        summary = active_usage_summary([session, monthly], threads)
        self.assertEqual(summary["session"]["label"], "Session")
        self.assertEqual(summary["weekly"]["label"], "Monthly")
        self.assertEqual(summary["weekly"]["used_percent"], 60)
        summary = active_usage_summary([monthly, weekly], threads)
        self.assertEqual(summary["weekly"]["label"], "Weekly")
        summary = active_usage_summary([monthly, {**weekly, "status": "stale"}], threads)
        self.assertEqual(summary["weekly"]["label"], "Monthly")

    def test_agy_wait_and_transient_failure_preserves_prior_limits(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            binary = root / "agy"
            binary.touch(mode=0o700)
            provider = {
                "driver": "antigravity", "instanceId": "antigravity", "status": "ready",
                "enabled": True, "installed": True,
                "auth": {"status": "authenticated", "type": "oauth-personal"},
            }
            config = {"settings": {"providerInstances": {
                "antigravity": {"driver": "antigravity", "enabled": True, "config": {"binaryPath": str(binary)}},
            }}}
            import hashlib
            digest = hashlib.sha256(b"antigravity").hexdigest()
            (root / "providers" / "antigravity" / digest).mkdir(parents=True)
            agy = _AgyUsage(root)
            sample = {"checkedAt": datetime.now(timezone.utc).isoformat(), "windows": [window("gemini-5h", 42)]}
            with patch("bridge.usage._probe_agy", return_value=sample):
                self.assertEqual(agy.get(config, provider, wait=True), sample)
            with patch("bridge.usage._probe_agy", return_value=None):
                agy.after = 0
                self.assertEqual(agy.get(config, provider, wait=True), sample)

    def test_probe_agy_version_checks(self):
        usage_payload = json.dumps({
            "status": "SUCCESS",
            "conversation_id": "",
            "num_turns": 0,
            "command": {
                "name": "usage",
                "data": {"groups": [{
                    "name": "Gemini Models",
                    "buckets": [{
                        "id": "gemini-5h",
                        "window": "5h",
                        "name": "Five Hour Limit Remaining",
                        "remaining_fraction": 0.75,
                    }],
                }]},
            },
        })

        for rejected in ("1.4.9\n", "dev\n"):
            with self.subTest(version=rejected.strip()):
                calls = []

                def fake_run(cmd, **_kwargs):
                    calls.append(cmd)
                    return subprocess.CompletedProcess(cmd, 0, stdout=rejected)

                with patch("bridge.usage.subprocess.run", side_effect=fake_run):
                    self.assertIsNone(_probe_agy(Path("/usr/bin/agy"), Path("/tmp/profile")))
                self.assertEqual(len(calls), 1)

        for accepted in ("1.5.0\n", "2.0.0\n", "2.10.1\n"):
            with self.subTest(version=accepted.strip()):
                calls = []
                envs = []

                def fake_run(cmd, **kwargs):
                    calls.append(cmd)
                    envs.append(kwargs["env"])
                    stdout = accepted if "--version" in cmd else usage_payload
                    return subprocess.CompletedProcess(cmd, 0, stdout=stdout)

                with patch("bridge.usage.subprocess.run", side_effect=fake_run):
                    result = _probe_agy(Path("/usr/bin/agy"), Path("/tmp/profile"))
                self.assertIsNotNone(result)
                self.assertEqual(result["windows"][0]["usedPercent"], 25.0)
                self.assertEqual(len(calls), 2)
                self.assertEqual(envs[0]["GEMINI_HOME"], "/tmp/profile")
                self.assertEqual(envs[0]["AGY_ACP_FORCE_FILE_STORAGE"], "1")
                self.assertEqual(envs[0]["BROWSER"], "/bin/false")

    def test_active_usage_uses_supplied_shell_without_get(self):
        rows = [
            {"provider_id": "codex", "provider": "Codex", "driver": "codex",
             "window_id": "primary", "kind": "session", "label": "Session", "used_percent": 15, "status": "fresh"},
        ]
        shell = {
            "threads": [{
                "id": "t1",
                "status": "running",
                "activeRunId": "run-1",
                "modelSelection": {"instanceId": "codex", "model": "gpt-6.2-sol"},
            }],
        }
        summary = Usage(get=None).active_usage(rows, shell=shell)
        self.assertEqual(summary["provider_id"], "codex")
        self.assertTrue(summary["working"])
        self.assertEqual(summary["session"]["used_percent"], 15)

        called = []
        summary_with_guard = Usage(get=lambda path: called.append(path)).active_usage(rows, shell=shell)
        self.assertEqual(summary_with_guard, summary)
        self.assertEqual(called, [])
        self.assertIsNone(Usage(get=None).active_usage(rows))
        self.assertIsNone(Usage(get=None).active_usage(rows, shell="invalid"))


if __name__ == "__main__":
    unittest.main()
