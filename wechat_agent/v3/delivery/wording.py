"""Rewrite one known status, never user material or the text of a receipt."""
from dataclasses import replace

from ..activity.diagnostic_codes import CODES
from ..context.conversation import persona, wechat_text
from ..context.excerpts import clean
from ..contracts import Rejected
from ..policy.egress import redact
from .outbox import _can_send, _get

RECOVERABLE = {"stale_fact", "memory_full", "duplicate_change", "duplicate_job", "schedule_limit", "stale_job"}
UNSAVED = "这次的更改没能保存。"
FAILED = "这次没能完成，稍后再试吧。"
_PROMPT = ("用 persona 的口吻，把 fact 改写成一两句简短自然的微信消息。仅改措辞，保留状态与不确定性。"
           "不能声称已发送、已送达或已执行其他操作，不承诺重试，不添加原因，不提错误码。仅输出正文。")


def _line(text):
    line = wechat_text(text)
    if len(line) > 100 or any(term in line for term in ("已发送", "已发出", "已送达", "已收到", "已签收")):
        raise Rejected("invalid_output")
    return line, {"decision": "worded"}


def phrase(turn, run, route, event, fact, *, guard=None):
    with turn.store.read() as db:
        role = persona(db, run["s"])
    style = {"name": clean(role["name"], 32), "style": clean(redact(role["style"]), 480)}
    context = {"persona": style, "fact": fact, "event": event}
    return turn.fast_infer(run, route, _PROMPT, context, timeout_s=2.5, max_tokens=100,
                           guard=guard, decode=_line) or fact


def failure(turn, run, code):
    if code == "policy_denied":
        return "这条内容有转发限制。"
    event = code if code in CODES | RECOVERABLE | {"model_unavailable", "storage_error"} else "execution_error"
    fact = UNSAVED if event in RECOVERABLE | {"storage_error"} else FAILED
    try:
        return phrase(turn, run, "fallback", event, fact)
    except Rejected:
        # A cancelled run will be discarded by the final lease check.
        return fact


def _rewrite(turn, run, guard, text, media):
    """Only rephrase a known fact. Keep the actual caption, transcript and business summary local."""
    if run["reason"] == "policy_denied":
        return text
    if media:
        kind, reason, caption = media
        if caption:
            lead, _, fact = text.rpartition("\n")
            line = phrase(turn, run, "delivery", reason, fact, guard=guard)
            return lead + "\n" + line if len(lead) + len(line) < 2000 else text
        if kind == "voice":
            fact, _, rest = text.partition("\n")
            line = phrase(turn, run, "delivery", reason, fact, guard=guard)
            return line + "\n" + rest if len(line) + len(rest) < 2000 else text
        return phrase(turn, run, "delivery", reason, text, guard=guard)
    if run["reason"] in RECOVERABLE and text.endswith(UNSAVED):
        line = phrase(turn, run, "fallback", run["reason"], UNSAVED, guard=guard)
        draft = text.removesuffix(UNSAVED) + line
        return draft if len(draft) <= 2000 else text
    if run["reason"] in ("status", "cancel") and run["linked"] and text.count("。") == 1:
        return phrase(turn, run, "status", run["reason"], text, guard=guard)
    return text


def prepare(turn, s, device, packet, media=None):
    """Already committed. The active delivery attempt fences both inference and text substitution."""
    def guard(db, run, now):
        item = _get(db, s, device, packet.attempt)
        if (item["state"] != "leased" or item["current"] != packet.attempt
                or item["until_ms"] <= now or not _can_send(db, item, now)):
            raise Rejected("lease_lost")
        current = db.execute("SELECT r.*,EXISTS(SELECT 1 FROM run_links l WHERE l.s=r.s AND l.child=r.id "
                             "AND l.kind IN ('status','cancel')) linked FROM runs r WHERE s=? AND id=?",
                             (s, item["run"])).fetchone()
        return dict(current, until_ms=item["until_ms"])

    try:
        with turn.store.read() as db:
            run = guard(db, None, turn.clock())
        text = _rewrite(turn, run, guard, packet.text, media)
        if text == packet.text:
            return packet
        with turn.store.write() as db:
            guard(db, run, turn.clock())
            if db.execute("UPDATE outbox SET text=? WHERE s=? AND id=? AND text=?",
                          (text, s, packet.item, packet.text)).rowcount:
                return replace(packet, text=text)
        return packet
    except Rejected:
        return None
