"""Typeset a mobile group report locally. Pillow is optional until a PNG is requested."""
from __future__ import annotations

from functools import lru_cache
import math
from pathlib import Path
import re
import uuid

from .group import Report

INK = "#2E3037"
MUTED = "#64636A"
RED = "#DD4B2A"
CORAL = "#FF794F"
MINT = "#A6DFCB"
BLUE = "#90CDE8"
GOLD = "#FFDF78"
LILAC = "#CEB8F3"
PAPER = "#FFFEFC"
WHITE = "#FFFFFF"
MARKERS = ("#FFD1BD", "#BCE6F4", "#FFEC9E", "#B9EFDA", "#E4D2F8")
W = 1080
LEFT = 76
RIGHT = W - LEFT
WEEK = "一二三四五六日"


def _printable(text):
    # Avoid empty color-emoji glyphs in ordinary Chinese outline fonts.
    return re.sub(r"[\U00010000-\U0010ffff\u2600-\u27bf\ufe0f]+", "·", str(text))


class _Page:
    def __init__(self, font_path):
        from PIL import Image, ImageDraw, ImageFont

        self.image = Image.new("RGB", (W, 7600), "#F9F7EF")
        self.pen = ImageDraw.Draw(self.image)
        for y in range(8, self.image.height, 21):
            for x in range(10, W, 21):
                if x < 40 or x > W-40 or y < 72:
                    self.pen.ellipse((x, y, x+2, y+2), fill="#D8D6CB")
        self.path = font_path
        self.digits_path = next((x for x in (
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/System/Library/Fonts/Supplemental/Arial Rounded Bold.ttf",
            "C:/Windows/Fonts/arialbd.ttf",
        ) if Path(x).is_file()), None)

        @lru_cache(maxsize=40)
        def font(size, numeric=False):
            file = self.digits_path if numeric and self.digits_path else font_path
            index = 1 if Path(file).name == "STHeiti Medium.ttc" else 0
            return ImageFont.truetype(file, size, index=index, layout_engine=ImageFont.Layout.BASIC)
        self.font = font

    def box(self, x, y, r, b, color=WHITE, *, radius=18, outline=INK, width=3, shadow=None):
        if shadow:
            self.pen.rounded_rectangle((x+6, y+7, r+6, b+7), radius, fill=shadow)
        self.pen.rounded_rectangle((x, y, r, b), radius, fill=color, outline=outline, width=width)

    def line(self, points, color=INK, width=3):
        self.pen.line(points, fill=color, width=width, joint="curve")

    def circle(self, x, y, radius, color, edge=None, width=2):
        self.pen.ellipse((x-radius, y-radius, x+radius, y+radius), fill=color, outline=edge, width=width)

    def text(self, x, y, value, size, color=INK, *, align="l", strong=0, number=False, edge=None):
        self.pen.text((x, y), _printable(value), fill=color, font=self.font(size, number),
                      anchor=align+"m", stroke_width=strong, stroke_fill=edge or color)

    def lines(self, value, size, width, limit):
        """Wrap at grapheme-sized CJK units while keeping Latin words and punctuation together."""
        text = _printable(value)
        font = self.font(size)
        rows = []
        line = ""
        for token in re.findall(r"[a-zA-Z0-9_./+-]{1,15}|.", text):
            if line and font.getlength(line + token) > width:
                if token in "，。！？、；：）”》…」" and len(line) > 1:
                    rows.append(line[:-1].rstrip())
                    line = line[-1]
                else:
                    rows.append(line.rstrip())
                    line = ""
            line = (line + token).lstrip()
        if line:
            rows.append(line)
        if len(rows) > limit:
            end = rows[limit-1].rstrip("，。！？、；： ")
            while end and font.getlength(end+"…") > width:
                end = end[:-1]
            rows = rows[:limit-1] + [end+"…"]
        return rows or [""]

    def star(self, x, y, r, fill=GOLD):
        points = [(x, y-r), (x+r//3, y-r//4), (x+r, y), (x+r//3, y+r//4),
                  (x, y+r), (x-r//3, y+r//4), (x-r, y), (x-r//3, y-r//4)]
        self.pen.polygon(points, fill=fill)
        self.line(points + [points[0]], INK, 2)

    def tape(self, x, y, color=BLUE, skew=5):
        self.pen.polygon([(x-59, y-13+skew), (x+58, y-13-skew), (x+54, y-4-skew),
                          (x+59, y+3-skew), (x+55, y+14-skew), (x-57, y+14+skew),
                          (x-53, y+4+skew), (x-59, y-4+skew)], fill=color)
        for delta in (-38, -15, 8, 31):
            v = y-int(delta*skew/59)
            self.line([(x+delta-6, v+12), (x+delta+6, v-12)], PAPER, 2)

    def frame(self):
        self.box(45, 41, W-21, 7540, "#FFD4C8", outline=None, radius=29)
        self.box(38, 34, W-28, 7530, "#B6E1F0", outline=None, radius=29)
        self.box(30, 27, W-36, 7510, PAPER, radius=28)
        for x in range(60, W-60, 13):
            self.line([(x, 43), (x+6, 43)], "#B1ADA8", 1)
        for x in (47, W-53):
            for y in range(52, 7390, 13):
                self.line([(x, y), (x, y+6)], "#B1ADA8", 1)

    def finish(self, h):
        if h > 7300:
            raise ValueError("report too long")
        # Reuse the rounded lower edges at the measured content height.
        bottom = self.image.crop((0, 7475, W, 7575))
        self.image.paste(bottom, (0, h))
        for x in range(60, W-60, 13):
            self.line([(x, h+19), (x+6, h+19)], "#B1ADA8", 1)
        return self.image.crop((0, 0, W, h+85))

    def heading(self, y, title, tag, color):
        self.pen.polygon([(92, y+5), (89, y+27), (98+self.font(41).getlength(title), y+22),
                          (105+self.font(41).getlength(title), y+1)], fill=color)
        self.text(94, y, title, 41, strong=1)
        end = int(110+self.font(41).getlength(title))
        self.text(end, y+3, tag, 23, MUTED)
        start = int(end + self.font(23).getlength(tag) + 24)
        for x in range(start, RIGHT-9, 16):
            self.line([(x, y+1), (x+8, y+1)], "#ABA6A1", 2)

    def hero(self, report):
        group = self.lines(report.group, 28, 390, 1)[0]
        self.box(LEFT, 80, 249, 132, CORAL, radius=13, shadow="#FBE0D5")
        self.text(162, 105, "群聊日报" if report.period == "今日" else "七日群报", 30,
                  WHITE, strong=1, align="m")
        self.text(271, 107, group, 28, strong=1)
        stamp = report.now.strftime("%Y.%m.%d") + "  周" + WEEK[report.now.weekday()]
        self.box(708, 77, RIGHT, 138, "#FFF1A8", radius=5, width=2, shadow="#E7E1CB")
        self.text(856, 108, stamp, 28, align="m", strong=1)
        self.tape(861, 75, MINT)
        headline = report.headline or ("今天，群里聊了什么？" if report.period == "今日" else "一周聊天回顾")
        lines = self.lines(headline, 59, 835, 2)
        if len(lines) > 1:
            candidates = [i for i in range(1, len(headline)) if headline[i] not in "，。？！、）”"
                          and max(self.font(59).getlength(s) for s in (headline[:i], headline[i:])) <= 835]
            if candidates:
                split = min(candidates, key=lambda i: abs(2*i-len(headline)) - 5*(headline[i-1] in "，。？！、 "))
                lines = [headline[:split].rstrip(), headline[split:].lstrip()]
        y = 222
        for row in lines:
            half = min(430, self.font(59).getlength(row)//2+8)
            self.pen.polygon([(540-half, y+14), (540+half+4, y+7), (540+half, y+32),
                              (538-half, y+36)], fill="#FFE788")
            self.text(542, y+3, row, 59, INK, align="m", strong=4)
            self.text(540, y, row, 59, CORAL, align="m", strong=3, edge=INK)
            self.text(540, y, row, 59, CORAL, align="m", strong=1)
            y += 78
        self.star(95, 195, 22)
        self.star(987, y-67, 15, MINT)
        self.star(968, y-98, 9)
        return y + 4

    def icon(self, x, y, index):
        if index == 0:
            self.box(x-21, y-16, x+21, y+13, WHITE, radius=9)
            self.pen.polygon([(x-13, y+10), (x-13, y+22), (x-2, y+11)], WHITE)
            self.line([(x-13, y+13), (x-13, y+22), (x-2, y+13)])
            for k in (-10, 0, 10):
                self.circle(x+k, y-2, 2, INK)
        elif index == 1:
            for dx, dy in ((10, 0), (-9, 4)):
                self.circle(x+dx, y-9+dy, 9, WHITE, INK, 3)
                self.box(x+dx-13, y+1+dy, x+dx+13, y+16+dy, WHITE, radius=7)
        elif index == 2:
            self.circle(x, y, 20, WHITE, INK, 3)
            self.pen.arc((x-12, y-9, x+12, y+11), 20, 160, INK, 3)
            for k in (-7, 7):
                self.circle(x+k, y-5, 2, INK)
        else:
            self.box(x-16, y-21, x+16, y+21, WHITE, radius=5)
            for k in (-8, 0, 8):
                self.line([(x-8, y+k), (x+(3 if k == 8 else 8), y+k)], INK, 2)

    def metrics(self, report, y):
        s = report.stats
        for i, (key, value) in enumerate(zip(("消息总数", "参与人数", "表情包", "文字字数"),
                                              (s.total, s.people, s.stickers, s.characters))):
            x, top = LEFT + (i % 2)*302, y + (i//2)*147
            self.box(x, top, x+284, top+130, shadow="#EAE6DE")
            self.circle(x+52, top+64, 32, MARKERS[i])
            self.icon(x+52, top+64, i)
            num = str(value)
            self.text(x+177, top+47, num, min(46, 245//len(num)), align="m", number=True)
            self.text(x+177, top+96, key, 26, MUTED, align="m")
        self.box(684, y, RIGHT, y+277, "#FFF3AF", shadow="#FFCBAF")
        for k in range(8):
            a = math.pi * k / 4
            self.line([(844+int(math.cos(a)*36), y+61+int(math.sin(a)*36)),
                       (844+int(math.cos(a)*46), y+61+int(math.sin(a)*46))], INK)
        self.circle(844, y+61, 28, GOLD, INK, 3)
        self.pen.arc((829, y+49, 859, y+75), 20, 160, INK, 3)
        for k in (-9, 9):
            self.circle(844+k, y+56, 3, INK)
        self.star(753, y+77, 12, WHITE)
        self.star(929, y+47, 14, WHITE)
        title = "聊天高峰" if len(report.peak_hours) == 1 else f"{len(report.peak_hours)} 个时段并列高峰"
        self.text(844, y+133, title, 28, align="m", strong=1)
        self.text(844, y+186, report.peak_time, 36, align="m", number=True)
        detail = "这个时段有" if len(report.peak_hours) == 1 else "最早一段有"
        self.text(844, y+237, f"{detail} {s.hours[report.peak]} 条", 25, MUTED, align="m")
        return y + 309

    def chart(self, report, y):
        self.box(LEFT, y, RIGHT, y+314, shadow="#ECE7DF")
        self.line([(110,y+60),(122,y+45),(134,y+53),(151,y+32)], RED, 4)
        self.line([(138,y+32),(151,y+32),(151,y+45)], RED, 4)
        self.text(170, y+47, "24 小时活跃轨迹", 31, strong=1)
        self.text(972, y+48, "北京时间  /  按小时统计" if report.period == "今日" else "近七天同一时段合计", 23, MUTED, align="r")
        bottom = y+254
        peak = report.stats.hours[report.peak]
        for k in (0, 1, 2, 3):
            self.line([(109, bottom-k*47), (971, bottom-k*47)], "#CCD5D8" if not k else "#EBEEED", 2)
        for i, count in enumerate(report.stats.hours):
            x = 126 + 36*i
            h = max(6, int(140 * count / max(1, peak)))
            if count:
                color = CORAL if i in report.peak_hours else (BLUE if i < 12 else MINT)
                self.box(x-12, bottom-h, x+12, bottom-1, color, outline=None, radius=5)
                if h >= 8:
                    self.pen.rectangle((x-12, bottom-4, x+12, bottom-1), color)
                if i == report.peak or (count < 100 and max(1, peak//7) <= count and i % 2 == 0 and abs(i-report.peak) > 1):
                    self.text(x, bottom-h-17, count, 19 if count < 100 else 16,
                              RED if i in report.peak_hours else INK, align="m", number=True)
            if i % 2 == 0:
                self.text(x, bottom+27, f"{i:02d}", 22, MUTED, align="m")
        return y + 380

    def topics(self, report, y):
        if not report.topics:
            return y
        self.heading(y, "今天聊了什么" if report.period == "今日" else "这周聊了什么",
                     f"{len(report.topics)} 个话题", MARKERS[0])
        y += 61
        items = [(t, self.lines(t.body, 32, 800, 5)) for t in report.topics]
        end = y + sum(158+len(rows)*49 for t, rows in items) + 12
        self.box(LEFT, y, RIGHT, end, "#FFFFFD", outline="#C8CDC9", width=2,
                 shadow="#ECE9E2", radius=10)
        self.line([(151, y+2), (151, end-2)], "#FFD3CB", 2)
        self.tape(842, y, "#B9E4F2", -4)
        for i, (topic, body) in enumerate(items):
            middle = y+63
            self.circle(113, middle, 22, MARKERS[i], INK)
            self.text(113, middle-1, f"{i+1:02}", 20, align="m", number=True)
            title = self.lines(topic.title, 37, 799, 1)[0]
            end_x = int(188 + self.font(37).getlength(title))
            self.pen.polygon([(173, middle+4), (end_x, middle), (end_x-4, middle+23),
                              (175, middle+25)], fill=MARKERS[i])
            self.text(179, middle, title, 37, strong=1)
            participants = self.lines("、".join(topic.participants), 25, 682, 1)[0]
            self.text(180, middle+54, "参与者", 25, MUTED, strong=1)
            self.text(277, middle+54, participants, 25, MUTED)
            for j, line in enumerate(body):
                ly = middle + 105 + j*49
                self.line([(159, ly+24), (RIGHT-4, ly+24)], "#D4E5E8", 2)
                self.text(180, ly, line, 32)
            y += 158 + len(body)*49
        return end + 76

    def quotes(self, report, y):
        if not report.quotes:
            return y
        self.heading(y, "原话回放", "群友原话  /  AI 短评", MARKERS[1])
        y += 72
        for i, quote in enumerate(report.quotes):
            right = i % 2 == 0
            cx = 960 if right else 116
            self.circle(cx+3, y+43, 40, "#DCDAD4")
            self.circle(cx, y+39, 40, WHITE, INK, 2)
            self.circle(cx, y+39, 33, MARKERS[(i+2) % 5])
            self.text(cx, y+38, quote.author[0], 32, align="m", strong=1)
            name = f"{quote.author}    {quote.time}"
            self.text(888 if right else 191, y+9, name, 26, MUTED, align="r" if right else "l")
            lines = self.lines(quote.text, 34, 698, 4)
            w = max(180, math.ceil(max(self.font(34).getlength(line) for line in lines)) + 56)
            x = 895-w if right else 184
            bottom = y + 72 + 47*len(lines)
            color = "#FFF4B8" if right else "#F2FAFC"
            self.box(x, y+38, x+w, bottom, color, shadow="#FDD4C7" if right else "#BCE5ED")
            tip = x+w if right else x
            sign = 1 if right else -1
            arrow = [(tip-2*sign, y+53), (tip+14*sign, y+66), (tip-2*sign, y+80)]
            self.pen.polygon(arrow, fill=color)
            self.line(arrow)
            for j, row in enumerate(lines):
                self.text(x+27, y+78+j*47, row, 34, strong=1)
            notes = self.lines(quote.note, 28, 656, 3)
            top = bottom+23
            y = top+31+len(notes)*40
            self.box(138, top, 941, y, "#F2EAFB" if right else "#FFF5DE",
                     radius=10, outline=None)
            self.star(172, top+35, 13, GOLD)
            self.text(197, top+35, "AI", 24, RED, number=True)
            for j, note in enumerate(notes):
                self.text(246, top+35+40*j, note, 28)
            y += 57
        return y + 18

    def closing(self, report, y):
        self.heading(y, "聊天成分", "按消息类型统计", MARKERS[3])
        y += 60
        lines = self.lines(report.closing, 32, 763, 4) if report.closing else []
        bottom = y + 244 + (len(lines)*46+66 if lines else 0)
        self.box(LEFT, y, RIGHT, bottom, "#FFF9DB", shadow="#F5D5C5")
        self.tape(221, y+1, "#BDE4DC", 3)
        colors = [CORAL, BLUE, MINT, LILAC]
        x = 118
        cumulative = 0
        for n, color in zip(report.stats.formats, colors):
            if n:
                cumulative += n
                right = 118 + round(844*cumulative/report.stats.total)
                if right > x:
                    self.pen.rectangle((x, y+43, right-1, y+77), color)
                x = right
        self.pen.rectangle((117, y+42, 962, y+78), outline=INK, width=2)
        for i,(name, n, color) in enumerate(zip(("文字", "分享", "多媒体", "表情包"), report.stats.formats, colors)):
            x = 128+(i%2)*437
            ly = y+124+(i//2)*59
            self.circle(x, ly, 11, color, INK)
            self.text(x+28, ly, name, 29, strong=1)
            self.text(x+237, ly, f"{n} 条", 28, align="r")
            pct = 100*n/report.stats.total
            self.text(x+377, ly, f"{pct:.1f}%", 26, MUTED, align="r", number=True)
        if lines:
            self.box(110, y+235, 971, bottom-32, WHITE, radius=16, width=2)
            self.text(132, y+289, "“", 73, RED, number=True)
            for j, row in enumerate(lines):
                self.text(185, y+277+46*j, row, 32)
        return bottom + 60

    def draw(self, report: Report):
        self.frame()
        y = self.metrics(report, self.hero(report))
        y = self.chart(report, y)
        y = self.topics(report, y)
        y = self.quotes(report, y)
        y = self.closing(report, y)
        if report.topics:
            info = f"话题取自 {report.sampled} 条文字与分享   ·   AI 整理"
        else:
            info = "本次仅展示群聊统计"
        self.text(LEFT+6, y, info, 23, MUTED)
        self.text(RIGHT-6, y, "统计至 " + report.now.strftime("%m.%d  %H:%M"), 23, MUTED, align="r")
        return self.finish(y+29)


def render_group_report(report: Report, directory: Path, font_path: str | None) -> Path:
    if not font_path or report.stats.total < 1:
        raise ValueError("report requires data and a CJK font")
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"gr_{uuid.uuid4().hex}.png"
    canvas = _Page(font_path).draw(report)
    try:
        with path.open("xb") as stream:
            canvas.save(stream, format="PNG")
    except FileExistsError:
        raise
    except Exception:
        path.unlink(missing_ok=True)
        raise
    finally:
        canvas.close()
    return path
