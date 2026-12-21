"""Hints about an utterance, never a judgment about the author or a promoted fact."""

from __future__ import annotations

import re

from ..context.excerpts import clean
from .purpose import assessment_language

_PLAY = re.compile(r"玩笑|说着玩|闹着玩|起哄|反话|反讽|纯属|才怪|别当真|开涮|[哈笑嘻]{2,}|[😂🤣😏]|[~～]{2,}")
_RETRACT = re.compile(
    r"取消|作废|撤回|撤销|收回|不算数|否决|不采纳|不要算|不考虑了|先别定|有变|不去了|延期再说"
)
_DENY = re.compile(
    r"我(?:从来)?没(?:有)?(?:说|同意|答应|确认)|我不(?:认同|同意|承认)|不是我(?:说|定)的|别当真|开玩笑|我说反了"
)
_OPEN = re.compile(
    r"未决|待定|待议|还在讨论|暂不算|暂不定|尚不明确|没拍板|待核实|待确认|再议|尚待|存疑|不确定|先不定|没定|未定|未敲定|"
    r"(?:没(?:有)?|未|尚未|还没|不能|不|无法|有待|还需(?:要)?|尚需|未能|请再?)(?:最终)?(?:确认|确定|拍板|决定|定案)|先别算|暂不计入"
)
_TENTATIVE = re.compile(
    r"[?？]|提议|提案|要不|暂定|建议|先看|候选|备选|推荐|考虑|打算|能否|能不能|待定|可能|也许|还得|看看能|可以吗|要是|如果|假如|听说|据说|有人说|别人说|传言|转述"
)
_CHANGE = re.compile(r"更正|改口|调整|改为|改到|改成|改期|改在|变更|换到|换成|另定|推迟|提前到")
_STATE = re.compile(r"确定|确认|决定|定为|定案|敲定|定在|就定|拍板|最终选|最后定|已解决|已恢复|恢复正常|通过了")
_CUE = re.compile(
    r"我们|你们|大家|我觉得|怎么|这个|那个|事情|之后|什么|这次|上次|还是|一下|可以|已经|有空|一起|时间|地点|明天|今天|昨天"
)


def stage(text):
    # Existing source labels stay compact. The card records individual mixed clauses.
    kind = _step(text)
    return {"open_item": "proposal", "retracted": "withdrawal", "conclusion": "statement"}.get(kind, kind)


def _step(text):
    # Prefer uncertainty to a conclusion. Never split a denial into an affirmative substring.
    if _PLAY.search(text):
        return "banter"
    if assessment_language(text):
        return "context"
    if _RETRACT.search(text) or _DENY.search(text):
        return "retracted"
    if _OPEN.search(text) or "?" in text or "？" in text:
        return "open_item"
    if _TENTATIVE.search(text):
        return "proposal"
    if _STATE.search(text):
        return "conclusion"
    return "change" if _CHANGE.search(text) else "context"


def spans(text):
    """Separate decisions from outstanding clauses. Keep reasons contiguous with their change."""
    if assessment_language(text):
        return []
    if _PLAY.search(text):
        return [["banter", 0, len(text)]]
    parts = []
    start = 0
    for end, char in enumerate(text + "。"):
        if char not in "，,；;。！？?!\n":
            continue
        stop = min(len(text), end + int(char in "？！?!"))
        if text[start:stop].strip():
            kind = _step(text[start:stop])
            if parts and kind == "context" and parts[-1][0] != "conclusion":
                parts[-1][2] = stop
            elif parts and parts[-1][0] == "context":
                parts[-1] = [kind, parts[-1][1], stop]
            else:
                parts.append([kind, start, stop])
        start = end + 1
        if len(parts) >= 12:
            if text[start:].strip():
                return []  # Do not issue a positive label if a later objection could be clipped.
            break
    return parts


def priority(text):
    """Break relevance ties without treating a speaker's statement as proof."""
    kind = stage(text[:320])
    if kind in ("statement", "change", "withdrawal"):
        return 1
    return -1 if kind == "banter" else 0


def neutral_terms(text):
    """Remove discourse cues before computing lexical overlap between two messages."""
    text = clean(text, 320).casefold().replace("[已隐藏]", " ")
    for pattern in (_PLAY, _TENTATIVE, _RETRACT, _DENY, _OPEN, _CHANGE, _STATE, _CUE):
        text = pattern.sub(" ", text)
    return text


def veto(text):
    return bool(_DENY.search(text))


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
        if same and veto(r["body"]) and (r["reply_to"] or _PLAY.search(r["body"])):
            return "self_disavowal"
        if not same and (
            r["kind"] == "sticker" or _PLAY.search(r["body"]) or value and clean(r["body"], 256) == value
        ):
            echoes.add(r["actor"])
    return "group_reaction" if len(echoes) >= 2 else ""
