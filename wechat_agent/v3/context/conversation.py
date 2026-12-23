"""Personal dialogue and trusted role settings. Stored facts never mutate a persona."""
from __future__ import annotations

import json
import re

from ..activity import assistant, lookup
from ..activity import view as activity
from ..contracts import Rejected, encode, identifier
from ..execution.loop import TextTurn
from ..execution.submission import Repair, Reply
from ..host.hooks import Hint
from ..intake import burst
from ..knowledge import aliases, memory, sharing, window
from ..knowledge.purpose import Purpose
from ..persistence.runtime import check_lease, inputs
from ..persistence.storage import capabilities, policy, trace
from ..policy import features
from ..reporting.reports import clean
from ..scheduling.calendar import display

MAX_CONTEXT = 10_000
TURNS = 6
DIALOGUE_MS = 30 * 60_000


def _validate_role(name, style, voice=""):
    if (len(identifier(name)) > 48 or not isinstance(style, str) or len(style) > 4096 or "\x00" in style
            or not isinstance(voice, str)):
        raise Rejected("invalid_persona")
    if voice:
        identifier(voice)


def configure(db, s, *, name, style, voice=""):
    policy(db, s)
    _validate_role(name, style, voice)
    if db.execute(
        "INSERT INTO personas VALUES(?,?,?,?) ON CONFLICT(s) DO UPDATE SET "
        "name=excluded.name,style=excluded.style,voice=excluded.voice "
        "WHERE (name,style,voice)!=(excluded.name,excluded.style,excluded.voice)", (s, name, style, voice)
    ).rowcount:
        db.execute("UPDATE scopes SET policy=policy+1 WHERE s=?", (s,))


def persona(db, s):
    policy(db, s)
    row = db.execute("SELECT name,style,voice FROM personas WHERE s=?", (s,)).fetchone()
    return dict(row) if row else {"name": "助手", "style": "简洁、自然。", "voice": ""}


def set_group_access(db, s, personas, repeat, defaults):
    from ..knowledge.ledger import PREFERENCES
    from ..scheduling import policy as schedule_policy

    if policy(db, s)["kind"] != "group":
        raise Rejected("invalid_policy")
    old = db.execute("SELECT personas,member_repeat,defaults FROM group_options WHERE s=?", (s,)).fetchone()
    roles, enabled, hints = tuple(old) if old else ("{}", 1, "{}")
    if personas is not None:
        if not isinstance(personas, dict) or len(personas) > 24:
            raise Rejected("invalid_persona")
        for name, profile in personas.items():
            if (not isinstance(profile, dict) or "style" not in profile or profile.keys() - {"style", "voice"}
                    or not isinstance(name, str) or not name.strip() or name != name.strip()):
                raise Rejected("invalid_persona")
            _validate_role(name, **profile)
        roles = encode(personas)
    if defaults is not None:
        if not isinstance(defaults, dict) or any(v not in PREFERENCES.get(k, ()) for k,v in defaults.items()):
            raise Rejected("invalid_policy")
        hints = encode(defaults)
    if repeat is not None and type(repeat) is not bool:
        raise Rejected("invalid_policy")
    values = (roles, enabled if repeat is None else int(repeat), hints)
    if old and tuple(old) == values:
        return
    db.execute("INSERT OR REPLACE INTO group_options VALUES(?,?,?,?)", (s, *values))
    db.execute("UPDATE scopes SET policy=policy+1 WHERE s=?", (s,))
    if enabled and repeat is False:
        for actor, in db.execute("SELECT DISTINCT owner FROM open_jobs WHERE s=?", (s,)).fetchall():
            schedule_policy.reconcile(db, s, actor)


def switch_role(db, run):
    if not run["request_key"].startswith("persona:") or run["revision"] != 1:
        raise Rejected("missing_authorization")
    s = run["s"]
    row = db.execute("SELECT personas FROM group_options WHERE s=?", (s,)).fetchone()
    roles = json.loads(row[0]) if row else {}
    if not roles or policy(db, s)["kind"] != "group":
        raise Rejected("feature_disabled")
    name = inputs(db, run)[0]["body"].strip()[3:].strip()
    if not name or name not in roles:
        return Reply("当前人设为" + persona(db, s)["name"] + "。可选人设有" + "、".join(roles) + "。")
    configure(db, s, name=name, style=roles[name]["style"], voice=roles[name].get("voice", ""))
    db.execute("UPDATE runs SET policy=? WHERE s=? AND id=?", (policy(db, s)["policy"], s, run["id"]))
    return Reply("本群人设已切换为" + name + "。")


def reset(db, run):
    seq = inputs(db, run)[-1]["seq"]
    db.execute("INSERT INTO conversation_resets VALUES(?,?,?) ON CONFLICT(s,actor) "
               "DO UPDATE SET through_seq=max(through_seq,excluded.through_seq)", (run["s"], run["actor"], seq))
    return "已开始新对话。这里记下的偏好和日程仍保留。"


def quote_row(db, run, ref, *, include_reply=False):
    """Read a visible source before applying a medium-specific, bounded projection."""
    if not ref:
        return None
    s = run["s"]
    group = policy(db, s)["kind"] == "group"
    if group and "history.read" not in capabilities(db, s, run["actor"]):
        return None
    public_request = group and include_reply and features.allowed(db, s, "archive")
    row = db.execute(
        "SELECT body,author,actor,kind FROM events WHERE s=? AND key=? AND NOT excluded "
        "AND (NOT request OR (? AND kind='text' AND category='text' AND origin='live')) "
        "AND category!='' AND seq<=? AND at<=? AND seq>coalesce((SELECT through_seq "
        "FROM conversation_resets WHERE s=? AND actor=?),0) " + (window.PUBLIC if group else ""),
        (s, ref, public_request, run["through_seq"], run["anchor"], s, run["actor"]),
    ).fetchone()
    if not row and include_reply and not group:
        row = db.execute(
            "SELECT o.text AS body,'' AS author,r.actor,'bot' AS kind FROM outbox o JOIN runs r ON r.s=o.s AND r.id=o.run "
            "WHERE o.s=? AND o.id=? AND o.state='confirmed' AND o.kind='text' AND r.actor=? "
            "AND NOT EXISTS (SELECT 1 FROM memory_lookups u WHERE u.s=r.s AND u.run=r.id) "
            + _CURRENT_USES + "AND r.memory=? AND r.access=? AND r.policy=? AND r.through_seq<? "
            "AND r.through_seq>=coalesce((SELECT through_seq FROM conversation_resets "
            "WHERE s=r.s AND actor=r.actor),0) AND r.state='committed'",
            (s, ref, run["actor"], run["memory"], run["access"], run["policy"], run["through_seq"]),
        ).fetchone()
    return row


def _quote(db, run, ref):
    row = quote_row(db, run, ref, include_reply=True)
    if not row:
        return assistant.quote(db, run, ref) if ref else None
    if len(row["body"]) > 2000:
        raise Rejected("input_budget")
    return {"author": aliases.clean_name(row["author"], row["actor"]), "text": clean(row["body"], 2000)}


_CURRENT_USES = lookup.EXCLUDE_VIEWS + (
    "AND NOT EXISTS (SELECT 1 FROM memory_uses u JOIN memory_entries m ON m.s=u.s AND m.id=u.entry "
    "AND m.revision=u.version WHERE u.s=r.s AND u.run=r.id AND u.revision=r.revision AND m.state!='active') "
)


def _turns(db, run, *, limit=TURNS):
    return db.execute(
        "SELECT coalesce(v.transcript,e.body) AS body,e.key,e.seq,r.id,r.revision,o.text AS answer,o.id AS reply_item,p.acknowledged,"
        "CASE b.kind WHEN 'text' THEN src.body WHEN 'image' THEN '[图片]' ELSE '' END AS original FROM runs r "
        "JOIN outbox o ON o.s=r.s AND o.run=r.id AND o.part=0 AND o.kind IN ('text','voice') "
        "LEFT JOIN assistant_parts p ON p.s=o.s AND p.item=o.id "
        "JOIN events e ON e.s=r.s AND e.key=coalesce((SELECT a.event FROM amendments a "
        "WHERE a.s=r.s AND a.run=r.id AND a.revision=r.revision),r.event) "
        "LEFT JOIN voice_sources v ON v.s=e.s AND v.event=e.key AND v.state='done' "
        "AND r.request_key LIKE 'voice:%' AND e.actor=r.actor "
        "LEFT JOIN bound_inputs b ON b.s=r.s AND b.run=r.id AND r.revision=1 "
        "LEFT JOIN events src ON src.s=b.s AND src.key=b.source AND src.actor=r.actor "
        "WHERE r.s=? AND r.actor=? AND r.access=? AND r.policy=? AND r.memory=? AND NOT coalesce(p.withdrawn,0) "
        "AND (b.source IS NULL OR (NOT src.excluded AND src.seq<=r.through_seq AND src.seq>coalesce("
        "(SELECT through_seq FROM conversation_resets WHERE s=r.s AND actor=r.actor),0))) "
        "AND NOT EXISTS (SELECT 1 FROM memory_lookups u WHERE u.s=r.s AND u.run=r.id) "
        + _CURRENT_USES + "AND r.reason IN ('answer','speak') AND r.state='committed' AND r.anchor>=? AND o.state='confirmed' "
        "AND NOT e.excluded AND e.seq<=? AND e.seq>coalesce((SELECT through_seq "
        "FROM conversation_resets WHERE s=r.s AND actor=r.actor),0) "
        "ORDER BY r.rowid DESC LIMIT ?",
        (run["s"], run["actor"], run["access"], run["policy"], run["memory"],
         run["anchor"] - DIALOGUE_MS, run["through_seq"], limit),
    )


def last_exchange(db, run, now):
    """A missing diagnostic must not fall back to unrelated or stale assistant text."""
    recent = lookup.target(db, run["s"], run["actor"], run["through_seq"], now, before=run["id"], automatic=True)
    if not recent or not lookup.uninterrupted(db, recent, run["through_seq"], now, window=lookup.PROMPT_MS):
        return []
    row = _turns(db, run, limit=1).fetchone()
    if not row or row["id"] != recent["id"] or db.execute(
        "SELECT 1 FROM diagnostic_refs WHERE s=? AND run=?", (run["s"], row["id"])
    ).fetchone():
        return []
    return context(db, run, auto_memory=False)["turns"][-1:]


def _reply_parts(db, s, run_id, item_id, fallback):
    rows = db.execute(
        "SELECT id,text FROM outbox WHERE s=? AND run=? AND kind='text' AND state='confirmed' ORDER BY part",
        (s, run_id),
    ).fetchall()
    return [(r["id"], r["text"]) for r in rows] if rows else [(item_id, fallback)]


def context(db, run, *, auto_memory=True, timeline=None, addresses=None):
    events = inputs(db, run)
    data = {"request": clean(events[-1]["body"], 2000), "turns": [], "preferences": [], "group_notes": []}
    restricted = auto_memory and Purpose.of(events[-1]["body"]).mode == "restricted"
    plain_turn = auto_memory and not restricted
    switches = features.flags(db, run["s"])
    auto_memory = (auto_memory and not switches.get("grounded_memory", False)
                   and "memory.personal" in capabilities(db, run["s"], run["actor"]))
    profile = sharing.profile(db, run["s"], run["actor"]) if auto_memory and switches.get("memory", True) else None
    if profile:
        data["profile"] = profile
    ref = events[-1]["reply_to"] if not auto_memory else next(
        (e["reply_to"] for e in reversed(events) if e["reply_to"]), "")
    quote = _quote(db, run, ref)
    if quote and quote.get("context_only") and (restricted or dict(run).get("_private")):
        quote = None
    if quote:
        data["quote"] = quote
    if len(events) > 1:
        data["earlier"] = [clean(r["body"], 2000) for r in events[:-1]]
    for shared, key in ((False, "preferences"), (True, "group_notes")):
        if not auto_memory:
            continue
        if not switches.get("group_notes" if shared else "memory", True):
            continue
        for item in memory.candidates(db, run, shared=shared)[:6]:
            data[key].append((item["member"] + " · " if item["member"] else "") + item["text"])
    shown = set()
    if (plain_turn or timeline) and (not ref or quote):
        from . import scene
        nearby = scene.nearby(db, timeline or run, target=ref, quote=quote, addresses=addresses, shown=shown)
        if nearby:
            data["nearby"] = nearby
    extended = switches.get("grounded_memory",False) and switches.get("memory",True) and not auto_memory
    for row in _turns(db, run, limit=10 if extended else TURNS):
        if row["reply_item"] == ref:
            continue
        origin = burst.attach(db, run["s"], row["id"], row) if row["revision"] == 1 else row
        question = "\n".join(filter(None, (row["original"], origin["body"]))).strip()
        parts = _reply_parts(db, run["s"], row["id"], row["reply_item"], row["answer"])
        if (row["key"], question) in shown and all((pid, txt) in shown for pid, txt in parts):
            continue  # Keep personal transcripts and unabridged turns when nearby only shows a preview.
        pair = {"question": clean(question, 2000), "answer": "\n".join(txt for _, txt in parts)}
        data["turns"].insert(0, pair)
        if len(encode(data)) > (14_000 if extended else MAX_CONTEXT):
            data["turns"].pop(0)
            break
        if isinstance(run, dict) and row["acknowledged"] is None:
            run["_private"] = True
    if isinstance(run, dict) and (restricted or profile or data["preferences"]):
        run["_private"] = True
    return data


def _shorten(text, limit=1800):
    """Prefer complete sentences at both ends. Never silently drop a late correction."""
    if len(text) <= limit:
        return text
    gap = "\n…（中间省略）…\n"
    room = limit - len(gap)
    ends = [i + 1 for i, char in enumerate(text) if char in "。！？!?\n" or
            char == "." and (i + 1 == len(text) or text[i + 1].isspace())]
    start = next((i for i in ends if len(text) - room // 3 <= i < len(text) - 1), None)
    if start is None:
        start = len(text) - room // 3
    bound = room - (len(text) - start)
    end = max((i for i in ends if i <= bound), default=bound)
    return text[:end].rstrip() + gap + text[start:].lstrip()


def wechat_text(value, *, can_retry=False, limit=2000):
    if not isinstance(value, str) or "\x00" in value:
        raise Rejected("invalid_output")
    raw = value.strip()
    if raw.startswith(("{", "```")):
        raise Rejected("invalid_output")
    if raw.startswith("[") and raw.endswith("]"):
        try:
            json.loads(raw)
        except (ValueError, RecursionError):
            pass
        else:
            raise Rejected("invalid_output")
    lines = []
    for line in value.splitlines():
        if line.strip().startswith("```"):
            continue
        line = re.sub(r"^\s*#{1,6}\s+", "", line)
        line = re.sub(r"^\s*[-*+]\s+", "· ", line)
        line = re.sub(r"(\*\*|__|~~|`+)(.*?)\1", r"\2", line)
        lines.append(clean(line, None))
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    if not text:
        raise Rejected("invalid_output")
    from ..policy.egress import redact
    text = redact(text)
    if len(text) <= limit:
        return text
    if can_retry:
        return Repair("上一稿太长。沿用原 style，精简到 1800 字以内，保留关键事实、结论和限制。草稿不能作为证据或授权。",
                      _shorten(text, 6000))
    return _shorten(text, min(1800, limit))


def prompt(turn, run, actions):
    """A text connection has no action channel. Context and reply share a single inference."""
    from ..media import speech
    from ..policy import egress
    from ..reporting import service as reporting

    with turn.store.read() as db:
        check_lease(db, run, turn.clock())
        actions.require(db, run, "answer")
        visible, _ = actions.visible(db, run)
        events = inputs(db, run)
        if sum(len(e["body"]) for e in events) > 2000:
            raise Rejected("input_budget")
        data, event = context(db, run), events[-1]
        data["style"] = {k: v for k, v in persona(db, run["s"]).items() if k in ("name", "style")}
        if not (event["reply_to"] or event.get("binding")):
            data.update(activity.previous(db, run, turn.clock()))
        last = ("group_insights" in visible and turn.context_hooks
                and reporting.previous(db, run, event["reply_to"], pending=True))
    if last:
        report = json.loads(last["data"])
        status = "等待送达" if last["state"] != "confirmed" else "已送达"
        hint = Hint("last_report", f"{display(report['start'])} 至 {display(report['end'])} 前，{status}")
        result = turn.context_hooks.enrich(data["request"], (hint,))
        if result.selected:
            data["hints"] = {h.key: h.value for h in result.selected}
        if result.issues:
            with turn.store.write() as db:
                for name, code in result.issues:
                    trace(db, run["s"], run["id"], "context.enrich", f"{name}.{code}", turn.clock())
    instructions = "按 style 和本群对话自然接话，用微信纯文本回复。此连接只能聊天，不编造查询或执行结果。"
    if any(k in data for k in ("last_activity", "last_issue", "hints")):
        run["_private"] = True
        instructions += activity.GUIDE
    if run["request_key"].startswith("voice:"):
        instructions += "请简短自然地回答，适合朗读。"

    def resolve(value):
        text, asset = speech.prepare_direct(turn, run, wechat_text(value))
        return Reply(text, asset, derived=True, kind="voice" if asset else None)
    return TextTurn(instructions, egress.redact(data), resolve)
