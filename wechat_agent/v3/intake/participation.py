"""Explicit per-room opt-in, scoped admission and held conversation slots."""
from __future__ import annotations

from functools import partial

from ..context import conversation, scene
from ..contracts import Rejected
from ..execution.submission import Escalate, Reply
from ..media import stickers
from ..persistence.runtime import NATIVE_LEASE_MS, check_lease, finish_run, inputs
from ..persistence.storage import policy, trace
from ..policy import egress, features
from ..policy.egress import redact
from ..reporting.reports import clean
from ..scheduling.calendar import window
from . import burst


def yield_to_mention(db, s, source, now):
    """Transfer an unanswered question to its explicit mention before either worker can send."""
    row = db.execute(
        "SELECT r.s,r.id,r.state,o.state AS delivery FROM runs r "
        "LEFT JOIN outbox o ON o.s=r.s AND o.run=r.id AND o.part=0 "
        "WHERE r.s=? AND r.event=? AND r.request_key LIKE 'join:%'", (s, source)
    ).fetchone()
    if not row:
        return True
    if row["delivery"] in ("submitting", "uncertain", "confirmed"):
        # Submission already began. An absent receipt does not permit a second send.
        return False
    if row["state"] in ("queued", "running"):
        finish_run(db, row, "silent", "explicit_mention", now)
    elif row["delivery"] in ("pending", "leased"):
        db.execute("UPDATE outbox SET state='cancelled' WHERE s=? AND run=? AND state IN ('pending','leased')",
                   (s, row["id"]))
        trace(db, s, row["id"], "delivery", "cancelled", now)
    return True


def configure(db, s, now, *, free=False, echo=False, bubble=False, cooldown_s=180, max_daily=8, quiet_s=3600):
    if (policy(db, s)["kind"] != "group" or any(type(x) is not bool for x in (free, echo, bubble))
            or type(cooldown_s) is not int or not 10 <= cooldown_s <= 86400
            or type(max_daily) is not int or not 1 <= max_daily <= 500
            or type(quiet_s) is not int or not 60 <= quiet_s <= 86400):
        raise Rejected("invalid_participation")
    if not db.execute(
        "INSERT INTO participation VALUES(?,?,?,?,?,?,?) ON CONFLICT(s) DO UPDATE SET "
        "free=excluded.free,echo=excluded.echo,bubble=excluded.bubble,cooldown_s=excluded.cooldown_s,"
        "max_daily=excluded.max_daily,quiet_s=excluded.quiet_s "
        "WHERE (free,echo,bubble,cooldown_s,max_daily,quiet_s)!=(excluded.free,excluded.echo,excluded.bubble,"
        "excluded.cooldown_s,excluded.max_daily,excluded.quiet_s)",
        (s, free, echo, bubble, cooldown_s, max_daily, quiet_s),
    ).rowcount:
        return
    for row in db.execute(
        "SELECT id FROM runs WHERE s=? AND state IN ('queued','running') AND request_key LIKE 'join:%'", (s,),
    ).fetchall():
        db.execute("UPDATE runs SET state='cancelled',reason='participation_changed',lease=NULL,until_ms=NULL "
                   "WHERE s=? AND id=?", (s, row["id"]))
        trace(db, s, row["id"], "run", "participation_changed", now)
    db.execute(
        "UPDATE outbox SET state='cancelled' WHERE s=? AND state IN ('pending','leased') AND run IN "
        "(SELECT run FROM participation_runs WHERE s=?)", (s, s),
    )


def usage(db, s, now):
    day, _ = window("today", now)
    result = db.execute(
        "SELECT count(*) FILTER (WHERE p.at>=?) AS used,max(p.at) AS latest FROM participation_runs p "
        "JOIN runs r ON p.s=r.s AND p.run=r.id WHERE p.s=? AND p.at>=? AND "
        "(r.state IN ('queued','running') OR EXISTS (SELECT 1 FROM outbox o WHERE o.s=r.s AND o.run=r.id "
        "AND o.state IN ('pending','leased','submitting','confirmed','uncertain')))",
        (day, s, now-86_400_000),
    ).fetchone()
    return dict(result)


def status(db, s, now):
    policy(db, s)
    row = db.execute("SELECT * FROM participation WHERE s=?", (s,)).fetchone()
    config = (
        dict(row)
        if row
        else {"free": 0, "echo": 0, "bubble": 0, "cooldown_s": 180, "max_daily": 8, "quiet_s": 3600}
    )
    config.pop("s", None)
    return {**config, **usage(db, s, now)}


def choose(db, s, msg, seq, now):
    if (msg.kind != "text" or not burst.short(msg) or msg.addressed or burst.directed_elsewhere(msg)
            or msg.at < now-60_000 or "@" in msg.text or "＠" in msg.text):
        return ""
    # Directed questions and diagnostic follow-ups are routed before this optional path.
    if sum(c.isalnum() for c in msg.text) < 2:
        return ""
    cfg = db.execute("SELECT * FROM participation WHERE s=? AND (free OR echo OR bubble)", (s,)).fetchone()
    if not cfg:
        return ""
    if (db.execute("SELECT 1 FROM runs WHERE s=? AND state IN ('queued','running') LIMIT 1", (s,)).fetchone()
            or db.execute("SELECT 1 FROM outbox WHERE s=? AND state IN ('pending','leased','submitting') LIMIT 1",
                          (s,)).fetchone()
            or db.execute("SELECT 1 FROM participation_runs WHERE s=? AND at>? LIMIT 1", (s, now-5000)).fetchone()):
        return ""
    counts = usage(db, s, now)
    if (counts["used"] >= cfg["max_daily"]
            or counts["latest"] is not None and now < counts["latest"] + cfg["cooldown_s"]*1000):
        return ""
    prev = db.execute("SELECT actor,body,at,category,request,excluded,reply_to FROM events "
                      "WHERE s=? AND seq<? AND origin='live' ORDER BY seq DESC LIMIT 2", (s, seq)).fetchall()
    if (cfg["echo"] and len(prev) == 2 and len({msg.actor, *(r["actor"] for r in prev)}) == 3 and
            all(not r["request"] and not r["excluded"] and r["category"] == "text"
                and msg.at-60_000 <= r["at"] <= msg.at and r["body"].strip() == msg.text.strip() for r in prev)):
        return "echo"
    if prev and prev[0]["body"].strip() == msg.text.strip():
        return ""
    if cfg["bubble"] and prev and msg.at-prev[0]["at"] >= cfg["quiet_s"]*1000:
        return "bubble"
    if any(r["actor"] == msg.actor and not r["request"] and not r["excluded"] and msg.at - 60_000 <= r["at"] <= msg.at
           and (bool(r["reply_to"]) or "@" in r["body"] or "＠" in r["body"]) for r in prev):
        return ""
    return "free" if cfg["free"] else ""


_PROMPT = (
    "群里没人 @ 你，默认输出 [静默]。只在当下这句真有好接的梗、明显能顺嘴接一句或冷场冒泡时，"
    "按 role.style 发一句简短纯文本（没听过也能顺口吃瓜/问一句，别装懂）。"
    "只接眼前这一句，不翻之前的旧话头；别人在点名找人、互怼或抱怨时直接 [静默]，"
    "绝不劝架、不当和事佬、不教人怎么做、不说教。"
    "free 是随缘少插话，bubble 是冷场后冒泡，只有 echo 可跟着复读。没合适表情就发文字。"
)
_LOOKUP_HINT = "如果群里聊到你不熟的新词、热梗、作品、新闻、工具或公众人物，且查清后值得顺嘴接一句，只输出 [查一下]。"
LOOKUP_GUIDE = (
    "群里没人 @ 你，你是普通群友，先查清提到的新词、梗或话题再决定要不要顺嘴接一句。"
    "查完后按 style 发一句简短自然的微信纯文本；如果觉得没啥好接的或原本是别人在私聊，直接输出 [静默]。"
    "别说教，别列参考来源。"
)


def _interjection(text, *, can_search=False):
    if text == "[静默]":
        return text, {"decision": "silent"}
    if can_search and text == "[查一下]":
        return text, {"decision": "lookup"}
    return conversation.wechat_text(text, limit=160), {"decision": "speak"}


def _escalate(turn, run):
    s = run["s"]
    with turn.store.write() as db:
        now = turn.clock()
        check_lease(db, run, now)
        db.execute(
            "INSERT OR IGNORE INTO read_runs(s,run,connection,started,lane) VALUES(?,?,?,?,'chat')",
            (s, run["id"], turn.native_read.key, now),
        )
        db.execute(
            "UPDATE runs SET until_ms=min(deadline,?) WHERE s=? AND id=?",
            (now + NATIVE_LEASE_MS, s, run["id"]),
        )
        trace(db, s, run["id"], "participation", "lookup", now)
    run["read"] = {
        "connection": turn.native_read.key, "started": now, "tools": 0,
        "checkpoint": None, "lane": "chat", "heavy": 0,
    }
    return Escalate()


def _resolve(turn, run, mode, text, labels, can_search, value):
    if isinstance(value, str) and value.strip() in ("", "[静默]"):
        return None
    if can_search and isinstance(value, str) and value.strip() == "[查一下]":
        return _escalate(turn, run)
    reply = conversation.wechat_text(value)
    if not reply.startswith("[表情:"):
        return None if mode != "echo" and reply.strip() == text.strip() else Reply(reply[:240], derived=True)
    if not labels and reply.endswith("]") and mode in ("echo", "bubble"):
        return Reply("来啦～", derived=True)
    if not reply.endswith("]") or reply[4:-1] not in labels:
        raise Rejected("invalid_participation")
    _, asset = stickers.read(turn, run, {"action": "sticker", "label": reply[4:-1]})
    return Reply(asset=asset, derived=True)


def prompt(turn, run, actions):
    """Unaddressed candidates get one fast inference, optionally escalating to read-only search."""
    s = run["s"]
    with turn.store.read() as db:
        check_lease(db, run, turn.clock())
        actions.require(db, run, "answer")
        visible, _ = actions.visible(db, {**run, "read": True} if turn.native_read else run)
        mode = db.execute("SELECT mode FROM participation_runs WHERE s=? AND run=?", (s, run["id"])).fetchone()[0]
        text = clean(inputs(db, run)[0]["body"], 256)
        labels = list(stickers.collection(db, s)) if mode in ("bubble", "echo") and features.allowed(db, s, "stickers") else []
        can_search = bool(mode in ("free", "bubble") and turn.native_read and "search" in visible
                          and getattr(turn.web, "allow_search", False) and egress.Egress.bind(text).search)
        role = conversation.persona(db, s)
        data = {"text": text, "mode": mode, "stickers": labels, "role": {"name": role["name"], "style": role["style"]}}
        if nearby := scene.nearby(db, run):
            data["nearby"] = nearby
    instructions = f"{role['style']}\n\n{_PROMPT}" + (_LOOKUP_HINT if can_search else "")
    if labels:
        instructions += "也可只发一张已有表情，输出 [表情:标签]，标签必须来自 stickers。"
    quick = partial(turn.fast_infer, run, "participation", instructions, data, timeout_s=3,
                    decode=partial(_interjection, can_search=can_search))
    return conversation.TextTurn(instructions, redact(data),
                                 partial(_resolve, turn, run, mode, text, labels, can_search), 8_000, quick)
