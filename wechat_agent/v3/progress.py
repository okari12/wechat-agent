"""Private task status snapshots. Only the delivery worker talks to the device."""
from __future__ import annotations

from .activity.lookup import visible
from .contracts import identity
from .storage import trace

AFTER_MS = 11_000
NOTICE_TTL = 15_000
STAGES = {
    "material": "查到一部分资料了，还在整理。",
    "computed": "算出一部分结果了。",
    "prepared": "部分附件准备好了。",
    "previewed": "已读取部分内容，还在整理。",
}


def eligible(db, s, now, notice=None):
    """The held slot is unique. Use the same gate at timer, claim and device begin."""
    row = db.execute(
        "SELECT r.*,w.stage FROM task_work w JOIN runs r ON r.s=w.s AND r.id=w.run "
        "JOIN scopes g ON g.s=w.s WHERE w.s=? AND w.phase='held' AND w.notice IS ? AND NOT w.quiet "
        "AND g.kind='group' AND r.job IS NULL AND (r.request_key LIKE 'event:%' OR r.request_key LIKE 'voice:%') "
        "AND (w.notice IS NULL OR r.revision=(SELECT revision FROM runs WHERE s=w.s AND id=w.notice)) "
        "AND r.anchor<=? AND r.deadline>? AND (r.state='queued' OR (r.state='running' AND r.until_ms>?)) "
        "AND NOT EXISTS(SELECT 1 FROM clarification_holds WHERE s=w.s AND parent=w.run) "
        "AND NOT EXISTS(SELECT 1 FROM run_links WHERE s=w.s AND parent=w.run AND kind='candidate')",
        (s, notice, now - AFTER_MS, now, now),
    ).fetchone()
    if row and row["stage"] in STAGES and visible(db, row, now):
        return row
    return None


def snapshot(db, s, child, parent, kind, now):
    # Status messages are views, never new conversation turns or evidence.
    if parent:
        db.execute("INSERT INTO run_links(s,child,parent,kind) VALUES(?,?,?,?)", (s, child, parent, kind))
    db.execute("INSERT INTO derived_outputs VALUES(?,?,'task_status')", (s, child))
    trace(db, s, child, "view", "activity", now)


def tick(db, s, now, enqueue):
    """Called in the timer's existing write transaction, without model or device I/O."""
    if not (row := eligible(db, s, now)):
        return
    parent, child = row["id"], identity()
    end = min(row["deadline"], now + NOTICE_TTL)
    db.execute(
        "INSERT INTO runs(s,id,request_key,actor,event,anchor,through_seq,policy,memory,access,state,reason,ready,deadline,revision) "
        "SELECT s,?,?,actor,event,?,through_seq,policy,memory,access,'committed','progress',?,?,revision "
        "FROM runs WHERE s=? AND id=?",
        (child, "progress:" + parent, now, now, end, s, parent),
    )
    db.execute("UPDATE task_work SET notice=? WHERE s=? AND run=?", (child, s, parent))
    snapshot(db, s, child, parent, "progress", now)
    enqueue(db, s, child, now, STAGES[row["stage"]].removesuffix("。") + "，完成后回复。", deadline=end)


def silence(db, row):
    key = row["s"], row["id"]
    db.execute("UPDATE task_work SET quiet=1 WHERE s=? AND run=?", key)
    db.execute(
        "UPDATE outbox SET state='cancelled' WHERE s=? AND run=? AND state IN ('pending','leased')",
        (row["s"], row["notice"]),
    )
