"""Local evidence binding. Neither speaker, drawer, version nor destination is model-controlled."""

from __future__ import annotations

from dataclasses import asdict

from ..context.excerpts import clean
from ..contracts import Rejected
from ..persistence.runtime import inputs
from ..policy import egress, quota
from ..web import screening as share_review
from . import aliases, ledger, signals
from .purpose import Purpose

SLOTS = sorted(ledger.UNIQUE | {"likes", "avoids", "fact", "joke", "plan", "decision"})


def spec(schema):
    string = {"type": "string", "minLength": 1, "maxLength": 160}
    fields = {"slot": {"type": "string", "enum": SLOTS, "description": "address 仅本人确认的称呼。自述 fact，玩笑 joke，未定 plan，授权群决议 decision。"},
              "value": {**string, "description": "有依据的值。length 为简短或详细，order 为结论在前或自然顺序，视频交付偏好 video_delivery 为 body（发视频本体）、link（只发链接）或 ask（先问）。"},
              "evidence": {**string, "description": "本人本次发言的原文片段。"}}
    entry = {"type": "object", "additionalProperties": False, "required": list(fields), "properties": fields}
    return schema("memory", "按本人明确授权保存、更正或遗忘记录，返回本批暂存结果。",
        {"op": {"type": "string", "enum": ["save", "correct", "forget", "retract"], "description": "保存、更正、遗忘或撤回。"},
         "entries": {"type": "array", "items": entry, "maxItems": 8, "description": "保存或更正的条目，每条一件事。"},
         "refs": {"type": "array", "items": string, "maxItems": 8, "description": "更正或遗忘时使用本轮已取得的记录 ref。"}},
        optional=("entries", "refs"))


def _claim(body, entry, actor):
    if not isinstance(entry, dict) or entry.keys() != {"slot", "value", "evidence"}:
        raise Rejected("invalid_arguments", field="entries")
    slot, value, quote = (entry[k] for k in ("slot", "value", "evidence"))
    if slot not in SLOTS or not all(isinstance(x, str) and 0 < len(x) <= 160 and clean(x, 160) == x and
                                    egress.redact(x) == x and "[已隐藏]" not in x for x in (value, quote)):
        raise Rejected("memory_evidence")
    stage = signals.stage(body)
    if quote not in body or quote not in egress.unquoted(body) or slot != "joke" and stage == "banter":
        raise Rejected("memory_evidence")
    if slot in ledger.PREFERENCES:
        if value not in ledger.PREFERENCES[slot]:
            raise Rejected("invalid_arguments", field="entries")
    elif value not in quote:
        # Keep a verifiable span instead of the model's inference. Never infer an alias.
        if slot in {"address", "decision"}:
            raise Rejected("memory_evidence")
        value = quote
    if slot == "address" and (aliases.clean_name(value, actor) != value or value in {"什么", "谁", "啥"}):
        raise Rejected("memory_evidence")
    if slot == "decision" and (stage != "statement" or "群" not in body or "我喜欢" in body):
        raise Rejected("memory_forbidden")
    if slot not in ledger.PREFERENCES and slot != "joke" and (
        any(x in body for x in ("他", "她", "别人", "我爸")) or slot != "plan" and signals.stage(quote) == "proposal"
        or slot != "decision" and "我" not in body
    ):
        raise Rejected("memory_evidence")
    start = body.index(quote)
    return asdict(ledger.Fact(slot, value, start, start + len(quote)))


def plan(db, run, args, now, pending=()):
    event = inputs(db, run)[-1]
    body = event["body"]
    if (not run.get("read") or not run["request_key"].startswith("event:") or run["revision"] != 1
            or event.get("binding") or event.get("parts") or egress.indirect_order(body)):
        raise Rejected("memory_evidence")
    if not db.execute("SELECT 1 FROM events WHERE s=? AND key=? AND actor=? AND body=? AND request "
                      "AND NOT excluded AND origin='live' AND kind='text'",
                      (run["s"], run["event"], run["actor"], body)).fetchone():
        raise Rejected("memory_evidence")
    op, entries, refs = args.get("op"), args.get("entries", []), args.get("refs", [])
    deleting = op in ("forget", "retract")
    if (args.keys() - {"op", "entries", "refs"} or op not in ("save", "correct", "forget", "retract")
            or not isinstance(entries, list) or not isinstance(refs, list) or not all(isinstance(r, str) for r in refs)
            or len(set(refs)) != len(refs) or deleting == bool(entries) or op == "save" and refs
            or op == "correct" and len(entries) != len(refs)):
        raise Rejected("invalid_arguments", field="refs" if deleting or refs or op == "correct" else "entries")
    if max(len(entries), len(refs)) > 8:
        raise Rejected("batch_limit")
    if not deleting and (event["reply_to"] or share_review.denies(body) or Purpose.of(body).assessment or
            any(x in body for x in ("别记住", "别记下", "不要记", "不许记", "他喜欢", "她喜欢", "他说", "翻译", "能力", "人品", "很笨"))):
        raise Rejected("memory_evidence")
    claims = [_claim(body, e, run["actor"]) for e in entries]
    scopes = {c["slot"] == "decision" for c in claims} | {r.startswith("g-") for r in refs}
    if len(scopes) > 1:
        raise Rejected("memory_forbidden")
    shared = True in scopes
    if shared:
        ledger.authorize_shared(db, run["s"], run["actor"])
    rows = ledger.records(db, run["s"], run["actor"], now, shared=shared)
    if event["reply_to"]:
        rows = ledger.quoted(db, run, rows, event["reply_to"])
    previous = {ledger.handle(run, r): r for r in rows if r["seq"] < event["seq"]}
    if any(r not in previous for r in refs):
        raise Rejected("stale_fact")
    selected = [previous[r] for r in refs]
    staged = [d for d in pending if d["shared"] == shared]
    targets = {d["target"]["ref"] for d in staged if d["target"]}
    if deleting:
        if not selected:
            selected = [ledger.only(rows if event["reply_to"] else ledger.recent(db, run, rows, now))]
        if any(row["ref"] in targets for row in selected):
            raise Rejected("duplicate_change")
        return [{"action": op, "shared": shared, "target": ledger.reference(row)} for row in selected]

    def key(c):
        return c["slot"], None if c["slot"] in ledger.UNIQUE else c["value"]

    used = {key(d["claim"]) for d in staged if "claim" in d}
    size = len(rows) + sum(int("claim" in d) - int(bool(d["target"])) for d in staged)
    edits = []
    for i, claim in enumerate(claims):
        slot = claim["slot"]
        matches = [r for r in rows if key(r) == key(claim)]
        row = selected[i] if selected else ledger.only(matches) if matches else None
        if key(claim) in used or row and row["ref"] in targets:
            raise Rejected("duplicate_change")
        used.add(key(claim))
        if row:
            targets.add(row["ref"])
        else:
            size += 1
            if size > quota.facts(db, run["s"], shared):
                raise Rejected("memory_full")
        if row and (
            row["seq"] >= event["seq"] or (row["slot"] != slot and {slot, row["slot"]} != {"likes", "avoids"})
        ):
            raise Rejected("stale_fact")
        edits.append({"action": op, "shared": shared, "claim": claim, "target": ledger.reference(row)})
    return edits


def commit(db, run, args, now):
    if not aliases.active(db, run["s"]) or not run.get("read"):
        raise Rejected("missing_authorization")
    return " ".join(ledger.commit(db, run, change, now) for change in args["plan"])


def reply(db, run, args, now):
    from ..execution.submission import Reply
    return Reply(commit(db, run, args, now))
