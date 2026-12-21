"""Rasterize a small vector scene at double resolution, then typeset the exact supplied copy."""

from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO
from math import cos, pi, sin

from ..reporting.render import typeface, wrap_lines

INK = "#34283B"
CREAM = "#FFF9EB"
WHITE = "#FFFFFF"
SCALE = 2
WIDTH = 1080


@dataclass(frozen=True)
class Palette:
    paper: str
    sky: str
    deep: str
    light: str
    accent: str
    shadow: str


PALETTE = {
    "peach": Palette("#FFE8D4", "#FFBA94", "#AC4942", "#FFDF9B", "#F26751", "#E3A98D"),
    "mint": Palette("#E6F8EA", "#A8E1CA", "#22655F", "#FFF0AB", "#FF7751", "#A9CCC2"),
    "blueberry": Palette("#E8EEFF", "#9EBFF4", "#414381", "#FFE992", "#8C77ED", "#BFC4E5"),
    "lemon": Palette("#FFF5CC", "#FFDD77", "#805735", "#FFFAD2", "#EF805F", "#E5BD77"),
    "rose": Palette("#FFE8EF", "#FFB5C9", "#97365A", "#FFF0AC", "#B56ADC", "#E5A1B3"),
}


def point(x):
    return round(x * SCALE)


class Paper:
    def __init__(self, palette):
        from PIL import Image, ImageDraw

        self.p = PALETTE[palette]
        self.image = Image.new("RGB", (point(WIDTH), point(WIDTH)), self.p.paper)
        self.draw = ImageDraw.Draw(self.image)
        self.font = typeface()

    def line(self, points, color=INK, w=8):
        pts = [(point(x), point(y)) for x, y in points]
        self.draw.line(pts, color, width=point(w), joint="curve")
        for x, y in (points[0], points[-1]):
            self.oval(x, y, w / 2, w / 2, color, None)

    def path(self, segments, fill=None, stroke=INK, w=8):
        """Segments accept an end point or one/two control points followed by the end."""
        pts = [segments[0]]
        for s in segments[1:]:
            if len(s) == 2:
                pts.append(s)
                continue
            x, y = pts[-1]
            for j in range(1, 25):
                t = j / 24
                u = 1 - t
                if len(s) == 4:
                    cx, cy, ex, ey = s
                    pts.append(
                        (u * u * x + 2 * u * t * cx + t * t * ex, u * u * y + 2 * u * t * cy + t * t * ey)
                    )
                else:
                    a, b, c, d, ex, ey = s
                    pts.append(
                        (
                            u**3 * x + 3 * t * u * u * a + 3 * u * t * t * c + t**3 * ex,
                            u**3 * y + 3 * t * u * u * b + 3 * u * t * t * d + t**3 * ey,
                        )
                    )
        if fill:
            self.draw.polygon([(point(a), point(b)) for a, b in pts], fill)
        if stroke:
            self.line(pts + [pts[0]] if fill and pts[-1] != pts[0] else pts, stroke, w)

    def oval(self, x, y, rx, ry, fill, stroke=INK, w=8):
        self.draw.ellipse(
            tuple(map(point, (x - rx, y - ry, x + rx, y + ry))), fill=fill, outline=stroke, width=point(w)
        )

    def rect(self, box, radius, fill, stroke=INK, w=8):
        self.draw.rounded_rectangle(tuple(map(point, box)), point(radius), fill, stroke, point(w))

    def star(self, x, y, r, fill=None):
        points = []
        for i in range(8):
            scale = r if i % 2 == 0 else r * 0.36
            points.append((x + cos(i * pi / 4) * scale, y + sin(i * pi / 4) * scale * 1.18))
        self.path(points, fill or self.p.light, INK, 5)

    def heart(self, x, y, r, color=None):
        self.path(
            [
                (x, y - r * 0.44),
                (x - r * 0.75, y - r * 1.6, x - r * 1.72, y - 0.15 * r, x, y + r * 0.95),
                (x + 1.72 * r, y - 0.15 * r, x + 0.75 * r, y - 1.6 * r, x, y - 0.44 * r),
            ],
            color or "#FF787D",
            INK,
            6,
        )

    def label(self, s, center, size, fill, edge, w=0):
        if not s:
            return
        font = self.font(point(size))
        left, top, right, bottom = self.draw.textbbox((0, 0), s, font=font)
        self.draw.text(
            (point(center[0]) - (left + right) // 2, point(center[1]) - (top + bottom) // 2),
            s,
            fill,
            font=font,
            stroke_width=point(w),
            stroke_fill=edge,
        )

    def heading(self, text, *, bottom=False):
        if not text:
            return
        cap = 832 if bottom else 862
        for size in range(89 if bottom else 100, 39, -2):
            measured = self.font(point(size)).getlength(text) / SCALE
            if measured <= cap:
                lines = [text]
                break
        else:
            size = 50
            lines = wrap_lines(text, point(cap), self.font(point(size)).getlength)
            if len(lines) > 2 or not lines:
                raise ValueError("caption_overflow")
        cy = 945 if bottom else 127
        width = max(self.font(point(size)).getlength(line) / SCALE for line in lines)
        if bottom:
            a, b = 540 - width / 2 - 55, 540 + width / 2 + 55
            self.rect((a + 8, cy - 63, b + 8, cy + 79), 36, INK)
            self.rect((a, cy - 72, b, cy + 70), 36, self.p.light, INK, 7)
        for i, s in enumerate(lines):
            y = cy + (i - (len(lines) - 1) / 2) * (size + 9)
            if not bottom:
                self.label(s, (545, y + 7), size, self.p.deep, self.p.deep, 11)
                self.label(s, (540, y), size, CREAM, INK, 9)
                self.label(s, (540, y), size, CREAM, CREAM, 2)
            else:
                self.label(s, (540, y), size, INK, INK, 2)

    def raster(self):
        from PIL import Image

        buf = BytesIO()
        self.image.resize((WIDTH, WIDTH), Image.Resampling.LANCZOS).save(buf, format="PNG")
        return buf.getvalue()
