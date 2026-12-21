"""Bounded input coalescing before the first model call. Original events stay immutable."""
from __future__ import annotations

import re

from ..contracts import Rejected
from ..persistence.storage import capabilities, grant_version, trace, valid

QUIET_MS = 600
HARD_MS = 3000
ADDRESS_MS = 30_000
MAX_PARTS = 6
IMAGE_MS = 180_000


def question(text):
    marks = text.strip()
    return bool(marks) and not marks.strip("?？")


def follow_up(db,scope,msg,seq,now):
    """One same-speaker reply to the bot's last delivered question, never a standing invitation."""
    if (scope["kind"]!="group" or msg.kind!="text" or msg.addressed or directed_elsewhere(msg)
            or "://" not in msg.text or re.search(r"[@＠]",msg.text)
            or not re.match(r"^\s*(?:好[的啊]?[，, ]*)?(?:请|麻烦|那就)?(?:接着|继续|按)(?:刚才|刚刚|上轮|上次|你说的|你刚)",msg.text)):
        return False
    row=db.execute(
        "SELECT r.*,o.text AS sent FROM events e JOIN runs r ON r.s=e.s AND r.event=e.key "
        "JOIN outbox o ON o.s=r.s AND o.run=r.id AND o.part=0 "
        "WHERE e.s=? AND NOT e.excluded AND e.actor=? AND e.origin='live' AND e.request "
        "AND e.seq<? AND e.at<=? AND r.state='committed' AND r.reason='answer' AND r.request_key LIKE 'event:%' "
        "AND r.anchor>=? AND o.kind='text' AND o.state='confirmed' "
        "AND NOT EXISTS(SELECT 1 FROM events b WHERE b.s=e.s AND b.origin='live' AND b.seq>e.seq AND b.seq<? "
        "AND b.actor!=?) ORDER BY e.seq DESC LIMIT 1",
        (scope["s"],msg.actor,seq,msg.at,now-120_000,seq,scope["account"])).fetchone()
    return bool(row and row["sent"].rstrip().endswith(("?","？")) and valid(db,row))


def preceding(db, scope, msg, now):
    """Consume only an unambiguous, live, unanswered same-author event. Bytes are immaterial."""
    if (scope["kind"] != "group" or msg.kind != "text" or not msg.addressed
            or msg.reply_to or msg.text.strip()):
        return None
    s, actor = scope["s"], msg.actor
    rows = db.execute(
        "SELECT e.key,e.seq,e.kind,e.at,e.excluded,p.policy,p.memory,p.access FROM mention_candidates p "
        "JOIN events e ON e.s=p.s AND e.key=p.event WHERE p.s=? AND p.actor=? AND p.expires>=? "
        "AND e.actor=p.actor AND e.origin='live' AND e.at<=? LIMIT 2", (s, actor, now, msg.at),
    ).fetchall()
    if len(rows) != 1:
        return None
    row = rows[0]
    if (row["excluded"] or row["policy"] != scope["policy"] or row["memory"] != scope["memory"]
            or row["access"] != grant_version(db, s, actor)
            or row["kind"] == "image" and "media.read" not in capabilities(db, s, actor)):
        return None
    intervening = db.execute(
        "SELECT actor,reply_to FROM events WHERE s=? AND seq>? AND key!=? AND origin='live' LIMIT 7",
        (s, row["seq"], msg.key),
    ).fetchall()
    if len(intervening) > 6 or any(e["actor"] == actor or e["reply_to"] == row["key"] for e in intervening):
        return None
    db.execute("DELETE FROM open_mentions WHERE s=? AND actor=?", (s, actor))
    return row


def remember_candidate(db, scope, msg, now, *, handled):
    if scope["kind"] != "group":
        return
    s, actor = scope["s"], msg.actor
    db.execute("DELETE FROM mention_candidates WHERE s=? AND expires<?", (s, now))
    question = (msg.kind == "text" and short(msg) and msg.text.rstrip().endswith(("?", "？"))
                and len(msg.text.strip()) > 1 and not directed_elsewhere(msg))
    if handled or not (question or msg.kind == "image"):
        db.execute("DELETE FROM mention_candidates WHERE s=? AND actor=?", (s, actor))
        return
    if msg.kind == "image" and not db.execute(
            "SELECT 1 FROM media WHERE s=? AND event=?", (s, msg.key)).fetchone():
        db.execute("DELETE FROM mention_candidates WHERE s=? AND actor=?", (s, actor))
        return
    expires = min(msg.at, now) + (ADDRESS_MS if question else IMAGE_MS)
    db.execute("INSERT INTO mention_candidates VALUES(?,?,?,?,?,?,?)",
               (s, actor, msg.key, expires, scope["policy"], scope["memory"], grant_version(db, s, actor)))


def bound(db, run, first):
    if run["revision"] != 1:
        return first
    row = db.execute(
        "SELECT e.key,e.body,e.actor,e.excluded,b.kind FROM bound_inputs b JOIN events e "
        "ON e.s=b.s AND e.key=b.source WHERE b.s=? AND b.run=? AND e.seq<=?",
        (run["s"], run["id"], run["through_seq"]),
    ).fetchone()
    if not row:
        return first
    if row["actor"] != run["actor"] or row["excluded"]:
        raise Rejected("access_changed")
    if row["kind"] == "image":
        prompt = first["body"].strip() or "我刚才发了这张图。只简短说明看到的重点，涉及隐私先问我想了解什么。"
        return dict(first, body=prompt, reply_to=row["key"], binding="image")
    return dict(first, body=(row["body"] + "\n" + first["body"]).strip(), binding="text")


def directed_elsewhere(message):
    return not message.addressed and (bool(message.reply_to) or message.text.lstrip().startswith(("@", "＠")))


def take_address(db, scope, message, now):
    """An empty mention is scoped to its member and cannot cross a policy or grant change."""
    if scope["kind"] != "group" or message.kind not in ("text", "voice"):
        return False
    s, actor = scope["s"], message.actor
    if message.kind == "text" and message.addressed and not message.text.strip() and not message.reply_to:
        db.execute("DELETE FROM open_mentions WHERE s=? AND expires<=?", (s, now))
        db.execute("INSERT OR REPLACE INTO open_mentions VALUES(?,?,?,?,?,?,?)",
                   (s, actor, message.key, message.at, now+ADDRESS_MS, scope["policy"], grant_version(db, s, actor)))
        return False
    if message.kind == "text" and not message.text.strip():
        return False
    pending = db.execute(
        "SELECT p.* FROM open_mentions p JOIN events e ON p.s=e.s AND p.event=e.key "
        "WHERE p.s=? AND p.actor=? AND NOT e.excluded", (s, actor),
    ).fetchone()
    if pending:
        db.execute("DELETE FROM open_mentions WHERE s=? AND actor=?", (s, actor))
        return (not directed_elsewhere(message) and pending["at"] <= message.at < pending["at"]+ADDRESS_MS
                and now < pending["expires"] and pending["policy"] == scope["policy"]
                and pending["access"] == grant_version(db, s, actor))
    return False


def short(message):
    value = message.text.strip()
    return (message.kind == "text" and 0 < len(value) <= 256 and "://" not in value
            and not value.startswith(("/", "@", "＠")))


def merge(db, scope, message, seq, now, quiet):
    if (not quiet or not short(message) or directed_elsewhere(message)
            or (scope["kind"] == "group" and message.addressed)):
        return None
    s, actor = scope["s"], message.actor
    prev = db.execute("SELECT key,actor,at,reply_to FROM events WHERE s=? AND seq<? AND origin='live' "
                      "ORDER BY seq DESC LIMIT 1", (s, seq)).fetchone()
    if not prev or prev["actor"] != actor or (message.reply_to and message.reply_to != prev["reply_to"]):
        return None
    row = db.execute(
        "SELECT r.* FROM runs r WHERE r.s=? AND r.actor=? AND r.reason='collecting' "
        "AND r.state='queued' AND r.attempts=0 AND r.ready>? AND r.revision=1 "
        "AND NOT EXISTS (SELECT 1 FROM run_links l WHERE l.s=r.s AND l.child=r.id AND l.kind='candidate') "
        "AND (r.event=? OR r.id IN (SELECT run FROM fragments WHERE s=? AND event=?))",
        (s, actor, now, prev["key"], s, prev["key"]),
    ).fetchone()
    if not row or not valid(db, row):
        return None
    first = db.execute("SELECT at FROM events WHERE s=? AND key=?", (s, row["event"])).fetchone()
    if not prev["at"] <= message.at <= first["at"]+HARD_MS:
        return None
    count = db.execute("SELECT count(*) FROM fragments WHERE s=? AND run=?", (s, row["id"])).fetchone()[0]
    if count >= MAX_PARTS-1:
        return None
    db.execute("INSERT INTO fragments VALUES(?,?,?,?)", (s, row["id"], message.key, count+1))
    db.execute("UPDATE events SET request=1 WHERE s=? AND key=?", (s, message.key))
    until = min(row["anchor"] + HARD_MS, now + quiet)
    db.execute("UPDATE runs SET ready=? WHERE s=? AND id=?", (until, s, row["id"]))
    trace(db, s, row["id"], "input", "joined", now)
    return row["id"]


def attach(db, s, rid, first):
    extra = db.execute(
        "SELECT e.key,e.body,e.excluded,e.seq FROM fragments f JOIN events e ON e.s=f.s AND e.key=f.event "
        "WHERE f.s=? AND f.run=? ORDER BY f.position", (s, rid),
    ).fetchall()
    if not extra:
        return dict(first)
    if any(e["excluded"] for e in extra):
        raise Rejected("access_changed")
    parts = [(e["key"], e["body"]) for e in (first, *extra)]
    return dict(first, body="\n".join(body for _, body in parts), seq=extra[-1]["seq"], parts=parts)


def evidence(event, value):
    for key, raw in event.get("parts", [(event["key"], event["body"])]):
        if value in raw:
            return key
    raise Rejected("invalid_arguments")
