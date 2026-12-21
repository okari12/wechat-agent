"""Scope-local consent ledger. No model controls subject, validity, record identity or drawer."""

from __future__ import annotations

from dataclasses import dataclass

from ..contracts import Rejected, digest, identity
from ..persistence.storage import capabilities, invalidate, policy
from ..policy import features, quota
from ..scheduling.calendar import DAY
from . import aliases, evidence
from .evidence import records

PLAN_TTL = 3 * DAY
PREFERENCES = {
    "length": ("简短", "详细"),
    "order": ("结论在前", "自然顺序"),
    "video_delivery": ("body", "link", "ask"),
}
UNIQUE = {*PREFERENCES, "address"}


@dataclass(frozen=True)
class Fact:
    slot: str
    value: str
    start: int
    stop: int

    @property
    def drawer(self):
        return {"joke": "meme", "plan": "tentative"}.get(self.slot, "fact")


def handle(run, record):
    return ("g-" if record["slot"] == "decision" else "") + digest(
        run["s"], run["actor"], run["id"], run["revision"], record["ref"], record["revision"]
    )[:20]


def recent(db, run, rows, now):
    # Limit deictic deletion to the immediately preceding successful, confirmed note.
    r = db.execute(
        "SELECT r.event,r.reason,EXISTS(SELECT 1 FROM outbox o WHERE o.s=r.s AND o.run=r.id "
        "AND o.state='confirmed') AS seen FROM runs r JOIN events prev ON prev.s=r.s AND prev.key=r.event "
        "WHERE r.s=? AND r.actor=? AND prev.seq<=? "
        "AND r.state='committed' AND r.anchor>=? AND r.policy=? AND r.access=? "
        "AND NOT EXISTS (SELECT 1 FROM events e WHERE e.s=r.s AND e.actor=r.actor AND e.seq>prev.seq "
        "AND e.seq<=? AND e.origin='live') "
        "ORDER BY r.through_seq DESC LIMIT 1",
        (
            run["s"],
            run["actor"],
            run["through_seq"],
            now - 15 * 60_000,
            run["policy"],
            run["access"],
            run["through_seq"],
        ),
    ).fetchone()
    if not r or r["reason"] != "record_memory" or not r["seen"]:
        return []
    return [v for v in rows if v["source_event_id"] == r["event"]]


def quoted(db, run, rows, ref):
    """A quote can identify an owned note, never authorize a new or different one."""
    keys = {r["source_event_id"] for r in rows if r["source_event_id"] == ref}
    keys.update(
        r[0]
        for r in db.execute(
            "SELECT r.event FROM runs r JOIN outbox o ON o.s=r.s AND o.run=r.id WHERE r.s=? AND r.actor=? "
            "AND o.id=? AND o.state='confirmed' AND r.reason='record_memory' AND r.state='committed' "
            "AND r.through_seq<?",
            (run["s"], run["actor"], ref, run["through_seq"]),
        )
    )
    return [r for r in rows if r["source_event_id"] in keys] if len(keys) == 1 else []


def only(rows):
    if len(rows) != 1:
        raise Rejected("memory_ambiguous" if rows else "stale_fact")
    return rows[0]


def reference(row):
    return {"ref": row["ref"], "version": row["revision"]} if row else None


def authorize_shared(db, s, actor):
    if policy(db, s)["kind"] != "group" or "memory.manage" not in capabilities(db, s, actor):
        raise Rejected("memory_forbidden")
    if not features.allowed(db, s, "group_notes"):
        raise Rejected("feature_disabled")


def _retire(db, s, entry, state):
    # Leave archive messages intact. Erase stored derivatives, never an unrelated span in that message.
    db.execute(
        "UPDATE memory_entries SET state=?,value='' WHERE s=? AND id=? AND state='active'", (state, s, entry)
    )
    db.execute("UPDATE memory_entries SET value='' WHERE s=? AND id=?", (s, entry))
    db.execute(
        "DELETE FROM memory_aliases WHERE s=? AND kind='confirmed' AND source_event_id IN "
        "(SELECT m.source_event_id FROM memory_entries m JOIN verified_notes v ON v.s=m.s AND "
        "v.entry=m.id AND v.revision=m.revision WHERE m.s=? AND m.id=? AND v.slot='address')",
        (s, s, entry),
    )
    db.execute("UPDATE memory_episodes SET summary='' WHERE s=? AND id=?", (s, entry))
    if state in ("forgotten", "retracted"):
        # Direct requests never entered the archive. Suppress any *linked* ordinary testimony
        # across revisions as well, without matching names/keywords or editing chat history.
        removed = db.execute(
            "INSERT OR IGNORE INTO topic_omissions SELECT e.s,e.seq FROM events e "
            "JOIN memory_entry_sources a ON a.s=e.s AND a.source_event_id=e.key "
            "WHERE a.s=? AND a.entry=? AND a.role!='context' AND NOT e.request", (s, entry)
        ).rowcount
        if removed:
            invalidate(db, s)


def _append(db, s, actor, source, previous, claim, now):
    c = Fact(**claim)
    entry = previous["id"] if previous else identity()
    version = previous["revision"] + 1 if previous else 1
    key = source["key"]
    shared = c.slot == "decision"
    if shared:
        db.execute(
            "INSERT INTO memory_episodes VALUES(?,?,?,?,?,?,?)",
            (s, entry, version, source["at"], source["at"], source["seq"], c.value),
        )
    else:
        aliases.anchor(db, s, actor)
    if c.slot == "address":
        aliases.assign(db, s, actor, "confirmed", c.value, key, source["seq"])
    db.execute(
        "INSERT INTO memory_entries(s,id,revision,replaces_revision,subject_wxid,episode,episode_revision,"
        "drawer,value,source_event_id,created_at,expires_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            s,
            entry,
            version,
            version - 1 or None,
            None if shared else actor,
            entry if shared else None,
            version if shared else None,
            c.drawer,
            c.value,
            key,
            now,
            now + PLAN_TTL if c.drawer == "tentative" else None,
        ),
    )
    db.execute("INSERT INTO verified_notes VALUES(?,?,?,?,?)", (s, entry, version, identity()[:16], c.slot))
    evidence.attest(db, s, entry, version, source, c, "correction" if previous else "confirmation")


def commit(db, run, change, now):
    s, actor = run["s"], run["actor"]
    source = db.execute("SELECT * FROM events WHERE s=? AND key=?", (s, run["event"])).fetchone()
    prior = records(db, s, actor, now, shared=change["shared"])

    def selected(ref):
        row = only([r for r in prior if reference(r) == ref])
        # The command receipt carries no prior value. Invalidate all other readers of this version.
        db.execute(
            "DELETE FROM memory_uses WHERE s=? AND run=? AND entry=? AND version=?",
            (s, run["id"], row["id"], row["revision"]),
        )
        return row

    if change["action"] in ("retract", "forget"):
        previous = selected(change["target"])
        forget = change["action"] == "forget"
        _retire(db, s, previous["id"], "forgotten" if forget else "retracted")
        if previous["slot"] in {"address", "decision"}:
            invalidate(db, s)
        return "已忘掉这条记录和它的旧版本。" if forget else "这条记录已撤销，之后不再引用。"
    claim = change["claim"]
    previous = selected(change["target"]) if change["target"] else None
    if previous:
        if change["shared"] and change["action"] == "save" and previous["value"] == claim["value"]:
            evidence.attest(db, s, previous["id"], previous["revision"], source, Fact(**claim), "support")
            return "已补充这项共同决定的确认记录。"
        _retire(db, s, previous["id"], "superseded")
        if previous["slot"] in {"address", "decision"}:
            invalidate(db, s)
    elif len(prior) >= quota.facts(db, s, change["shared"]):
        raise Rejected("memory_full")
    _append(db, s, actor, source, previous, claim, now)
    labels = {
        "fact": "个人记录",
        "video_delivery": "视频交付偏好",
        "length": "回复长短",
        "order": "回答顺序",
        "address": "称呼",
        "likes": "个人喜好",
        "avoids": "个人偏好",
        "plan": "暂定计划（3 天后失效）",
        "joke": "玩笑（只用来接梗）",
        "decision": "本群的决定",
    }
    return ("已更新" if previous else "已记住") + labels[claim["slot"]] + "。"


def exclude(db, s, source):
    for entry in evidence.withdraw(db, s, source):
        _retire(db, s, entry, "retracted")
    db.execute("DELETE FROM memory_aliases WHERE s=? AND source_event_id=?", (s, source))
