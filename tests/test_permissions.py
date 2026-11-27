import base64
import tempfile
import unittest
from pathlib import Path

from cryptography.hazmat.primitives import serialization

from bridge.credentials import Credentials
from bridge.permissions import (
    InvalidModelSelection,
    InvalidPermissionMode,
    Permissions,
    UnknownThread,
    project_catalog,
    project_threads,
)
from bridge.relay import Relay, prepare, relay_pairing_fields, relay_settings
from bridge.server import Bridge
from bridge.t3 import T3Error
from tests.test_bridge import FakeApprovals, FakeUsage
from tests.test_relay import seal_packet, unseal_reply


class PermissionsFixture:
    def __init__(self):
        self.config = {
            "providers": [
                {
                    "instanceId": "codex",
                    "displayName": "Codex",
                    "enabled": True,
                    "installed": True,
                    "status": "ready",
                    "auth": {"status": "authenticated"},
                    "models": [
                        {
                            "slug": "gpt-6.2-sol",
                            "name": "GPT-6.2-Sol",
                            "capabilities": {"optionDescriptors": [
                                {
                                    "id": "reasoningEffort",
                                    "label": "Reasoning",
                                    "type": "select",
                                    "options": [
                                        {"id": "low", "label": "Low", "isDefault": True},
                                        {"id": "ultra", "label": "Ultra"},
                                    ],
                                },
                                {
                                    "id": "serviceTier",
                                    "label": "Service Tier",
                                    "type": "select",
                                    "options": [{"id": "default", "label": "Standard", "isDefault": True}],
                                },
                            ]},
                        },
                    ],
                },
                {
                    "instanceId": "antigravity",
                    "displayName": "Antigravity",
                    "enabled": True,
                    "installed": True,
                    "status": "ready",
                    "auth": {"status": "authenticated"},
                    "models": [
                        {
                            "slug": "gemini-4-hydrogen",
                            "name": "Gemini 4 Hydrogen",
                            "capabilities": {"optionDescriptors": [
                                {
                                    "id": "thought_level",
                                    "label": "Thinking Level",
                                    "role": "reasoning",
                                    "type": "select",
                                    "options": [
                                        {"id": "high", "label": "High"},
                                        {"id": "xhigh", "label": "Extra"},
                                    ],
                                    "currentValue": "xhigh",
                                },
                            ]},
                        },
                    ],
                },
                {
                    "instanceId": "claudeAgent",
                    "displayName": "Claude",
                    "enabled": True,
                    "installed": True,
                    "status": "ready",
                    "auth": {"status": "authenticated"},
                    "models": [
                        {
                            "slug": "claude-haiku-4-5",
                            "name": "Claude Haiku 4.5",
                            "capabilities": {"optionDescriptors": [
                                {"id": "thinking", "label": "Thinking", "type": "boolean"},
                            ]},
                        },
                    ],
                },
                {
                    "instanceId": "cursor",
                    "displayName": "Cursor",
                    "enabled": False,
                    "installed": False,
                    "status": "disabled",
                    "auth": {"status": "unknown"},
                    "models": [{"slug": "default", "name": "Default"}],
                },
            ],
            "settings": {
                "projectSettingsOverrides": {
                    "restricted-project": {"providerInstances": {"claudeAgent": {"enabled": False}}},
                },
            },
        }
        self.threads = [
            {
                "id": "settled-thread",
                "title": "Old settled thread",
                "status": "completed",
                "runtimeMode": "full-access",
                "settledAt": "2026-11-26T10:00:00Z",
                "settledOverride": "settled",
                "latestRunCompletedAt": "2026-11-26T10:00:00Z",
                "modelSelection": {"instanceId": "codex", "model": "gpt-6.2-sol"},
            },
            {
                "id": "active-1",
                "title": "Primary feature",
                "projectId": "restricted-project",
                "status": "completed",
                "runtimeMode": "auto-accept-edits",
                "latestRunCompletedAt": "2026-11-26T19:00:00Z",
                "modelSelection": {
                    "instanceId": "antigravity",
                    "model": "gemini-4-hydrogen",
                    "options": [{"id": "thought_level", "value": "xhigh"}],
                },
            },
            {
                "id": "active-2",
                "title": "Background runner",
                "status": "running",
                "activeRunId": "run-live",
                "runtimeMode": "approval-required",
                "activityRunStartedAt": "2026-11-26T19:05:00Z",
                "modelSelection": {
                    "instanceId": "codex",
                    "model": "gpt-6.2-sol",
                    "options": [
                        {"id": "reasoningEffort", "value": "ultra"},
                        {"id": "serviceTier", "value": "priority"},
                    ],
                },
            },
        ]
        self.dispatched = []

    def get(self, path):
        if path.startswith("/api/orchestration/shell"):
            return {"threads": self.threads}
        raise AssertionError(path)

    def rpc(self, method, _payload):
        if method == "server.getConfig":
            return self.config
        raise AssertionError(method)

    def dispatch(self, command):
        self.dispatched.append(command)
        if command["type"] == "thread.runtime-mode.set":
            for thread in self.threads:
                if thread["id"] == command["threadId"]:
                    thread["runtimeMode"] = command["runtimeMode"]
                    return
            raise T3Error("Thread missing", tag="OrchestrationV2DispatchCommandError")
        if command["type"] == "provider.switch":
            for thread in self.threads:
                if thread["id"] == command["threadId"]:
                    thread["modelSelection"] = command["modelSelection"]
                    return
            raise T3Error("Thread missing", tag="OrchestrationV2DispatchCommandError")
        raise AssertionError(command)


class PermissionsTest(unittest.TestCase):
    def test_project_threads_orders_working_and_unsettled_threads(self):
        threads = PermissionsFixture().threads + [
            {"id": "deleted-1", "title": "Gone", "deletedAt": "2026-11-26T20:00:00Z", "runtimeMode": "full-access"},
            {"id": "archived-1", "title": "Old", "archivedAt": "2026-11-26T20:00:00Z", "runtimeMode": "full-access"},
            {"id": "../bad", "title": "Traversal", "runtimeMode": "full-access"},
        ]
        projected = project_threads(threads, PermissionsFixture().config)
        self.assertEqual([item["id"] for item in projected], ["active-2", "active-1", "settled-thread"])
        self.assertTrue(projected[0]["working"])
        self.assertEqual(projected[0]["runtime_mode"], "approval-required")
        self.assertEqual(projected[0]["model_name"], "GPT-6.2-Sol")
        self.assertEqual(projected[0]["thinking_label"], "Ultra")
        self.assertFalse(projected[1]["working"])
        self.assertEqual(projected[1]["runtime_mode"], "auto-accept-edits")
        self.assertEqual(projected[1]["disabled_providers"], ["claudeAgent"])
        self.assertNotIn("recent", projected[0])
        self.assertNotIn("recent", projected[1])
        self.assertTrue(projected[2]["recent"])

    def test_recent_threads_fill_remaining_slots_by_recency(self):
        threads = PermissionsFixture().threads + [
            {
                "id": f"recent-{index}",
                "settledAt": f"2026-11-27T00:{index:02}:00Z",
                "updatedAt": f"2026-11-27T00:{index:02}:00Z",
            }
            for index in range(12)
        ] + [
            {"id": "idle-child", "lineage": {"parentThreadId": "active-1"}},
            {"id": "working-child", "lineage": {"parentThreadId": "active-1"}, "status": "running"},
        ]
        projected = project_threads(threads)
        self.assertEqual([item["id"] for item in projected], [
            "active-2", "working-child", "active-1", *[f"recent-{i}" for i in range(11, 2, -1)],
        ])
        self.assertTrue(all(item.get("recent") is True for item in projected[3:]))

    def test_project_catalog_and_set_model_validation(self):
        t3 = PermissionsFixture()
        catalog = project_catalog(t3.config)
        self.assertEqual([p["id"] for p in catalog], ["codex", "antigravity", "claudeAgent"])
        perms = Permissions(t3, config_fn=lambda: t3.config)

        # Updating thinking level on same model preserves non-thinking options (serviceTier).
        perms.set_model("active-2", "codex", "gpt-6.2-sol", "reasoningEffort", "low")
        cmd = t3.dispatched[-1]
        self.assertEqual(cmd["type"], "provider.switch")
        self.assertEqual(cmd["modelSelection"]["options"], [
            {"id": "serviceTier", "value": "priority"},
            {"id": "reasoningEffort", "value": "low"},
        ])

        # Boolean thinking descriptor converts "true" -> True.
        perms.set_model("active-2", "claudeAgent", "claude-haiku-4-5", "thinking", "true")
        self.assertEqual(t3.dispatched[-1]["modelSelection"]["options"], [{"id": "thinking", "value": True}])

        # Project override blocks disabled provider.
        with self.assertRaises(InvalidModelSelection):
            perms.set_model("active-1", "claudeAgent", "claude-haiku-4-5", "thinking", "true")
        with self.assertRaises(InvalidModelSelection):
            perms.set_model("active-2", "codex", "gpt-6.2-sol", "reasoningEffort", "invalid")
        with self.assertRaises(InvalidModelSelection):
            perms.set_model("active-2", "cursor", "default")
        with self.assertRaises(UnknownThread):
            perms.set_model("missing-thread", "codex", "gpt-6.2-sol", "reasoningEffort", "low")

    def test_set_mode_validates_and_dispatches_runtime_mode_set(self):
        t3 = PermissionsFixture()
        perms = Permissions(t3)
        perms.set_mode("active-1", "full-access")
        command, = t3.dispatched
        self.assertEqual(command["type"], "thread.runtime-mode.set")
        self.assertEqual(command["threadId"], "active-1")
        self.assertEqual(command["runtimeMode"], "full-access")
        with self.assertRaises(InvalidPermissionMode):
            perms.set_mode("active-1", "supervised")
        with self.assertRaises(InvalidPermissionMode):
            perms.set_mode("../bad", "full-access")
        with self.assertRaises(UnknownThread):
            perms.set_mode("missing-thread", "approval-required")

    def test_relay_roundtrip_exposes_threads_and_updates_permissions(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            credentials = Credentials(directory)
            prepare(directory, directory / "bindings.json")
            settings = relay_settings(directory)
            settings["endpoint"] = "https://t3-watch-relay.example.workers.dev"
            fields = relay_pairing_fields(directory, settings)
            pub = serialization.load_der_public_key(
                base64.urlsafe_b64decode(fields["relay_key"] + "=" * (-len(fields["relay_key"]) % 4)),
            )

            t3 = PermissionsFixture()
            perms = Permissions(t3, config_fn=lambda: t3.config)
            bridge = Bridge(
                credentials,
                FakeUsage(),
                FakeApprovals(),
                permissions=perms,
            )
            try:
                relay = Relay(bridge, settings)
                bootstrap = credentials.issue("Watch")
                token = "d" * 64
                _, k1, p1 = seal_packet(pub, "/v1/pair", bootstrap, {"token": token})
                self.assertEqual(unseal_reply(k1, relay.exchange(p1))["status"], 200)

                _, k2, p2 = seal_packet(pub, "/v1/state", token)
                state = unseal_reply(k2, relay.exchange(p2))
                self.assertEqual(state["status"], 200)
                self.assertEqual([t["id"] for t in state["data"]["threads"]],
                                 ["active-2", "active-1", "settled-thread"])

                _, k3, p3 = seal_packet(
                    pub,
                    "/v1/threads/permissions",
                    token,
                    {"id": "active-2", "mode": "auto-accept-edits"},
                )
                updated = unseal_reply(k3, relay.exchange(p3))
                self.assertEqual(updated["status"], 200)
                self.assertEqual(updated["data"], {"ok": True})
                self.assertEqual(t3.threads[2]["runtimeMode"], "auto-accept-edits")

                _, k4, p4 = seal_packet(
                    pub,
                    "/v1/threads/permissions",
                    token,
                    {"id": "active-2", "mode": "bad-mode"},
                )
                bad = unseal_reply(k4, relay.exchange(p4))
                self.assertEqual(bad["status"], 400)

                _, k5, p5 = seal_packet(
                    pub,
                    "/v1/threads/permissions",
                    token,
                    {"id": "unknown-id", "mode": "approval-required"},
                )
                missing = unseal_reply(k5, relay.exchange(p5))
                self.assertEqual(missing["status"], 409)

                _, k6, p6 = seal_packet(
                    pub,
                    "/v1/threads/model",
                    token,
                    {
                        "id": "active-2",
                        "provider_id": "antigravity",
                        "model": "gemini-4-hydrogen",
                        "option_id": "thought_level",
                        "option_value": "xhigh",
                    },
                )
                switched = unseal_reply(k6, relay.exchange(p6))
                self.assertEqual(switched["status"], 200)
                self.assertEqual(switched["data"], {"ok": True})
                self.assertEqual(t3.threads[2]["modelSelection"], {
                    "instanceId": "antigravity",
                    "model": "gemini-4-hydrogen",
                    "options": [{"id": "thought_level", "value": "xhigh"}],
                })

                _, k7, p7 = seal_packet(
                    pub,
                    "/v1/threads/model",
                    token,
                    {"id": "active-2", "provider_id": "codex", "model": "nonexistent"},
                )
                self.assertEqual(unseal_reply(k7, relay.exchange(p7))["status"], 400)
            finally:
                bridge.close()


if __name__ == "__main__":
    unittest.main()
