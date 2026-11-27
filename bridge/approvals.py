"""Review and decide live command approvals through T3 Code."""

import hashlib
import json
import threading
import uuid
from dataclasses import dataclass
from urllib.parse import quote

from .t3 import T3Error


class StaleApproval(RuntimeError):
    """The reviewed approval is no longer pending in that form."""


class UnsupportedDecision(ValueError):
    """The provider does not offer this decision for the request."""


@dataclass(frozen=True)
class PendingApproval:
    thread_id: str
    request_id: str
    public: dict
    accept: str | None
    decline: str | None


def _native_item_key(item):
    ref = item.get("nativeItemRef") or {}
    if not ref.get("nativeId"):
        return None
    return (
        item.get("providerThreadId"), item.get("providerTurnId"), ref.get("driver"), ref["nativeId"],
    )


def _project_approvals(projection):
    thread = projection["thread"]
    if thread.get("deletedAt") is not None:
        return

    items = projection["turnItems"]
    approval_items = {
        item["requestId"]: item for item in items if item["type"] == "approval_request"
    }
    command_items = [item for item in items if item["type"] == "command_execution"]
    commands_by_node = {
        item["nodeId"]: item["input"] for item in command_items if item.get("nodeId")
    }
    commands_by_ref = {
        key: item["input"] for item in command_items if (key := _native_item_key(item))
    }
    node_parents = {node["id"]: node.get("parentNodeId") for node in projection["nodes"]}
    workspaces = {session["id"]: session.get("cwd") for session in projection["providerSessions"]}

    for request in projection["runtimeRequests"]:
        capability = request["responseCapability"]
        if (request["kind"], request["status"], capability["type"]) != ("command", "pending", "live"):
            continue
        item = approval_items.get(request["id"])
        if item is None:
            continue

        exact = commands_by_node.get(node_parents.get(request["nodeId"]))
        if not exact:
            exact = commands_by_ref.get(_native_item_key(item))
        command = exact if exact and exact.strip() else None
        prompt = item.get("prompt")
        offered = {option["decision"] for option in item.get("options", [])}
        accept = "accept" if command and ("options" not in item or "accept" in offered) else None
        decline = "decline" if "options" not in item or "decline" in offered else None
        if decline is None and "cancel" in offered:
            decline = "cancel"

        public = {
            "thread": thread["title"],
            "command": command or "Exact command unavailable. Review on desktop to approve.",
            "requested_at": request["createdAt"],
            "can_approve": accept is not None,
            "can_deny": decline is not None,
        }
        cwd = workspaces.get(capability["providerSessionId"])
        if cwd:
            public["cwd"] = cwd
        details = [text for text in (prompt, item.get("reason")) if text and text != command]
        if details:
            public["detail"] = "\n".join(dict.fromkeys(details))

        # Bind the watch's reviewed text to the exact provider request, even if
        # T3 replaces the displayed detail between the watch opening and deciding.
        identity = json.dumps(
            [thread["id"], request["id"], accept, decline, public], sort_keys=True,
        )
        public["id"] = hashlib.sha256(identity.encode()).hexdigest()
        yield PendingApproval(thread["id"], request["id"], public, accept, decline)


class Approvals:
    def __init__(self, client):
        self._client = client
        self._decisions = threading.Lock()

    def _pending(self):
        shell = self._client.get("/api/orchestration/shell?omitIdleSubagents=1")
        threads = list(shell["threads"]) + list(shell["archivedThreads"])
        approvals = []
        visited = set()
        for thread in threads:
            thread_id = thread["id"]
            if thread_id in visited or thread["pendingRuntimeRequest"] is None:
                continue
            visited.add(thread_id)
            path = f"/api/orchestration/threads/{quote(thread_id, safe='')}/bounded"
            try:
                snapshot = self._client.get(path)
            except T3Error as error:
                if error.status == 404:
                    continue
                raise
            approvals.extend(_project_approvals(snapshot["projection"]))
        return sorted(approvals, key=lambda approval: approval.public["requested_at"])

    def list_pending(self):
        return [approval.public for approval in self._pending()]

    def decide(self, approval_id, decision):
        if decision not in ("approve", "deny"):
            raise UnsupportedDecision("Choose approve or deny.")

        with self._decisions:
            approval = self._find_pending(approval_id)
            if approval is None:
                raise StaleApproval("This approval changed or is no longer pending.")
            choice = approval.accept if decision == "approve" else approval.decline
            if choice is None:
                raise UnsupportedDecision("That decision is unavailable on the watch for this request.")
            try:
                self._client.dispatch({
                    "type": "runtime-request.respond",
                    "commandId": str(uuid.uuid4()),
                    "threadId": approval.thread_id,
                    "requestId": approval.request_id,
                    "decision": choice,
                })
            except T3Error as error:
                if error.tag == "OrchestrationV2DispatchCommandError" and self._find_pending(approval_id) is None:
                    raise StaleApproval("This approval changed or is no longer pending.") from error
                raise

    def _find_pending(self, approval_id):
        return next((item for item in self._pending() if item.public["id"] == approval_id), None)
