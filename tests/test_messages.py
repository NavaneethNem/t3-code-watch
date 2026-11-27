import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from bridge.credentials import Credentials
from bridge.messages import MAX_MESSAGE_LENGTH, MAX_MESSAGES, ThreadMessages
from bridge.server import Bridge
from bridge.t3 import T3Error
from tests.test_bridge import FakeApprovals, FakeUsage

THREAD_ID = "chat:thread-1"
PATH = "/v1/threads/messages/chat%3Athread-1"
T3_PATH = "/api/orchestration/threads/chat%3Athread-1/bounded"


def message(ident, role, text, **overrides):
    return {
        "id": ident,
        "threadId": THREAD_ID,
        "role": role,
        "createdBy": "user" if role == "user" else "agent",
        "text": text,
        "createdAt": "2026-11-27T09:00:00Z",
        **overrides,
    }


def snapshot(messages, *, has_older=False, **thread_fields):
    return {
        "projection": {
            "thread": {"id": THREAD_ID, **thread_fields},
            "messages": messages,
            "turnItems": [{"type": "reasoning", "text": "Private reasoning"}],
        },
        "hasMoreHistory": has_older,
    }


class ThreadMessagesTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.credentials = Credentials(Path(directory.name))
        self.client = Mock()
        self.messages = ThreadMessages(self.client)
        self.bridge = Bridge(self.credentials, FakeUsage(), FakeApprovals(), messages=self.messages)
        self.addCleanup(self.bridge.close)
        self.bootstrap = self.credentials.issue("Watch")
        self.token = "a" * 64
        self.assertTrue(self.credentials.pair(self.bootstrap, self.token))

    def test_chat_is_scoped_to_paired_watch_and_projects_only_conversation(self):
        self.client.get.return_value = snapshot([
            message("agent-reply", "assistant", "Running checks\nStill working.",
                    createdAt="2026-11-27T10:00:00Z", streaming=True),
            message("user-prompt", "user", "Please check the build.", attachments=[{"path": "/private"}]),
            message("foreign", "assistant", "Foreign thread", threadId="different-thread"),
            message("system", "system", "Internal event"),
            message("handoff", "user", "Injected prompt", createdBy="system"),
            message("blank", "assistant", " \n "),
        ])
        for bearer in ("", self.bootstrap, "c" * 64):
            self.assertEqual(self.bridge.handle("GET", PATH, bearer)[0], 401)
        for path in ("/v1/threads/messages/%2e%2e", PATH + "/history", PATH + "?extra=1", PATH + "%252F"):
            self.assertEqual(self.bridge.handle("GET", path, self.token)[0], 404)
        self.assertEqual(self.bridge.handle("POST", PATH, self.token)[0], 404)
        self.client.get.assert_not_called()

        status, data = self.bridge.handle("GET", PATH, self.token)
        self.assertEqual((status, data), (200, {
            "messages": [
                {"id": "user-prompt", "role": "user", "text": "Please check the build."},
                {"id": "agent-reply", "role": "assistant", "text": "Running checks\nStill working."},
            ],
            "has_older": False,
        }))
        self.client.get.assert_called_once_with(T3_PATH)
        self.client.dispatch.assert_not_called()

    def test_read_only_watch_can_read_state_without_access_to_conversations(self):
        token = "b" * 64
        self.assertTrue(self.credentials.pair(self.credentials.issue("Status watch", read_only=True), token))
        self.assertEqual(self.bridge.handle("GET", "/v1/state", token)[0], 200)
        status, data = self.bridge.handle("GET", PATH, token)
        self.assertEqual(status, 403)
        self.assertEqual(data["code"], "chat_pairing_required")
        self.client.get.assert_not_called()

    def test_chat_retains_recent_messages_and_bounds_each_body(self):
        self.client.get.return_value = snapshot([
            message(f"message-{index}", "assistant", "🧪" * (MAX_MESSAGE_LENGTH + 1))
            for index in range(MAX_MESSAGES + 1)
        ])
        data = self.messages.read(THREAD_ID)
        self.assertTrue(data["has_older"])
        self.assertEqual(len(data["messages"]), MAX_MESSAGES)
        self.assertEqual(data["messages"][0]["id"], "message-1")
        self.assertEqual(data["messages"][-1]["text"], "🧪" * (MAX_MESSAGE_LENGTH - 1) + "…")
        self.client.get.return_value = snapshot([], has_older=True)
        self.assertEqual(self.messages.read(THREAD_ID), {"messages": [], "has_older": True})

    def test_chat_reports_an_unavailable_thread_or_host(self):
        self.client.get.return_value = snapshot([], archivedAt="2026-11-26T09:00:00Z")
        self.assertEqual(self.bridge.handle("GET", PATH, self.token)[0], 404)
        self.client.get.side_effect = T3Error("Not found", status=404)
        self.assertEqual(self.bridge.handle("GET", PATH, self.token)[0], 404)
        self.client.get.side_effect = T3Error("Offline")
        with self.assertLogs("t3-watch-bridge", level="WARNING"):
            self.assertEqual(self.bridge.handle("GET", PATH, self.token)[0], 503)
