"""Project the recent conversation of one T3 thread for the watch."""

from urllib.parse import quote

from .errors import UnknownThread
from .t3 import T3Error
from .threads import parse_timestamp, valid_thread_id

MAX_MESSAGES = 16
MAX_MESSAGE_LENGTH = 2400
MESSAGE_ACTORS = {"user": "user", "assistant": "agent"}


def _project_messages(projection, thread_id, has_older):
    messages = []
    for message in projection["messages"]:
        if not isinstance(message, dict) or message.get("threadId") != thread_id:
            continue
        role, ident, text = message.get("role"), message.get("id"), message.get("text")
        actor = MESSAGE_ACTORS.get(role) if isinstance(role, str) else None
        if (actor is None or message.get("createdBy") != actor
                or not isinstance(ident, str) or not ident
                or not isinstance(text, str) or not text.strip()):
            continue
        messages.append((parse_timestamp(message.get("createdAt")), {
            "id": ident,
            "role": role,
            "text": text if len(text) <= MAX_MESSAGE_LENGTH else text[:MAX_MESSAGE_LENGTH - 1] + "…",
        }))
    messages.sort(key=lambda row: row[0])
    return {
        "messages": [message for _, message in messages[-MAX_MESSAGES:]],
        "has_older": has_older or len(messages) > MAX_MESSAGES,
    }


class ThreadMessages:
    def __init__(self, client):
        self._client = client

    def read(self, thread_id):
        if not valid_thread_id(thread_id):
            raise UnknownThread("This thread is unavailable.")
        try:
            snapshot = self._client.get(f"/api/orchestration/threads/{quote(thread_id, safe='')}/bounded")
        except T3Error as exc:
            if exc.status == 404:
                raise UnknownThread("This thread is unavailable.") from exc
            raise
        projection = snapshot["projection"]
        thread = projection["thread"]
        if thread.get("id") != thread_id or thread.get("archivedAt") is not None or thread.get("deletedAt") is not None:
            raise UnknownThread("This thread is unavailable.")
        return _project_messages(projection, thread_id, snapshot.get("hasMoreHistory") is True)
