"""Local, deterministic PNG typesetting from the same verified report as the text view."""
from __future__ import annotations

from functools import lru_cache
from io import BytesIO
from pathlib import Path
import re

from .reports import coverage_text, heading, no_topics, topic_members, topic_time, topic_title

FONTS = (
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "C:/Windows/Fonts/msyh.ttc",
)


def wrap_lines(text, width, measure):
    """Balance a short last line and keep closing punctuation with the preceding text."""
    # Never divide a short number, date, time or Latin word across two lines.
    keep = set()
    for token in re.finditer(r"[a-zA-Z0-9]+(?:[.:/_-][a-zA-Z0-9]+)*(?:年|月|日|%)?", text):
        if measure(token[0]) <= width:
            keep.update(range(token.start() + 1, token.end()))
    lines, start = [], 0
    while text:
        cut = 1
        while cut < len(text) and measure(text[:cut + 1]) <= width:
            cut += 1
        if cut < len(text):
            limits = [i for i in range(1, cut + 1) if start + i not in keep]
            natural = [i for i in limits if text[i] not in "，。、；：！？）》】」”’…,.!? "
                       and text[i - 1] not in "（《【「“‘"]
            choices = natural or limits or [cut]
            target = (len(text) + 1) // 2 if len(text) - cut < 5 else cut
            cut = min(choices, key=lambda i: abs(target - i))
        lines.append(text[:cut])
        start += cut
        text = text[cut:]
    return lines


def typeface(font_path=None):
    from PIL import ImageFont

    path = font_path or next((p for p in FONTS if Path(p).is_file()), "")
    if not path:
        raise OSError("missing_font")

    @lru_cache(maxsize=16)
    def font(size):
        index = int(Path(path).name == "STHeiti Medium.ttc")
        return ImageFont.truetype(str(path), size, index=index, layout_engine=ImageFont.Layout.BASIC)

    return font


def image_bytes(report, theme="paper", font_path=None):
    from PIL import Image, ImageDraw

    font = typeface(font_path)

    def wrap(text, size, width=872):
        text = re.sub(r"[\U00010000-\U0010ffff\ufe0f]+", "·", text)
        return wrap_lines(text, width, font(size).getlength)

    sections = [(wrap(topic_title(t), 38, 570), wrap(t["body"], 32), topic_time(t),
                 wrap(topic_members(t), 26, 875)) for t in report["topics"]]
    quotes = [(wrap(q["text"], 33, 820), q) for q in report["quotes"]]
    height = 1016 + sum(91 + len(h) * 54 + len(b) * 47 + len(m) * 40 for h, b, _, m in sections)
    height += sum(138 + len(lines) * 50 for lines, _ in quotes)
    if not sections:
        height += 116
    if quotes:
        height += 88
    if height > 7200:
        raise ValueError("report_too_long")
    paper, ink, muted, brand, light = (
        ("#F7F3E9", "#172F31", "#45605D", "#B4442C", "#D9E9DF") if theme == "paper"
        else ("#E9EFF6", "#182838", "#405366", "#285291", "#D1DFF2")
    )
    with Image.new("RGB", (1080, height), paper) as canvas:
        draw = ImageDraw.Draw(canvas)

        def text(x, y, value, size=32, color=ink, bold=False):
            draw.text((x, y), str(value), font=font(size), fill=color, anchor="lt", stroke_width=int(bold))

        draw.rectangle((0, 0, 1080, 14), fill=brand)
        title, period = heading(report)
        text(66, 66, title, 64, bold=True)
        text(66, 166, period, 31, muted)
        draw.rounded_rectangle((805, 71, 1014, 133), 31, fill=light)
        badge = f"{len(sections)} 个话题"
        text(910 - font(28).getlength(badge) / 2, 88, badge, 28, muted, True)
        for i, (name, number) in enumerate((("消息", report["total"]), ("发言人数", report["people"]),
                                             ("文字字数", report["characters"]))):
            x = 66 + 321 * i
            draw.rounded_rectangle((x, 245, x + 302, 407), 18, fill="#FFFFFF")
            text(x + 24, 271, name, 27, muted)
            size = 45
            while font(size).getlength(str(number)) > 250 and size > 20:
                size -= 1
            text(x + 24, 329, number, size, brand, True)
        text(66, 463, "每小时活跃度", 32, bold=True)
        peak = max(report["hours"]) or 1
        peaks = [i for i, n in enumerate(report["hours"]) if n == peak]
        label = f"最高每小时 {peak} 条"
        if len(peaks) == 1:
            label = f"最活跃  {peaks[0]:02}:00–{peaks[0] + 1:02}:00  ·  {peak} 条"
        text(1010 - font(26).getlength(label), 468, label, 26, muted)
        for hour, count in enumerate(report["hours"]):
            x = 70 + hour * 39
            high = 642 - int(108 * count / peak)
            draw.rounded_rectangle((x, high, x + 27, 646), 4, fill=brand if count == peak else muted)
            if hour % 3 == 0:
                text(x, 664, f"{hour:02d}", 23, muted)
        categories = report["formats"]
        for i, (key, label) in enumerate((("text", "文字"), ("shares", "分享"), ("media", "媒体"),
                                          ("stickers", "表情"))):
            x = 70 + i * 239
            draw.rounded_rectangle((x, 744, x + 220, 807), 12, fill=light)
            value = f"{label}  {categories[key]}"
            text(x + (220 - font(26).getlength(value)) / 2, 761, value, 26, muted)
        y = 863
        if not sections:
            text(66, y, no_topics(report), 32, muted)
            y += 116
        for i, (title_lines, body, dates, members) in enumerate(sections, 1):
            draw.line((66, y, 1013, y), fill=muted, width=2)
            y += 32
            text(67, y, f"{i:02d}", 36, brand, True)
            text(1010 - font(25).getlength(dates), y + 7, dates, 25, muted)
            for line in title_lines:
                text(157, y, line, 38, bold=True)
                y += 54
            for line in members:
                text(100, y, line, 26, muted)
                y += 40
            y += 11
            for line in body:
                text(100, y, line)
                y += 47
            y += 48
        if quotes:
            text(66, y, "原话回放", 38, brand, True)
            y += 88
        for lines, quote in quotes:
            draw.rounded_rectangle((66, y, 1013, y + 115 + len(lines) * 50), 18, fill=light)
            text(103, y + 23, quote["author"] + "   ·   " + quote["at"], 26, muted)
            y += 77
            for line in lines:
                text(103, y, line, 33)
                y += 50
            y += 61
        text(66, height - 93, coverage_text(report), 26, muted)
        text(861, height - 93, "北京时间", 26, muted)
        result = BytesIO()
        canvas.save(result, "PNG")
        return result.getvalue()
