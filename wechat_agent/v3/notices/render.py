"""Typeset complete, source-bound notices for phone screens."""

from __future__ import annotations

from io import BytesIO

from ..contracts import Rejected
from ..reporting.render import typeface, wrap_lines
from .source import UPDATED

PALETTES = {
    "jade": ("#0D4743", "#0E655D", "#DBE9DE", "#D2F29A"),
    "ink": ("#213B65", "#355791", "#DCE6F3", "#FFD382"),
}
PAPER = "#FAF9F3"
INK = "#202925"
MUTED = "#50605F"
RUST = "#AE3E21"
WIDTH = 1080


def layout(article, font):
    article.validate()
    title_size = 72 if len(article.title) <= 26 else 56
    title = wrap_lines(article.title, 906, font(title_size).getlength)
    header = 189 + len(title) * (title_size + 22)
    groups = []
    size = 44 if len(article.body) <= 156 else 39
    cursor = header + 28
    for part in article.paragraphs():
        lines = wrap_lines(part, 812, font(size).getlength)
        height = 52 + len(lines) * (size + 24)
        groups.append((cursor, lines, bool(UPDATED.search(part)), height))
        cursor += height
    source = wrap_lines(article.host, 780, font(34).getlength)
    total = cursor + 138 + len(source) * 47
    if total > 2440:
        raise Rejected("notice_length")
    return title_size, title, header, size, groups, source, total


def draw(article, palette):
    from PIL import Image, ImageDraw

    font = typeface()
    title_size, title, header, size, groups, source, total = layout(article, font)
    backdrop, accent, pale, light = PALETTES[palette]
    image = Image.new("RGB", (WIDTH, total), PAPER)
    g = ImageDraw.Draw(image)

    def text(x, y, value, pt, color=INK, stroke=0, *, right=False):
        face = font(pt)
        anchor = "rm" if right else "lm"
        box = g.textbbox((x, y), value, font=face, anchor=anchor, stroke_width=stroke)
        if box[0] < 0 or box[2] > WIDTH or box[1] < 0 or box[3] > total:
            raise Rejected("notice_length")
        g.text((x, y), value, font=face, anchor=anchor, fill=color, stroke_width=stroke)

    # Paper fold and issue line, followed by the unedited source title.
    g.rectangle((0, 0, WIDTH, header), fill=backdrop)
    g.polygon([(WIDTH - 98, 0), (WIDTH, 0), (WIDTH, 98)], fill=PAPER)
    g.polygon([(WIDTH - 98, 0), (WIDTH - 98, 98), (WIDTH, 98)], fill=light)
    g.rounded_rectangle((72, 54, 126, 108), radius=11, fill=light)
    for y, w in [(68, 26), (79, 26), (90, 17)]:
        g.line((86, y, 86 + w, y), fill=backdrop, width=4)
    text(150, 82, "公告摘录", 34, light, 1)
    text(935, 82, "含更正或变动" if any(row[2] for row in groups) else "原文整理", 29, pale, right=True)
    g.line((74, 137, 1006, 137), fill=accent, width=3)
    for i, line in enumerate(title):
        text(73, 169 + title_size // 2 + i * (title_size + 22), line, title_size, PAPER, 1)

    for i, (y, lines, updated, height) in enumerate(groups):
        tone = RUST if updated else accent
        if updated:
            g.rounded_rectangle((43, y + 4, 1037, y + height - 4), radius=20, fill="#F9E6D7")
        elif i and not groups[i - 1][2]:
            g.line((75, y, 1005, y), fill=pale, width=3)
        baseline = y + 26 + (size + 24) // 2
        text(80, baseline, f"{i + 1:02}", 31, tone, 1)
        for j, line in enumerate(lines):
            text(171, baseline + j * (size + 24), line, size, RUST if updated else INK, 1 if updated else 0)
    y = groups[-1][0] + groups[-1][3] + 32
    g.line((74, y, 1006, y), fill=backdrop, width=4)
    text(75, y + 58, "来源", 30, MUTED, 1)
    for i, line in enumerate(source):
        text(171, y + 58 + i * 47, line, 34, accent, 1)
    g.rectangle((0, total - 16, WIDTH, total), fill=accent)
    buf = BytesIO()
    image.save(buf, "PNG")
    return buf.getvalue()
