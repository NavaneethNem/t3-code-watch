import unittest

from bridge.approvals import Approvals, StaleApproval, UnsupportedDecision
from bridge.t3 import T3Error


class T3Fixture:
    def __init__(self):
        self.shell = {"threads": [{"id": "thread-1", "pendingRuntimeRequest": {"id": "request-1"}}],
                      "archivedThreads": []}
        native_ref = {"driver": "codex", "nativeId": "native-1"}
        self.approval_item = {"type": "approval_request", "requestId": "request-1",
                              "nativeItemRef": native_ref, "prompt": "May I check the date?"}
        self.command_item = {"type": "command_execution", "nodeId": "command-node",
                             "nativeItemRef": native_ref, "input": "date -u"}
        self.request = {
            "id": "request-1", "kind": "command", "status": "pending", "nodeId": "approval-node",
            "createdAt": "2026-11-26T18:30:00Z",
            "responseCapability": {"type": "live", "providerSessionId": "session-1"},
        }
        self.snapshot = {"projection": {
            "thread": {"id": "thread-1", "title": "A thread"},
            "nodes": [{"id": "approval-node", "parentNodeId": "command-node"}],
            "runtimeRequests": [self.request],
            "providerSessions": [{"id": "session-1", "cwd": "/home/project"}],
            "turnItems": [self.approval_item, self.command_item],
        }}
        self.dispatched = []

    def get(self, path):
        if path.startswith("/api/orchestration/shell"):
            return self.shell
        if path == "/api/orchestration/threads/thread-1/bounded":
            return self.snapshot
        raise AssertionError(path)

    def dispatch(self, command):
        self.dispatched.append(command)
        self.request["status"] = "resolved"


class ApprovalsTest(unittest.TestCase):
    def setUp(self):
        self.t3 = T3Fixture()
        self.approvals = Approvals(self.t3)

    def test_uses_native_command_and_records_one_time_decision(self):
        approval, = self.approvals.list_pending()
        self.assertEqual(approval["command"], "date -u")
        self.assertEqual(approval["detail"], "May I check the date?")
        self.assertEqual(approval["cwd"], "/home/project")
        self.assertEqual(approval["id"], self.approvals.list_pending()[0]["id"])
        self.approvals.decide(approval["id"], "approve")
        command, = self.t3.dispatched
        self.assertEqual(command["type"], "runtime-request.respond")
        self.assertEqual(command["threadId"], "thread-1")
        self.assertEqual(command["requestId"], "request-1")
        self.assertEqual(command["decision"], "accept")
        with self.assertRaises(StaleApproval):
            self.approvals.decide(approval["id"], "approve")
        self.assertEqual(len(self.t3.dispatched), 1)

    def test_revalidates_reviewed_detail_before_dispatch(self):
        approval, = self.approvals.list_pending()
        self.t3.command_item["input"] = "printf 'another command'"
        with self.assertRaises(StaleApproval):
            self.approvals.decide(approval["id"], "approve")
        self.assertEqual(self.t3.dispatched, [])

    def test_honors_provider_decision_options(self):
        self.t3.approval_item["options"] = [{"decision": "acceptForSession"}, {"decision": "cancel"}]
        approval, = self.approvals.list_pending()
        self.assertFalse(approval["can_approve"])
        self.assertTrue(approval["can_deny"])
        with self.assertRaises(UnsupportedDecision):
            self.approvals.decide(approval["id"], "approve")
        self.approvals.decide(approval["id"], "deny")
        self.assertEqual([command["decision"] for command in self.t3.dispatched], ["cancel"])

    def test_a_generic_provider_prompt_cannot_be_approved(self):
        self.t3.snapshot["projection"]["turnItems"].remove(self.t3.command_item)
        approval, = self.approvals.list_pending()
        self.assertIn("Exact command unavailable", approval["command"])
        self.assertEqual(approval["detail"], "May I check the date?")
        self.assertFalse(approval["can_approve"])
        with self.assertRaises(UnsupportedDecision):
            self.approvals.decide(approval["id"], "approve")
        self.approvals.decide(approval["id"], "deny")
        self.assertEqual([command["decision"] for command in self.t3.dispatched], ["decline"])

    def test_only_live_pending_commands_are_eligible(self):
        self.t3.request["kind"] = "permission"
        self.assertEqual(self.approvals.list_pending(), [])
        self.t3.request["kind"] = "command"
        self.t3.request["responseCapability"] = {"type": "not_resumable"}
        self.assertEqual(self.approvals.list_pending(), [])

    def test_reconciles_resolution_from_another_client(self):
        approval, = self.approvals.list_pending()

        def already_resolved(_):
            self.t3.request["status"] = "resolved"
            raise T3Error("Already resolved", tag="OrchestrationV2DispatchCommandError")

        self.t3.dispatch = already_resolved
        with self.assertRaises(StaleApproval):
            self.approvals.decide(approval["id"], "deny")

    def test_matches_antigravity_shell_command_by_native_ref_when_parent_is_root(self):
        self.t3.snapshot["projection"]["nodes"] = [{"id": "approval-node", "parentNodeId": "root-node"}]
        self.t3.approval_item.update(
            providerThreadId="pt-1",
            providerTurnId="turn-1",
            nativeItemRef={"driver": "antigravity", "nativeId": "call_123", "strength": "weak"},
            prompt="Ran command",
            options=[{"decision": "accept", "label": "Allow once"}, {"decision": "decline", "label": "Deny"}],
        )
        self.t3.command_item.update(
            providerThreadId="pt-1",
            providerTurnId="turn-1",
            nativeItemRef={"driver": "antigravity", "nativeId": "call_123", "strength": "strong"},
            input='echo "Testing watch approval"',
        )
        approval, = self.approvals.list_pending()
        self.assertEqual(approval["command"], 'echo "Testing watch approval"')
        self.assertTrue(approval["can_approve"])
        self.approvals.decide(approval["id"], "approve")
        self.assertEqual(self.t3.dispatched[-1]["decision"], "accept")

    def test_list_pending_uses_supplied_shell_without_refetching_shell(self):
        def get_without_shell(path):
            if path.startswith("/api/orchestration/shell"):
                raise AssertionError("shell should not be re-fetched")
            return self.t3.snapshot

        self.t3.get = get_without_shell
        approval, = self.approvals.list_pending(shell=self.t3.shell)
        self.assertEqual(approval["command"], "date -u")


if __name__ == "__main__":
    unittest.main()
