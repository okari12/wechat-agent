"""Versioned member preferences and shared group notes with revocable source evidence."""
from __future__ import annotations

from ..contracts import Rejected, identifier, identity
from ..intake.burst import evidence
from ..persistence.runtime import inputs
from ..persistence.storage import capabilities, invalidate, policy
from ..policy import features, quota
from ..recollection.archive import latest_member
from ..reporting.reports import clean
from . import ledger, sharing

SHARED_ACTIONS = ("pin", "unpin")


def visible(db, s, actor, *, shared=False, now=None):
    identifier(actor)
    scope = policy(db, s)
    if not shared and "memory.personal" not in capabilities(db, s, actor):
        return []
    if shared and scope["kind"] != "group":
        return []
    if features.allowed(db, s, "grounded_memory"):
        if now is None or not features.allowed(db, s, "memory"):
            return []
        if shared and (not features.allowed(db, s, "group_notes") or
                       "history.read" not in capabilities(db, s, actor)):
            return []
        return [{"ref": r["ref"], "revision": r["revision"], "text": r["value"],
                 "created": r["created_at"], "drawer": r["drawer"], "expires_at": r["expires_at"]}
                for r in ledger.records(db, s, actor, now, shared=shared)]
    rows = db.execute(
        "SELECT f.ref,f.revision,f.member,f.text,f.created,"
        "(SELECT e.key FROM fact_evidence v JOIN events e ON e.s=v.s AND e.key=v.source "
        " WHERE v.s=f.s AND v.fact=f.id AND v.revision=f.revision AND NOT e.excluded "
        " ORDER BY e.seq DESC LIMIT 1) AS source "
        "FROM facts f WHERE s=? AND active AND NOT forgotten AND shared=? AND (shared OR subject=?) "
        "ORDER BY created DESC,rowid DESC", (s, int(shared), actor),
    )
    return [dict(r) for r in rows if r["source"]]


def candidates(db, run, *, shared):
    return [{k: f[k] for k in ("ref", "text", "member")} for f in
            visible(db, run["s"], run["actor"], shared=shared)]


def _retire(db, s, fact, *, forget):
    # All independent attestations for this fact leave retrieval together.
    db.execute("UPDATE events SET excluded=1 WHERE s=? AND key IN "
               "(SELECT source FROM fact_evidence WHERE s=? AND fact=?)", (s, s, fact))
    db.execute("UPDATE facts SET active=0 WHERE s=? AND id=?", (s, fact))
    sharing.revoke_fact(db, s, fact)
    if forget:
        db.execute("UPDATE facts SET text='',member='',forgotten=1 WHERE s=? AND id=?", (s, fact))
    invalidate(db, s)


def _select(db, s, actor, shared, ref):
    if not isinstance(ref, str):
        raise Rejected("stale_fact")
    row = db.execute(
        "SELECT * FROM facts WHERE s=? AND shared=? AND (shared OR subject=?) AND active AND ref=?",
        (s, int(shared), actor, ref),
    ).fetchone()
    if row is None:
        raise Rejected("stale_fact")
    return row


def labels(rows):
    return "\n".join(f"{r['ref']}  " + (f"{r['member']} · " if r["member"] else "") + r["text"] for r in rows)


def change(db, run, args, now):
    """Run inside the same transaction as the response and run completion."""
    action, actor, s = args["action"], run["actor"], run["s"]
    if features.allowed(db, s, "grounded_memory"):
        raise Rejected("feature_disabled")
    shared = action in SHARED_ACTIONS
    scope = policy(db, s)
    if shared and (scope["kind"] != "group" or "memory.manage" not in capabilities(db, s, actor)):
        raise Rejected("memory_forbidden")
    if action == "memories":
        if set(args) - {"action", "shared"} or type(args.get("shared", False)) is not bool:
            raise Rejected("invalid_arguments")
        public = args.get("shared", False)
        features.require(db, s, "group_notes" if public else "memory")
        facts = visible(db, s, actor, shared=public)
        return (("本群的共同记录" if public else "我在这里记下的偏好") + "\n" + labels(facts)
                if facts else "这里还没有相应的记录。")

    if action in ("forget", "unpin"):
        if set(args) != {"action", "ref"}:
            raise Rejected("stale_fact")
        fact = _select(db, s, actor, shared, args["ref"])
        _retire(db, s, fact["id"], forget=True)
        return "已忘掉这条记录和它的旧版本。"

    allowed = {"action", "text", "ref"} | ({"member"} if shared else set())
    if action not in ("remember", "pin") or set(args) - allowed:
        raise Rejected("invalid_arguments")
    event = inputs(db, run)[-1]
    value = args.get("text")
    if (not isinstance(value, str) or not value or clean(value, 120) != value
            or value not in event["body"] or "[已隐藏]" in value):
        raise Rejected("invalid_fact")
    member = args.get("member", "")
    subject = "" if shared else actor
    if "member" in args:
        if "history.read" not in capabilities(db, s, actor):
            raise Rejected("unknown_member")
        subject = latest_member(db, run, member)
        if member not in event["body"]:
            raise Rejected("unknown_member")
    previous = _select(db, s, actor, shared, args["ref"]) if "ref" in args else None
    if previous and previous["subject"] != subject:
        raise Rejected("stale_fact")
    exact = db.execute(
        "SELECT id,revision FROM facts WHERE s=? AND shared=? AND subject=? AND text=? AND active",
        (s, int(shared), subject, value),
    ).fetchone()
    if exact:
        if previous and exact["id"] != previous["id"]:
            raise Rejected("stale_fact")
        fact, revision = exact
    else:
        if previous:
            fact, revision = previous["id"], previous["revision"] + 1
            _retire(db, s, fact, forget=False)
        else:
            if len(visible(db, s, actor, shared=shared)) >= quota.facts(db, s, shared):
                raise Rejected("memory_full")
            fact, revision = identity(), 1
        db.execute("INSERT INTO facts(s,id,revision,ref,shared,subject,member,text,created,active) "
                   "VALUES(?,?,?,?,?,?,?,?,?,1)",
                   (s, fact, revision, identity()[:10], int(shared), subject, member, value, now))
    db.execute("INSERT INTO fact_evidence VALUES(?,?,?,?)", (s, fact, revision, evidence(event, value)))
    where = "本群" + (f"中{member}的" if member else "的") if shared else "你在这里的"
    return ("已更新" if previous else "已记住") + where + ("记录。" if shared else "偏好。")


def exclude(db, s, source):
    """Removing a single source may leave independent attestations of the same version."""
    if not db.execute("UPDATE events SET excluded=1 WHERE s=? AND key=? AND NOT excluded", (s, source)).rowcount:
        return
    ledger.exclude(db, s, source)
    db.execute(
        "UPDATE facts SET active=0,text='',forgotten=1 WHERE s=? AND active AND id IN "
        "(SELECT fact FROM fact_evidence WHERE s=? AND source=?) AND NOT EXISTS "
        "(SELECT 1 FROM fact_evidence v JOIN events e ON e.s=v.s AND e.key=v.source "
        "WHERE v.s=facts.s AND v.fact=facts.id AND v.revision=facts.revision AND NOT e.excluded)",
        (s, s, source),
    )
    for r in db.execute("SELECT fact FROM fact_evidence WHERE s=? AND source=?", (s, source)):
        sharing.revoke_fact(db, s, r[0])
    invalidate(db, s)


def reply(db, run, args, now):
    from ..execution.submission import Reply
    return Reply(change(db, run, args, now), derived=args["action"] == "memories")
