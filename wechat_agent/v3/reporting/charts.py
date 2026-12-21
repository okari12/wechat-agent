"""A closed renderer for request-grounded values or the output of a bounded computation."""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from decimal import Decimal
from io import BytesIO

from ..contracts import Rejected
from ..persistence.runtime import check_lease, inputs
from .render import typeface, wrap_lines
from .reports import clean

_NUMBER = r"[+-]?[0-9]{1,10}(?:\.[0-9]{1,6})?"


@dataclass(frozen=True)
class Series:
    kind: str
    title: str
    unit: str
    points: tuple[tuple[str, str], ...]

    def table(self):
        return "\n".join([self.title, *(f"{k}  {v}{self.unit}" for k, v in self.points)])


def _label(value, limit):
    if (not isinstance(value, str) or not 1 <= len(value) <= limit or not value.isprintable()
            or not value.strip() or clean(value, limit) != value or not all(ord(c) <= 0xffff for c in value)):
        raise Rejected("chart_data")
    return value


def _normalized(text):
    return unicodedata.normalize("NFKC", text).replace("−", "-")


def validate(source, args):
    kind, values = args.get("kind"), args.get("points")
    if (set(args) - {"action", "kind", "points", "title", "unit"} or kind not in ("bar", "line")
            or not isinstance(values, list) or not 2 <= len(values) <= 12):
        raise Rejected("chart_data")
    title = _label(args["title"], 48) if "title" in args else ""
    unit = _label(args["unit"], 8) if args.get("unit") != "" and "unit" in args else ""
    if title not in source or unit not in source or any(ch.isdigit() for ch in unit):
        raise Rejected("chart_data")
    text, points, used, start = _normalized(source), [], set(), 0
    remaining, suffixes = [], set()
    for item in values:
        if not isinstance(item, list) or len(item) != 2:
            raise Rejected("chart_data")
        label = _label(item[0], 36)
        key, value = _normalized(label), item[1]
        if key in used or type(value) not in (int, float, str) or not re.fullmatch(_NUMBER, str(value)):
            raise Rejected("chart_data")
        used.add(key)
        # No skipped minus sign, prefix match, thousands group or reassignment across columns.
        pattern = (r"(?<![A-Za-z0-9])" + re.escape(key)
                   + (r"(?![0-9])" if key[-1].isdigit() else "")
                   + r"\s*(?:(?:[:=、]|是|为|有|共|约|达到|占|得分|数量)\s*){0,2}"
                   + r"(" + _NUMBER + r")(?![0-9]|[.,][0-9]|[eE][+-]?[0-9])")
        match = re.compile(pattern).search(text, start)
        if not match or Decimal(match[1]) != Decimal(str(value)):
            raise Rejected("chart_data")
        suffix = text[match.end():].lstrip()
        if re.match(r"(?:[-~–—至到]\s*[0-9])", suffix):
            raise Rejected("chart_data")
        token = re.match(r"(%|[^\W\d_]{1,8})(?=[\s,;。.!?、]|$)", suffix)
        if token:
            suffixes.add(token[1])
        remaining.append(text[start:match.start()])
        start = match.end()
        points.append((label, match[1]))
    remaining.append(text[start:])
    if len(suffixes) > 1 or unit and suffixes and _normalized(unit) not in suffixes:
        raise Rejected("chart_data")
    if suffixes and not unit:
        unit = _label(next(iter(suffixes)), 8)
    other = " ".join(remaining)
    if title:
        other = other.replace(_normalized(title), "", 1)
    if re.search(r"[0-9]", other):
        raise Rejected("chart_data")
    return Series(kind, title or ("数据对比" if kind == "bar" else "变化趋势"), unit, tuple(points))


def prepare(turn, run, args):
    with turn.store.read() as db:
        check_lease(db, run, turn.clock())
        return validate(inputs(db, run)[-1]["body"], args)


def attribution(computed_inputs=None):
    if computed_inputs is None:
        return "数据来源  /  本次消息"
    source = "数据来源  /  本轮计算"
    return f"{source}  ·  输入含 {computed_inputs} 组资料" if computed_inputs else source


def draw(data, *, computed_inputs=None):
    """Labels always appear in full in the keyed table below the line plot."""
    from PIL import Image, ImageDraw

    font = typeface()
    ink, accent, neg = "#183833", "#087D70", "#BB4B32"
    muted, grid, paper = "#48635F", "#D4E2DC", "#FBFCF8"
    bars = data.kind == "bar"
    values = [Decimal(v) for _, v in data.points]
    low, high = min(0, *values), max(0, *values)
    extent = high-low or 1
    title = wrap_lines(data.title, 935, font(54).getlength)
    value_width = max(font(33).getlength(v+data.unit) for _, v in data.points)
    label_width = int(818-value_width)
    if label_width < 200:
        raise ValueError("chart_too_wide")
    labels = [wrap_lines(k, label_width, font(31).getlength) for k, _ in data.points]
    header = 183 + 76*len(title)
    row_heights = [len(lines)*46 + (85 if bars else 52) for lines in labels]
    height = header + (0 if bars else 490) + sum(row_heights) + 108
    with Image.new("RGB", (1080, height), paper) as canvas:
        g = ImageDraw.Draw(canvas)

        def write(x, y, text, size, color=ink, anchor="lt", strong=False):
            g.text((x, y), text, font=font(size), anchor=anchor, fill=color, stroke_width=int(strong))

        g.rectangle((0, 0, 1080, 13), fill=accent)
        write(70, 65, "条形图" if bars else "折线图", 28, accent, strong=True)
        write(1008, 65, f"{len(values):02d} 项", 27, muted, "rt")
        for i, line in enumerate(title):
            write(68, 129+i*76, line, 54, strong=True)
        y = header
        if not bars:
            g.rounded_rectangle((51, y-20, 1028, y+419), 26, fill="#EDF5EF")
            x0, x1, bottom = 136, 944, y+313
            coords = [(x0+round(i*(x1-x0)/(len(values)-1)),
                       bottom-round((v-low)*263/extent)) for i, v in enumerate(values)]
            for h in range(5):
                gy = bottom - round(h*263/4)
                g.line((x0-32, gy, x1+32, gy), grid, 2)
            zero = bottom-round(-low*263/extent)
            g.line((x0-32, zero, x1+32, zero), "#93ADA1", 3)
            write(80, zero, "0", 20, muted, "mm")
            g.line(coords, accent, 7, joint="curve")
            spacing = (x1-x0) / (len(values)-1)
            room = min(170, spacing-16)
            by_name = all(font(24).getlength(k) <= room for k, _ in data.points)
            numbered = all(font(24).getlength(v) <= room for _, v in data.points)
            for i, (x, v) in enumerate(coords):
                g.ellipse((x-12, v-12, x+12, v+12), accent if values[i] >= 0 else neg, paper, 4)
                if numbered:
                    write(x, v-32, data.points[i][1], 24, ink, "mm", True)
                write(x, y+364, data.points[i][0] if by_name else f"{i+1:02d}", 24, muted, "mm")
            y += 490
        for i, ((_, number), lines, size) in enumerate(zip(data.points, labels, row_heights)):
            color = neg if values[i] < 0 else accent
            g.line((68, y-18, 1012, y-18), grid, 2)
            write(70, y+13, f"{i+1:02d}", 25, muted)
            for j, line in enumerate(lines):
                write(144, y+10+46*j, line, 31)
            write(1010, y+9, number+data.unit, 33, color, "rt", True)
            if bars:
                h = y+size-56
                zero = 144+round(-low*866/extent)
                end = 144+round((values[i]-low)*866/extent)
                g.rounded_rectangle((144, h-9, 1010, h+9), 9, fill="#E5ECE5")
                if end != zero:
                    g.rounded_rectangle((min(zero, end), h-9, max(zero, end), h+9),
                                        min(9, abs(end-zero)//2), fill=color)
                g.line((zero, h-14, zero, h+14), ink, 3)
            y += size
        g.line((68, y-18, 1012, y-18), grid, 2)
        write(70, y+22, attribution(computed_inputs), 25, muted)
        out = BytesIO()
        canvas.save(out, "PNG")
        return out.getvalue()
