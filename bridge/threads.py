"""Shared T3 thread-projection helpers."""

from datetime import datetime, timezone

ACTIVE_STATUSES = frozenset(("running", "starting", "preparing", "queued", "waiting"))


def parse_utc(value):
    """Parse an ISO-8601 timestamp with an explicit offset into UTC."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(timezone.utc) if parsed.tzinfo is not None else None


def parse_timestamp(value):
    """Convert an ISO-8601 timestamp to Unix seconds, or -1.0 when missing/invalid."""
    parsed = parse_utc(value)
    return parsed.timestamp() if parsed is not None else -1.0


def is_subagent(thread):
    """Return whether a T3 thread record represents a spawned subagent."""
    lineage = thread.get("lineage")
    return isinstance(lineage, dict) and bool(
        lineage.get("parentThreadId") or lineage.get("kind") == "subagent"
    )


def thread_working(thread):
    """Return whether a T3 thread currently has active or queued work."""
    return bool(
        thread.get("activeRunId") is not None
        or thread.get("pendingRuntimeRequest") is not None
        or thread.get("pendingBackgroundTasks")
        or thread.get("activityRunStatus") is not None
        or thread.get("status") in ACTIVE_STATUSES
    )
