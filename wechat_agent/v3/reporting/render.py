"""Local, deterministic PNG typesetting from the same verified report as the text view."""
from __future__ import annotations

import re
from functools import lru_cache
from io import BytesIO
from pathlib import Path

from .reports import (
    coverage_text,
    heading,
    no_topics,
    topic_members,
    topic_time,
    topic_title,
)

FONTS = (
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "/System/Library/Fonts/PingFang.ttc",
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


def typeface(font_path=None, *, candidates=None):
    from PIL import ImageFont

    choices = FONTS if candidates is None else candidates
    paths = [font_path] if font_path else [p for p in choices if Path(p).is_file()]
    if not paths:
        raise OSError("missing_font")

    @lru_cache(maxsize=64)
    def font(size):
        while paths:
            path = paths[0]
            index = int(Path(path).name == "STHeiti Medium.ttc")
            try:
                return ImageFont.truetype(str(path), size, index=index, layout_engine=ImageFont.Layout.BASIC)
            except OSError:
                if font_path:
                    raise
                paths.pop(0)
        raise OSError("missing_font")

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
    height += 84 if sections else 116
    if quotes:
        height += 88
    if height > 7200:
        raise ValueError("report_too_long")
    paper, ink, muted, brand, light = (
        ("#F7F3E9", "#172F31", "#45605D", "#B4442C", "#D9E9DF") if theme == "paper"
        else ("#E9EFF6", "#182838", "#405366", "#285291", "#D1DFF2")
    )
    shades = (("#FFE4A5", "#C3E8DA", "#FFD0BD", "#D9E8FA") if theme == "paper" else
              ("#D5E4FD", "#CAE7E3", "#DDE2F9", "#D7E7EF"))
    border = "#BCD0C8" if theme == "paper" else "#C1CEDF"
    accent = "#E5754A" if theme == "paper" else "#426EB6"
    with Image.new("RGB", (1080, height), paper) as canvas:
        draw = ImageDraw.Draw(canvas)

        def text(x, y, value, size=32, color=ink, bold=False):
            draw.text((x, y), str(value), font=font(size), fill=color, anchor="lt", stroke_width=int(bold))

        def fit(value, size, width):
            while font(size).getlength(str(value)) > width and size > 10:
                size -= 1
            return size

        def marker(x, y, width, fill):
            draw.polygon([(x - 1, y + 3), (x + width, y), (x + width - 3, y + 15), (x - 4, y + 16)], fill)

        draw.rounded_rectangle((28, 30, 1052, height - 30), 28, fill="#FFFFFF", outline=border, width=2)
        title, period = heading(report)
        marker(68, 112, font(64).getlength(title) + 9, shades[0])
        text(66, 66, title, 64, bold=True)
        text(66, 166, period, fit(period, 31, 940), muted)
        badge = f"{len(sections)} 个话题" if sections else "聊天统计"
        draw.rounded_rectangle((805, 71, 1014, 133), 14, fill=shades[1])
        text(910 - font(28).getlength(badge) / 2, 88, badge, 28, ink, True)
        for i, (name, number) in enumerate((("消息总数", report["total"]), ("发言人数", report["people"]),
                                            ("文字字数", report["characters"]))):
            x = 66 + 321 * i
            draw.rounded_rectangle((x, 240, x + 302, 395), 18, fill=shades[(2, 1, 0)[i]])
            text(x + 24, 262, name, 27, ink)
            text(x + 24, 318, number, fit(number, 49, 250), ink, True)

        draw.rounded_rectangle((66, 426, 1014, 717), 18, outline=border, width=2)
        text(93, 456, "每小时活跃度", 31, bold=True)
        peak = max(report["hours"])
        peaks = [i for i, n in enumerate(report["hours"]) if n == peak]
        if peak:
            label = f"最高每小时 {peak} 条"
            if len(peaks) == 1:
                label = f"最活跃  {peaks[0]:02}:00–{peaks[0] + 1:02}:00  ·  {peak} 条"
            size = fit(label, 26, 606)
            text(987 - font(size).getlength(label), 460, label, size, muted)
        for grid in (550, 600, 650):
            draw.line((92, grid, 989, grid), fill=border, width=1)
        for hour, count in enumerate(report["hours"]):
            x = 114 + hour * 37
            if count:
                high = 650 - max(6, int(100 * count / peak))
                bar = accent if count == peak else ("#6BA895" if theme == "paper" else "#7EA3C3")
                draw.rounded_rectangle((x - 13, high, x + 13, 650), 3, fill=bar)
                size = fit(count, 20, 34)
                if font(size).getlength(str(count)) <= 34:
                    text(x - font(size).getlength(str(count)) / 2, high - size - 6, count, size, ink)
            if hour % 2 == 0:
                text(x - 12, 668, f"{hour:02d}", 22, muted)
        for i, (key, label) in enumerate((("text", "文字"), ("shares", "分享"), ("media", "媒体"),
                                          ("stickers", "表情"))):
            x = 66 + i * 241
            draw.rounded_rectangle((x, 745, x + 225, 809), 12, fill=shades[(1, 3, 0, 2)[i]])
            value = f"{label}  {report['formats'][key]}"
            size = fit(value, 26, 208)
            text(x + (225 - font(size).getlength(value)) / 2, 763, value, size, ink)

        y = 863
        if sections:
            marker(67, y + 26, 157, shades[1])
            text(66, y, "话题回顾", 38, ink, True)
            y += 84
        else:
            text(66, y, no_topics(report), 32, muted)
            y += 116
        for i, (title_lines, body, dates, members) in enumerate(sections, 1):
            bottom = y + 64 + len(title_lines) * 54 + len(members) * 40 + len(body) * 47
            draw.rounded_rectangle((66, y, 1014, bottom), 16, outline=border, width=2)
            y += 32
            draw.rounded_rectangle((90, y - 4, 143, y + 39), 10, fill=shades[(i - 1) % len(shades)])
            text(100, y + 5, f"{i:02d}", 27, ink, True)
            text(990 - font(25).getlength(dates), y + 7, dates, 25, muted)
            for line in title_lines:
                text(157, y, line, 38, bold=True)
                y += 54
            for line in members:
                text(100, y, line, 26, muted)
                y += 40
            y += 11
            for line in body:
                if theme == "paper":
                    draw.line((96, y + 39, 980, y + 39), fill="#E1EEE9", width=1)
                text(100, y, line)
                y += 47
            y += 48
        if quotes:
            marker(67, y + 26, 157, shades[2])
            text(66, y, "原话回放", 38, ink, True)
            y += 88
        for i, (lines, quote) in enumerate(quotes):
            fill = light if i % 2 == 0 else paper
            draw.rounded_rectangle((66, y, 1013, y + 115 + len(lines) * 50), 18, fill=fill)
            draw.rounded_rectangle((82, y + 24, 87, y + 51), 3, fill=brand)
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
