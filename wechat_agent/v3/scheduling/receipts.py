"""Resolve receipt-scoped follow-ups and retire unsubmitted confirmations of superseded plans."""

from __future__ import annotations

import re

from ..activity import lookup
from ..contracts import Rejected, Withdrawal, digest
from ..delivery.outbox import MAX_ATTEMPTS
from ..persistence.storage import trace, valid

TTL_MS = 300_000


def remember(db, s, rid, job, receipt):
    if not (job.text or job.period and not job.focus) or job.state == "cancelled":
        return
    db.execute(
        "INSERT INTO schedule_receipts(s,run,job,ref,suffix) VALUES(?,?,?,?,?)",
        (s, rid, job.id, job.ref, len(receipt)),
    )


def retire(db, s, job_id, now, *, replaced=False):
    """Never submit an obsolete confirmation. Keep independent text and any attachments."""
    rows = db.execute(
        "SELECT o.run,o.id,o.text,o.attempts,r.suffix,j.format FROM schedule_receipts r "
        "JOIN jobs j ON j.s=r.s AND j.id=r.job "
        "JOIN outbox o ON o.s=r.s AND o.run=r.run AND o.part=0 "
        "WHERE r.s=? AND r.job=? AND r.live AND o.kind='text' AND o.state IN ('pending','leased')",
        (s, job_id),
    ).fetchall()
    db.execute(
        "UPDATE schedule_receipts SET live=0 WHERE s=? AND job=? AND live", (s, job_id)
    )
    for row in rows:
        # A single Outbox suffix certifies the whole batch. Retire it exactly once.
        db.execute("UPDATE schedule_receipts SET live=0 WHERE s=? AND run=?", (s, row["run"]))
        remaining = row["text"][: -row["suffix"]].rstrip()
        discard = not remaining and replaced
        if row["attempts"] >= MAX_ATTEMPTS:
            discard = True
        if discard:
            db.execute(
                "UPDATE outbox SET state='cancelled' WHERE s=? AND run=? AND state IN ('pending','leased')",
                (s, row["run"]),
            )
        else:
            # Invalidate any old lease before returning the revised message to the sender.
            label = "定时委托" if row["format"] == "agent" else "提醒"
            body = (
                remaining + "\n\n" if remaining else ""
            ) + f"此前这条{label}的状态后来已变更，请以最新日程为准。"
            db.execute(
                "UPDATE outbox SET text=?,state='pending',current=NULL,until_ms=NULL,ready=? WHERE s=? AND id=?",
                (body, now, s, row["id"]),
            )
        trace(db, s, row["run"], "schedule", "superseded", now)


def interrupted(db, run, source_seq):
    """An unrelated message can give deictic language a different referent."""
    return (
        db.execute(
            "SELECT 1 FROM events e JOIN scopes c ON c.s=e.s WHERE e.s=? AND e.seq>? AND e.seq<=? "
            "AND e.origin='live' AND e.actor!=c.account LIMIT 1",
            (run["s"], source_seq, run["through_seq"]),
        ).fetchone()
        is not None
    )


def previous(db, run, quoted, now, *, named=False):
    """Use a confirmed list, choice or change, never the current ordering of open jobs."""
    row = db.execute(
        "SELECT r.*,o.state AS receipt,e.seq AS source_seq,e.excluded AS removed "
        "FROM runs r JOIN events e ON e.s=r.s AND e.key=r.event "
        "JOIN outbox o ON o.s=r.s AND o.run=r.id AND o.part=0 "
        "WHERE r.s=? AND r.actor=? AND r.anchor>? AND e.seq<=? AND (?='' OR o.id=?) "
        "AND (EXISTS (SELECT 1 FROM schedule_views v WHERE v.s=r.s AND v.run=r.id) "
        "OR EXISTS (SELECT 1 FROM schedule_receipts v WHERE v.s=r.s AND v.run=r.id)) "
        "ORDER BY e.seq DESC LIMIT 1",
        (run["s"], run["actor"], now - TTL_MS, run["through_seq"], quoted, quoted),
    ).fetchone()
    if (not row or row["removed"] or row["receipt"] != "confirmed" or row["state"] != "committed"
            or not valid(db, row, now=now) or not confirmed_before(db, run, row, now, latest=not quoted)
            or not (quoted or named) and interrupted(db, run, row["source_seq"])):
        return []
    key = row["s"], row["id"]
    if db.execute("SELECT 1 FROM schedule_receipts WHERE s=? AND run=? AND NOT live", key).fetchone():
        return []
    return [r[0] for r in db.execute("SELECT ref FROM schedule_views WHERE s=? AND run=? ORDER BY position", key)] or [
        r[0] for r in db.execute("SELECT ref FROM schedule_receipts WHERE s=? AND run=? ORDER BY rowid", key)]


def show(db, run, refs):
    db.executemany("INSERT INTO schedule_views VALUES(?,?,?,?)",
                   ((run["s"], run["id"], i, ref) for i, ref in enumerate(refs, 1)))


def seal(db, run, text):
    """One generation per changed object, one indivisible receipt."""
    db.execute("UPDATE schedule_receipts SET suffix=? WHERE s=? AND run=?", (len(text), run["s"], run["id"]))


def confirmed_before(db, run, row, now, *, latest=False):
    """The question or receipt must have reached this user before this response."""
    return (
        db.execute(
            "SELECT 1 FROM trace arrival JOIN trace sent ON sent.s=arrival.s "
            "JOIN events e ON e.s=arrival.s AND e.key=? AND e.actor=? "
            "WHERE arrival.s=? AND arrival.run=? AND arrival.stage='input' AND arrival.code='received' "
            "AND sent.run=? AND sent.stage='delivery' AND sent.code='confirmed' "
            "AND sent.seq<arrival.seq AND sent.at<=e.at AND sent.at<=? "
            # A timer can deliver between two inbound messages. Never bind a bare edit to
            # an older confirmation across that output. A status reply for this very run is safe.
            "AND (?=0 OR NOT EXISTS (SELECT 1 FROM trace t WHERE t.s=sent.s AND t.seq>sent.seq "
            "AND t.seq<arrival.seq AND t.stage='delivery' AND t.code='confirmed' AND t.run!=sent.run "
            "AND NOT EXISTS (SELECT 1 FROM diagnostic_refs d JOIN runs r ON r.s=d.s AND r.id=d.run "
            "WHERE d.s=t.s AND d.run=t.run AND d.source=sent.run AND r.actor=e.actor))) "
            "AND NOT EXISTS (SELECT 1 FROM conversation_resets c WHERE c.s=e.s AND c.actor=e.actor AND c.through_seq>=?)",
            (
                run["event"],
                run["actor"],
                run["s"],
                run["id"],
                row["id"],
                now,
                latest,
                row["source_seq"],
            ),
        ).fetchone()
        is not None
    )


def delivered_task(db, run, quote, now):
    """A timer has no originating chat event. Bind only a fresh, confirmed result owned by this actor."""
    row = lookup.target(
        db,
        run["s"],
        run["actor"],
        run["through_seq"],
        now,
        quote=quote,
        automatic=True,
        before=run["id"],
    )
    if not row or row["actor"] != run["actor"] or row["state"] != "committed":
        return ""
    if not row["job"]:
        # Creation/edition receipts have a stronger, separate target check.
        return ""
    if not 0 <= now - row["anchor"] < TTL_MS:
        return ""
    proof = {"id": row["id"], "source_seq": row["through_seq"]}
    if not confirmed_before(db, run, proof, now, latest=not quote):
        return ""
    if (
        not quote
        and db.execute(
            "SELECT 1 FROM events e JOIN scopes c ON c.s=e.s WHERE e.s=? AND e.seq>? AND e.seq<=? "
            "AND e.origin='live' AND e.actor!=c.account AND NOT EXISTS ("
            "SELECT 1 FROM runs r JOIN diagnostic_refs d ON d.s=r.s AND d.run=r.id "
            "WHERE r.s=e.s AND r.event=e.key AND r.actor=? AND d.source=? AND r.state='committed') LIMIT 1",
            (run["s"], row["through_seq"], run["through_seq"], run["actor"], row["id"]),
        ).fetchone()
    ):
        return ""
    return row["job"]

def generation(db, s, actor):
    # Versions only. Never copy the actor's private list into the public turn.
    return digest([tuple(x) for x in db.execute(
        "SELECT id,revision,next_at,(SELECT count(*) FROM exceptions e WHERE e.s=j.s AND e.job=j.id) "
        "FROM open_jobs j WHERE s=? AND owner=? ORDER BY id", (s, actor))])


def capture(db, s, rid, message, now):
    db.execute("INSERT INTO schedule_inputs VALUES(?,?,?,?)", (s, rid, "version", generation(db, s, message.actor)))


def check_version(db, run):
    row = db.execute("SELECT selection FROM schedule_inputs WHERE s=? AND run=? AND action='version'",
                     (run["s"], run["id"])).fetchone()
    if not row or row[0] != generation(db, run["s"], run["actor"]):
        raise Rejected("stale_job")


# Cancellation is a veto on one still-pending submission, never authority to mutate a saved job.
_VETO = re.compile(r"(?:算了吧?|(?:.*[，,])?(?:两条都|先)?(?:别|不要|不用)(?:再)?(?:改|设(?:置)?|跳过|取消|删|提醒我?|叫我?|喊我?)(.{0,64}?)了?)")


def route(db, scope, msg, now):
    if msg.kind != "text" or msg.link:
        return None
    s, actor = scope["s"], msg.actor
    text = msg.text.strip().rstrip("。！!")
    if stop := _VETO.fullmatch(text):
        live = db.execute(
            "SELECT r.*,e.body,p.answer FROM runs r JOIN events e ON r.s=e.s AND r.event=e.key "
            "LEFT JOIN schedule_prompts p ON p.s=r.s AND p.actor=r.actor AND p.answer=r.id "
            "WHERE r.s=? AND r.actor=? AND r.state IN ('queued','running') AND r.anchor<=? AND r.deadline>? "
            "AND (?='' OR r.event=?) LIMIT 2", (s, actor, msg.at, now, msg.reply_to, msg.reply_to)).fetchall()
        if len(live) == 1 and (msg.addressed or msg.reply_to or scope["kind"] == "dm" or live[0]["answer"]):
            row = live[0]
            if "叫我" in text and "叫我" not in row["body"]:
                return None
            if (not stop[1] or stop[1] in row["body"] or (prior := supplement(db, row, {}, now))
                    and stop[1] in prior["body"]) and valid(db, row, now=now):
                return Withdrawal(row["id"], "已停止刚才的操作，没有取消或更改日程。")
    prompt = db.execute(
        "SELECT r.*,p.expires,o.state AS receipt,o.id AS item FROM schedule_prompts p "
        "JOIN runs r ON r.s=p.s AND r.id=p.question AND r.actor=p.actor "
        "JOIN outbox o ON o.s=p.s AND o.run=p.question AND o.part=0 "
        "WHERE p.s=? AND p.actor=? AND p.answer IS NULL", (s, actor)).fetchone()
    if not prompt or msg.reply_to and prompt["item"] != msg.reply_to:
        return None
    # A bare follow-up must point at a row in the confirmed prompt. A reply to
    # another message cannot silently acquire this session's authorization.
    from .jobs import owned
    positions = {r[0]: r[1] for r in db.execute("SELECT ref,position FROM schedule_views WHERE s=? AND run=?",
                                              (s, prompt["id"]))}
    matches = msg.reply_to or text.endswith("那条") or any(
        word in text for job in owned(db, s, actor) if job.ref in positions for word in labels(job, positions[job.ref])
    )
    if stop or not valid(db, prompt, now=now) or not matches:
        db.execute("DELETE FROM schedule_prompts WHERE s=? AND actor=?", (s, actor))
        return None
    if prompt["receipt"] != "confirmed" or not msg.reply_to and "提醒" not in text and db.execute(
        "SELECT 1 FROM events WHERE s=? AND seq>? AND actor NOT IN (?,?) AND origin='live'",
        (s, prompt["through_seq"], actor, scope["account"])).fetchone():
        return None
    def bind(db, rid):
        db.execute("UPDATE schedule_prompts SET answer=? WHERE s=? AND actor=? AND question=? AND answer IS NULL",
                   (rid, s, actor, prompt["id"]))
    return bind


def supplement(db, run, event, now):
    """An incomplete order remains inert until the same speaker answers a confirmed question."""
    row = db.execute(
        "SELECT r.*,e.body,e.seq AS source_seq,o.id AS item FROM runs r "
        "JOIN events e ON e.s=r.s AND e.key=r.event JOIN outbox o ON o.s=r.s AND o.run=r.id AND o.part=0 "
        "WHERE r.s=? AND r.actor=? AND r.anchor>? AND r.state='committed' AND o.state='confirmed' "
        "AND r.reason IN ('reminder_missing_time','reminder_missing_text') AND NOT e.excluded "
        "AND e.seq<=? ORDER BY e.seq DESC LIMIT 1", (run["s"], run["actor"], now - TTL_MS, run["through_seq"])).fetchone()
    quote = event.get("reply_to", "")
    if (row and valid(db, row, now=now) and (quote == row["item"] if quote else not interrupted(db, run, row["source_seq"]))
            and confirmed_before(db, run, row, now, latest=not quote)):
        return dict(row, quoted=bool(quote))


def ask(db, run, refs, now):
    """Persist only references to choices that the device is about to show."""
    show(db, run, refs)
    db.execute("INSERT OR REPLACE INTO schedule_prompts VALUES(?,?,?,?,NULL,?)",
               (run["s"], run["actor"], run["id"], now + TTL_MS, generation(db, run["s"], run["actor"])))


def handle(run, ref):
    return digest(run["id"], run["revision"], run["actor"], ref)[:20]


def options(db, run, event, now, *, named=False):
    """A follow-up can see positions and times, never other titles or another actor's list."""
    refs = previous(db, run, event.get("reply_to", ""), now, named=named or "提醒" in event["body"])
    prompt = db.execute("SELECT question,expires,generation FROM schedule_prompts WHERE s=? AND actor=? AND answer=?",
                      (run["s"], run["actor"], run["id"])).fetchone()
    if prompt and (now >= prompt["expires"] or not refs
                   or prompt["generation"] != generation(db, run["s"], run["actor"])):
        raise Rejected("stale_choice")
    return refs


def labels(job, position):
    """Literal references to a confirmed numbered list and its displayed clocks."""
    values = {f"第{i}{end}" for i in (position, "一二三四五六七八九十"[position - 1] if position <= 10 else position)
            for end in ("", "个", "项", "条", "个提醒")}
    if "hour" in job.rule:
        hour = job.rule["hour"]
        values.add(f"{hour:02}:{job.rule['minute']:02}")
        periods = ("早上", "上午") if hour < 12 else ("下午",) if hour < 18 else ("晚上",)
        values.update(x + y for x in periods for y in ("", "那条"))
    return values
