"""Hints about an utterance, never a judgment about the author or a promoted fact."""

from __future__ import annotations

import re

from ..excerpts import clean

_PLAY = re.compile(r"玩笑|说着玩|闹着玩|起哄|反话|反讽|纯属|才怪|别当真|开涮|[哈笑嘻]{2,}|[😂🤣😏]|[~～]{2,}")
_RETRACT = re.compile(
    r"取消|作废|撤回|撤销|收回|不算数|先别定|先不定|没定|未定|(?:没(?:有)?|未|尚未|还没)(?:最终)?(?:确认|确定|拍板|决定)|有变|不去了|延期再说"
)
_TENTATIVE = re.compile(
    r"[?？]|待确认|不确定|提议|提案|要不|暂定|建议|考虑|打算|能否|能不能|待定|可能|也许|还得|看看能|可以吗|要是|如果|假如|听说|据说"
)
_CHANGE = re.compile(r"更正|调整|改为|改到|改成|改期|改在|变更|换到|换成|另定|推迟|提前到")
_STATE = re.compile(r"确定|确认|决定|定为|敲定|定在|就定|拍板|最终|最后定|已解决|已恢复|恢复正常|通过了")
_CUE = re.compile(
    r"我们|你们|大家|我觉得|怎么|这个|那个|事情|之后|什么|这次|上次|还是|一下|可以|已经|有空|一起|时间|地点|明天|今天|昨天"
)


def stage(text):
    if _PLAY.search(text):
        return "banter"
    if _TENTATIVE.search(text):
        return "proposal"
    if _RETRACT.search(text):
        return "withdrawal"
    if _CHANGE.search(text):
        return "change"
    if _STATE.search(text):
        return "statement"
    return "context"


def priority(text):
    """Break relevance ties without treating a speaker's statement as proof."""
    kind = stage(text[:320])
    if kind in ("statement", "change", "withdrawal"):
        return 1
    return -1 if kind == "banter" else 0


def neutral_terms(text):
    """Remove discourse cues before computing lexical overlap between two messages."""
    text = clean(text, 320).casefold().replace("[已隐藏]", " ")
    for pattern in (_PLAY, _TENTATIVE, _RETRACT, _CHANGE, _STATE, _CUE):
        text = pattern.sub(" ", text)
    return text


def reaction(source, following):
    """Only downgrade confidence. Never treat repetition, silence or applause as confirmation."""
    echoes = set()
    value = clean(source["body"], 256)
    for r in following:
        if r["seq"] == source["seq"]:
            continue
        if r["reply_to"] and r["reply_to"] != source["key"]:
            continue
        same = source["actor"] == r["actor"]
        if same and _PLAY.search(r["body"]) and ("别当真" in r["body"] or "开玩笑" in r["body"]):
            return "self_disavowal"
        if not same and (
            r["kind"] == "sticker" or _PLAY.search(r["body"]) or value and clean(r["body"], 256) == value
        ):
            echoes.add(r["actor"])
    return "group_reaction" if len(echoes) >= 2 else ""
