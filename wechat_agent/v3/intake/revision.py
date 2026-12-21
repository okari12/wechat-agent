"""Narrow edits with a verifiable referent. A new full instruction replaces the old one."""

from __future__ import annotations

import re

from ..policy.egress import public_text, unquoted

_COUNT = r"(?:[1-9]\d?|[一二两三四五六七八九十]{1,3})"
_PARTY = re.compile(r"(?<![0-9一二两三四五六七八九十])(?P<count>" + _COUNT + r")\s*个?人(?!民|员|工|事|气)")
_EDIT = re.compile(
    r"(?:(?:刚才?|刚刚)?(?:数漏了|数错了|算错了|说错了|人数有误)[，, ]*)?"
    r"(?:请|帮我)?(?:把)?(?:人数|我们|总共)?(?:改成|改为|调整为|改到|换成)"
    r"(?P<count>" + _COUNT + r")\s*个?人[，, ]*(?:其[他它]|其余|别的)(?:都)?(?:照旧|不变|一样)[。！! ]*"
)
_LOCAL_ONLY = re.compile(
    r"(?:算了[，, ]*)?(?:别|先别|不用|不要|停止|取消)(?:再)?(?:搜(?:索)?|联网|外查|上网查)(?:了)?[，,。 ]*"
    r"(?:就|仅|只)?(?:按|看|根据|用)(?:我|刚才|刚刚|贴|发|的|群里|上面|本群|那条|之前|那份|这条)*"
    r"(?:通知|公告|消息|原话|记录|文字|内容)(?:来|里|中|的|说|告诉|回答|看|下|一|我|时间|日期|地点|在哪|位置|几点|"
    r"开门|开始|就行|可以|只|要|即可|吧|好|[，,。！？!? ])*"
)
_NO_EXTERNAL = re.compile(r"搜|查|官网|公开|访问|联网|https?://", re.IGNORECASE)


def compose(events):
    """Reconstruct only the user's explicit replacement, rechecking each preceding revision."""
    active = events[0]
    for edit in events[1:]:
        current = edit["body"].strip()
        if (
            edit["reply_to"]
            and edit["reply_to"] == events[0].get("key")
            and (_LOCAL_ONLY.fullmatch(current) or _EDIT.fullmatch(current))
        ):
            edit = dict(edit, reply_to="")
        if _LOCAL_ONLY.fullmatch(current) and not edit["reply_to"]:
            active = dict(edit, binding="local_revision")
            continue
        original = active["body"]
        change = _EDIT.fullmatch(current)
        if (
            not change
            or edit["reply_to"]
            or active.get("binding")
            or active.get("parts")
            or active["reply_to"]
            or unquoted(original) != original
            or len(original) > 6000
            or "://" in original
        ):
            active = edit
            continue
        counts = list(_PARTY.finditer(original))
        if len(counts) != 1 or "提醒" in original[: counts[0].end()]:
            active = edit
            continue
        start, end = counts[0].span("count")
        revised = original[:start] + change["count"] + original[end:]
        active = dict(edit, body=revised, corrected=current)
    return active


def tracked_inputs(events):
    return [*events[:-1], compose(events)] if len(events) > 1 else events


def scene_view(db, run, event):
    """A local correction can refer to notices posted during a search, never after the correction."""
    if event.get("binding") != "local_revision":
        return run
    stamp = db.execute(
        "SELECT at,received FROM events WHERE s=? AND key=? AND actor=? AND NOT excluded",
        (run["s"], event["key"], run["actor"]),
    ).fetchone()
    at = max(run["anchor"], min(stamp["received"], stamp["at"]))
    own = bool(re.search(r"我.{0,6}(?:发|贴)", event["body"]))
    return dict(run, through_seq=event["seq"] - 1, anchor=at, only_actor=own)


def candidate(msg):
    text = msg.text.strip()
    return (
        msg.kind == "text"
        and not msg.link
        and len(text) <= 140
        and bool(_LOCAL_ONLY.fullmatch(text) or _EDIT.fullmatch(text))
    )


def applies(events, msg):
    last = compose(events)
    if last.get("binding") or not _NO_EXTERNAL.search(public_text(last["body"])):
        return False
    edit = compose([*events, {"body": msg.text.strip(), "reply_to": msg.reply_to}])
    return bool(edit.get("binding") or edit.get("corrected"))
