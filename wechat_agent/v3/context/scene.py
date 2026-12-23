"""A bounded group view. Never pass a message reference, raw account ID or private profile to a search."""

from __future__ import annotations

import re
from base64 import b32encode
from dataclasses import dataclass

from ..contracts import Rejected, digest
from ..knowledge import aliases, window
from ..persistence.runtime import inputs
from ..persistence.storage import capabilities, policy
from ..policy import features
from ..policy.egress import authored, redact
from ..recollection.scope import Timeline
from ..scheduling.calendar import display

REPLY_WINDOW = 30
RESERVED_NAMES = {"所有人", "全体成员", "all", "everyone"}
NEARBY_MS = 30 * 60_000


def _eligible(db, run):
    s = run["s"]
    return (
        policy(db, s)["kind"] == "group"
        and features.allowed(db, s, "archive")
        and "history.read" in capabilities(db, s, run["actor"])
    )


def nearby(db, run, *, target="", quote=None, addresses=None, shown=None):
    if not _eligible(db, run) or quote and quote.get("context_only"):
        return []
    return window.nearby(
        db, run, run["anchor"] - NEARBY_MS, extended=aliases.active(db, run["s"]),
        target=target, quote=quote, addresses=addresses, shown=shown,
    )


@dataclass(frozen=True)
class PersonalCount:
    """A count-only answer cannot be expanded into a text export by model arguments."""
    days: int

    def render(self, observations):
        for observation in observations:
            if observation["tool"] == "recall" and "self_count" in observation["result"]:
                return f"最近{self.days}天，你在本群有{observation['result']['self_count']}条可查的普通文字发言。"
        return "没有取得这个时段的发言记录，暂时无法核实。"


def personal_request(text):
    """Only reduce disclosure. Reading originals uses the ordinary scoped timeline."""
    body = authored(text)
    if "我" not in body or not re.search(r"发言|消息|说了|发了|说的|发的", body):
        return None
    if not re.search(r"统计|数量|总数|条数|多少|几条|几句|发言数", body):
        return None
    days = re.findall(r"(?:最近|过去|近)\s*([一二三四五六七1-7])\s*天", body)
    if len(days) == 1:
        return PersonalCount(int(days[0]) if days[0].isdecimal() else "一二三四五六七".index(days[0]) + 1)


def _personal(db, run, args):
    request = inputs(db, run)[-1]
    authority = personal_request(request["body"])
    if (not authority or request.get("binding") or request["reply_to"] or type(args.get("days")) is not int
            or args != {"source": "self", "days": authority.days}):
        raise Rejected("invalid_arguments")
    count = Timeline.bind(db, run).select(
        db, since=run["anchor"] - authority.days * 86_400_000, predicate="AND actor=?",
        params=(run["actor"],), count_only=True,
    ).fetchone()[0]
    return {"safe_code": "ok", "self_count": count}


def recall(db, run, args, sources):
    """Queries may rephrase the request. Only return visible, still attributed source passages."""
    if not _eligible(db, run):
        raise Rejected("permission_denied")
    if args.get("source") == "self":
        return _personal(db, run, args)
    if args.get("source") != "chat":
        raise Rejected("invalid_arguments")
    return sources.recall(db, args)


def candidate(run):
    return run["request_key"].startswith("join:")


def overtaken(db, run):
    return bool(
        db.execute(
            "SELECT 1 FROM events e JOIN events own ON own.s=e.s AND own.key=? "
            "WHERE e.s=? AND e.seq>own.seq AND e.origin='live' AND NOT e.excluded "
            "AND (e.request OR e.reply_to=own.key OR e.actor=own.actor OR e.category='text') LIMIT 1",
            (run["event"], run["s"]),
        ).fetchone()
    )


def _token(run, kind, value):
    return digest(run["s"], run["id"], run["revision"], run["actor"], kind, value)[:20]


def reply_targets(db, run, *, device=False):
    """Intersect the run snapshot with the current window, including after restart."""
    s, actor = run["s"], run["actor"]
    room = policy(db, s)
    if room["kind"] != "group" or not run["event"] or not run["request_key"].startswith(("event:", "voice:")):
        return []
    grants = capabilities(db, s, actor)
    history = "history.read" in grants and features.allowed(db, s, "archive")
    view = Timeline.bind(db, run)
    rows = db.execute(
        "SELECT seq,key,actor,author,at,excluded FROM events WHERE s=? AND origin='live' "
        "AND seq>? AND actor!=? ORDER BY seq DESC LIMIT ?", (s, view.reset, room["account"], REPLY_WINDOW)
    )
    result = []
    for row in rows:
        user, current = row["actor"], row["key"] == run["event"]
        if (row["excluded"] or (not current and (row["seq"] > view.through or row["at"] > view.end or not history))
                or not user or user in ("notify@all", room["peer"]) or view.only and user != actor):
            continue
        entry = {"reply_to": _token(run, "message", row["key"]), "trigger": current}
        if device:
            entry.update(source=row["key"], actor=user)
        name = aliases.clean_name(row["author"], user)
        if name and redact(name) == name and not any(c in name for c in "@＠\r\n") and name.casefold() not in RESERVED_NAMES:
            entry.update(speaker=name, at=display(row["at"]))
        if user == actor or "chat.mention" in grants:
            entry["member"] = _token(run, "member", user)
        result.append(entry)
    return result


def project_targets(rows):
    """Encode the run-bound selectors once. A collision must never redirect a reply."""
    fields = (("msg", "reply_to"), ("uid", "member"))
    code = {t: k[0] + b32encode(bytes.fromhex(t))[:7].decode().lower()
            for r in rows for k, key in fields if (t := r.get(key))}
    wire = {short: token for token, short in code.items()}
    if len(wire) != len(code):
        raise Rejected("invalid_arguments")
    return {r["source"]: {k: code[r[f]] for k, f in fields if f in r and (k == "msg" or r.get("speaker"))}
            for r in rows}, wire
