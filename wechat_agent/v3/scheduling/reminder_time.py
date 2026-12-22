"""Shared Chinese time expressions. Parsing does not authorize a reminder or a group publication."""

from __future__ import annotations

import re
import unicodedata
from datetime import timedelta

from ..contracts import Rejected
from . import triggers
from .calendar import local

NUMBER = r"[0-9一二两三四五六七八九十零〇]{1,3}"
CLOCK = re.compile(
    rf"(?P<period>早上?|上午|中午|下午|晚上?)?(?P<hour>{NUMBER})(?:点钟?|时|:)(?P<minute>半|{NUMBER}分?)?"
)
_DAY = re.compile(
    rf"每(?:个)?月(?:({NUMBER})[日号]|(最后一天|底))|每(?:个)?(?:周|星期)([一二三四五六日天1-7])|每天|每日|每(?=[早晚])"
)
_AFTER = re.compile(rf"({NUMBER}|\d{{1,6}})(分钟|小时)后")
_INTERVAL = re.compile(rf"每(?:隔)?({NUMBER}|[0-9]{{1,6}})(?:个)?(分钟|小时)")
_DATE = re.compile(r"(?P<day>[今明后])(?:天|(?=[早晚]))|[0-9]{4}-[0-9]{2}-[0-9]{2}")
_MORE_TIME = re.compile(
    r"早上|早晨|晚上|晚间|早晚|凌晨|上午|下午|中午|午夜|傍晚|[0-9零〇一二两三四五六七八九十:点时分秒刻半]"
    r"|(?:之|以)?[前后]|左右|大约|大概|开始|起[，,]|[或和及至、]|到(?=\d|[早晚今明上下])|每|[今明后]天|下[周月]|星期|周[一二三四五六日天]"
)


def expression(text):
    """A literal recurrence may include the speaker's leading '以后'."""
    return re.sub(r"^(?:记得|以后|今后)[，,]?\s*(?=每)", "", text)


def split_leading(text):
    """Locate a time immediately after the reminder verb. Preserve the exact subject span."""
    text = expression(text)
    positions = [i for i, ch in enumerate(text[:40]) if not ch.isspace()]
    compact = unicodedata.normalize("NFKC", "".join(text[i] for i in positions))
    if not compact or len(compact) != len(positions):
        return "", text
    if interval := _INTERVAL.match(compact) or _AFTER.match(compact):
        end = interval.end()
    elif compact.startswith("半小时后"):
        end = len("半小时后")
    else:
        day = _DAY.match(compact) or _DATE.match(compact)
        end = day.end() if day else 0
        if clock := CLOCK.match(compact, end):
            end = clock.end()
            # A following numeral can also be part of a location or activity.
            # 九点一起开会 starts at nine. 九点三楼开会 is not 09:03.
            if clock["minute"] == "一" and compact[end:].startswith("起"):
                end -= 1
            elif clock["minute"] and ":" not in clock[0] and not clock["minute"].endswith(("半", "分")):
                return "", text
        if not end:
            return "", text
    cut = positions[end - 1] + 1
    subject = text[cut:].strip()
    if subject.startswith(("，", ",", "：", ":")):
        subject = subject[1:].strip()
    # Never fall back to 09:00 on a partial clock, a range or a second date.
    if not subject.startswith("一起") and _MORE_TIME.match(unicodedata.normalize("NFKC", subject)):
        return "", text
    return text[:cut], subject


def number(value):
    if value.isdecimal():
        return int(value)
    value = value.replace("两", "二").replace("〇", "零")
    digits = "零一二三四五六七八九"
    if value in digits and len(value) == 1:
        return digits.index(value)
    if re.fullmatch(r"[一二三四五六七八九]?十[一二三四五六七八九]?", value):
        left, right = value.split("十")
        return (digits.index(left) if left else 1) * 10 + (digits.index(right) if right else 0)
    if re.fullmatch("零[一二三四五六七八九]", value):
        return digits.index(value[-1])
    raise Rejected("invalid_schedule")


def parse(literal, anchor=None):
    # Use the existing trigger parser for actual date arithmetic and range validation.
    text = "".join(unicodedata.normalize("NFKC", expression(literal)).split())
    if interval := _INTERVAL.fullmatch(text):
        return {"kind": "every", "minutes": number(interval[1]) * (60 if interval[2] == "小时" else 1)}
    if m := _AFTER.fullmatch(text):
        return {
            "kind": "at",
            "after_minutes": number(m[1]) * (60 if m[2] == "小时" else 1),
        }
    if text == "半小时后":
        return {"kind": "at", "after_minutes": 30}
    day = _DAY.match(text)
    if day:
        rule = {"kind": "daily"}
        if day[1]:
            rule.update(kind="monthly", day=number(day[1]))
        elif day[2]:
            rule.update(kind="monthly", day="last")
        elif day[3]:
            rule.update(kind="weekly", weekday=7 if day[3] in "日天" else number(day[3]))
        clock = text[day.end() :]
    else:
        date = _DATE.match(text)
        if not date or anchor is None or date.end() == len(text):
            raise Rejected("invalid_schedule")
        when, clock = date[0], text[date.end() :]
        if day_name := date["day"]:
            when = (local(anchor).date() + timedelta(days="今明后".index(day_name))).isoformat()
        rule = {"kind": "at"}
    if clock:
        match = CLOCK.fullmatch(clock)
        if not match or (":" in clock and not re.fullmatch(r"[0-9]{2}", match["minute"] or "")):
            raise Rejected("invalid_schedule")
        hour = number(match["hour"])
        minute = match["minute"] or "0"
        if match["period"] and not 1 <= hour <= 12:
            raise Rejected("invalid_schedule")
        period = match["period"]
        if period in ("早", "晚"):
            period += "上"
        if period == "晚上" and hour == 12:
            if rule["kind"] != "daily":
                # A weekday or date at "midnight" can name either adjacent day.
                raise Rejected("invalid_schedule")
            hour = 0
        elif period == "中午":
            if hour in (1, 2):
                hour += 12
            elif hour not in (11, 12):
                raise Rejected("invalid_schedule")
        elif period in ("下午", "晚上") and hour < 12:
            hour += 12
        elif period in ("上午", "早上", "下午") and hour == 12:
            raise Rejected("invalid_schedule")
        minute = 30 if minute == "半" else number(minute.removesuffix("分"))
        if rule["kind"] == "at":
            rule.update(local=f"{when} {hour:02}:{minute:02}")
        else:
            rule.update(hour=hour, minute=minute)
    return rule


def _intervals(source):
    text = "".join(unicodedata.normalize("NFKC", source).split())
    found = []
    for pattern in (_INTERVAL, _AFTER, _DAY, _DATE):
        for match in pattern.finditer(text):
            if pattern is _DATE and match[0] == "今天" and found and not CLOCK.match(text, match.end()):
                continue
            span, _ = split_leading(text[match.start():])
            if not span:
                raise Rejected("reminder_missing_time")
            found.append(span)
    return found + ["半小时后"] * text.count("半小时后")


def without_padding(fields, expected):
    """Some clients fill unused clock fields with integer zero. Never discard a meaningful midnight."""
    if not isinstance(fields, dict):
        return fields
    zeros = {"hour", "minute", "day", "weekday", "minutes", "after_minutes"} - expected.keys()
    return {k: v for k, v in fields.items() if k not in zeros or type(v) is not int or v != 0}


def typed(supplied, anchor, evidence):
    """The structured trigger stands alone. A clear leading timestamp can contradict it."""
    value = fields_for(supplied.get("kind") if isinstance(supplied, dict) else None, supplied)
    rule = triggers.requested(value, anchor, 1)
    if rule.kind == "at":
        rule.next_after(anchor)
    # Do not search the utterance for an admissible expression. Unrecognized syntax,
    # corrections and relative instructions are left to the caller.
    literal, rest = split_leading(evidence)
    if literal and not any(c in rest for c in "，,。；;"):
        try:
            explicit = triggers.requested(parse(literal, anchor), anchor, 1)
        except Rejected:
            pass
        else:
            if rule != explicit:
                raise Rejected("invalid_schedule")
    return value


def fields_for(kind, data):
    if not isinstance(data, dict) or not isinstance(kind, str):
        raise Rejected("invalid_schedule")
    fields = {"at": ("local", "after_minutes"), "every": ("minutes",), "daily": ("hour", "minute"),
              "weekly": ("hour", "minute", "weekday"), "monthly": ("hour", "minute", "day")}
    if kind not in fields:
        raise Rejected("invalid_schedule")
    keep = dict.fromkeys(fields[kind])
    if kind == "at" and data.get("local"):
        keep.pop("after_minutes")
    return without_padding(data, keep)


def verify(source, supplied, anchor, *, supplement="", current=None):
    """Bind a proposed calendar to a single explicit time, not to model wall time."""
    spans = _intervals(source)
    if supplement:
        more = _intervals(supplement)
        if not spans:
            spans, anchor = more, current
            if len(more) == 1 and _DATE.fullmatch(more[0]) and (clock := CLOCK.search(source)):
                spans = [more[0] + clock[0]]
        elif len(spans) == 1 and _DATE.fullmatch(spans[0]):
            if more and len(more) == 1 and more[0].startswith(spans[0][0]) and _DATE.match(more[0]):
                spans = more
            elif CLOCK.fullmatch(supplement):
                spans = [spans[0] + supplement]
            else:
                raise Rejected("reminder_missing_time")
        elif more:
            raise Rejected("invalid_schedule")
    if not spans or len(spans) == 1 and _DATE.fullmatch(spans[0]):
        raise Rejected("reminder_missing_time")
    if len(spans) != 1:
        raise Rejected("invalid_schedule")
    value = parse(spans[0], anchor)
    if isinstance(supplied, str):
        if supplied not in source and supplied not in supplement:
            raise Rejected("invalid_schedule")
        supplied = parse(supplied, anchor)
    rule = triggers.requested(value, anchor, 1)
    supplied = without_padding(supplied, value)
    if supplied is not None and (triggers.requested(supplied, anchor, 1) != rule or
                                 value["kind"] == "at" and supplied.keys() != value.keys()):
        raise Rejected("invalid_schedule")
    if value["kind"] == "at":
        rule.next_after(anchor)
    return value
