"""Inbox state transitions run in the caller's transaction."""
import time


def allow_publish(conn, scope, peers, task_id, followers=()):
    """The group or the adapter's allowlist may have changed during network I/O."""
    if (peers is None or scope.conversation_id in peers) and (
        scope.scope_type != "group" or conn.execute(
            "SELECT 1 FROM scopes WHERE scope_id=? AND conversation_id=? AND enabled=1",
            (scope.scope_id, scope.conversation_id),
        ).fetchone()
    ):
        return True
    now = time.time()
    conn.executemany(
        "UPDATE inbox_tasks SET status='dropped',error='group_disabled_while_queued',updated_at=? "
        "WHERE task_id=? AND scope_id=? AND status IN ('pending','claimed')",
        ((now, key, scope.scope_id) for key in (task_id, *followers)),
    )
    return False
