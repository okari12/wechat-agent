"""One independent delivery of a scheduled failure, never a successful result."""

from ..contracts import Rejected
from ..persistence.storage import grant_version, policy, trace

# Real submission parts start at zero. UNIQUE(s,run,part) covers retries and restart.
NOTICE = -1


def authorized(db, run):
    """A generic notice needs live authority to speak, never the failed source or model."""
    from .job_tasks import require_owner

    s, actor = run["s"], run["actor"]
    job = db.execute(
        "SELECT state,revision,json_extract(rule,'$.kind') AS kind FROM jobs "
        "WHERE s=? AND id=? AND owner=? AND format='agent'", (s, run["job"], actor)
    ).fetchone()
    if not job:
        return False
    paused = job["state"] == "paused" and run["reason"] == "job_connection_changed"
    if (job["state"] != "active" and not paused) or job["revision"] != run["job_rev"] + int(paused):
        return False
    try:
        require_owner(db, s, actor, job["kind"])
        room = policy(db, s)
        return (room["policy"] == run["policy"] and room["memory"] == run["memory"]
                and grant_version(db, s, actor) == run["access"])
    except Rejected:
        return False


def notify(db, s, rid, reason, now):
    from ..delivery.outbox import enqueue

    row = db.execute("SELECT * FROM runs WHERE s=? AND id=? AND job IS NOT NULL", (s, rid)).fetchone()
    if not row or not authorized(db, row) or db.execute(
        "SELECT 1 FROM outbox WHERE s=? AND run=? AND (part=? OR state='uncertain')", (s, rid, NOTICE)
    ).fetchone():
        return
    # Each terminal occurrence records its code, even suppressed ones. Success, edit or
    # a different error opens a fresh streak. Manual retries are independent.
    previous = db.execute(
        "SELECT (SELECT code FROM trace t WHERE t.s=r.s AND t.run=r.id AND t.stage='job_failure') "
        "FROM runs r WHERE r.s=? AND r.job=? AND r.job_rev=? AND r.occurrence>=0 AND r.occurrence<? "
        "AND r.state IN ('committed','failed','expired') ORDER BY r.occurrence DESC LIMIT 1",
        (s, row["job"], row["job_rev"], row["occurrence"]),
    ).fetchone()
    trace(db, s, rid, "job_failure", reason, now)
    if previous and previous[0] == reason:
        return
    if reason in ("delivery_failed", "delivery_expired"):
        text = "这次定时任务有内容没能发出。"
    elif reason in ("missed_window", "deadline"):
        text = "这次定时任务超时了，没能完成。"
    elif reason == "job_connection_changed":
        text = "定时任务的模型连接变了，这次没能执行，请重新设置。"
    elif reason == "incomplete_material":
        text = "这次定时任务没能完成，没有拿到符合要求的材料。"
    elif reason == "permission_denied":
        text = "这次定时任务没能完成，所需功能未开启或权限不足。"
    else:
        text = "这次定时任务没能完成，没有发出结果。"
    enqueue(db, s, rid, now, text, part=NOTICE)
