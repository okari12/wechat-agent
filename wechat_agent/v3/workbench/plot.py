"""Render a checked series from the interpreter's returned value, never from a second set of model labels."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal

from ..context.excerpts import clean
from ..contracts import Rejected, digest, encode
from ..media import vision
from ..policy.egress import public_text, unquoted
from ..reporting import charts
from ..web import screening as share_review
from ..workspace import derived

_PLOT = re.compile(
    r"柱状图|条形图|折线图|对比图|统计图|出图|图表|可视化|(?:数值|趋势|总价|数据|销量|计算结果).{0,8}(?:画图|做成图|绘图)"
)
_NO_PLOT = re.compile(
    r"(?:别|不用|无需|不要|禁止|不许|不能|不必|不想|仅看|不发).{0,12}(?:图|绘制|画|可视化)|纯文字|只要文字|示例|举例|翻译|假设"
)
PLOT = {
    "type": "object",
    "description": "需要出图时填写。代码须返回 2–12 个 [标签,数值] 对，图片需预览核对。",
    "additionalProperties": False,
    "required": ["kind", "title"],
    "properties": {
        "kind": {"type": "string", "enum": ["bar", "line"], "description": "柱状图或折线图。"},
        "title": {"type": "string", "minLength": 1, "maxLength": 48, "description": "图表标题。"},
        "unit": {"type": "string", "minLength": 1, "maxLength": 8, "description": "数值单位。"},
    },
}


def permitted(text):
    return not _NO_PLOT.search(unquoted(public_text(text))) and derived.deliverable(text)


def requested(text):
    text = unquoted(public_text(text))
    return bool(_PLOT.search(text) and not _NO_PLOT.search(text) and derived.deliverable(text))


def _label(text, length):
    if (
        not isinstance(text, str)
        or not 0 < len(text) <= length
        or clean(text, None) != text
        or not text.isprintable()
        or "[已隐藏]" in text
        or any(ord(c) > 0xFFFF for c in text)
    ):
        raise Rejected("chart_data")
    return text


def series(options, value):
    if (
        not isinstance(options, dict)
        or not {"title", "kind"} <= options.keys() <= {"title", "kind", "unit"}
        or options["kind"] not in ("line", "bar")
        or not isinstance(value, list)
        or not 2 <= len(value) <= 12
    ):
        raise Rejected("chart_data")
    points = []
    for pair in value:
        if not isinstance(pair, list) or len(pair) != 2 or type(pair[1]) not in (int, float):
            raise Rejected("chart_data")
        number = Decimal(str(pair[1]))
        if not number.is_finite() or abs(number) >= 10**10 or number.as_tuple().exponent < -6:
            raise Rejected("chart_data")
        points.append((_label(pair[0], 36), format(number.normalize(), "f")))
    if len({label.casefold() for label, _ in points}) != len(points):
        raise Rejected("chart_data")
    unit = _label(options["unit"], 8) if "unit" in options else ""
    return charts.Series(options["kind"], _label(options["title"], 48), unit, tuple(points))


@dataclass
class Figures:
    """Only the latest version is selectable. Prior previews stay readable for correction."""

    turn: object
    run: dict
    actions: object
    workspace: object
    handles: list[str] = field(default_factory=list)
    latest: str = ""
    plotted: str = ""

    def __post_init__(self):
        self.workspace.products.register("chart", self)

    def reconcile(self, old, value):
        """A later calculation of the same series supersedes its figure, even without plot."""
        if not self.latest or old is None:
            return
        original = dict(old)
        if isinstance(value, dict):
            revised = value
        elif (
            isinstance(value, list)
            and value
            and all(isinstance(p, list) and len(p) == 2 and type(p[0]) is str for p in value)
        ):
            revised = dict(value)
        elif isinstance(value, list) and len(old) == len(value):
            revised = dict(zip(original, value))
        else:
            return
        if any(type(revised.get(k)) in (int, float) and revised[k] != v for k, v in original.items()):
            self.latest = ""

    def require(self, db):
        self.actions.require(db, self.run, "sandbox")
        self.actions.require(db, self.run, "chart")
        if not self.turn.native_read.image_in:
            raise Rejected("vision_unavailable")

    def publish(self, options, value, reference_count):
        item = series(options, value)
        if share_review.screen(self.turn, self.run, text=encode([options, value])):
            raise Rejected("policy_denied")
        try:
            data = charts.draw(item, computed_inputs=reference_count)
            preview = vision.normalized_png(data, limit=1080)
        except (ImportError, OSError, ValueError):
            raise Rejected("render_failed") from None
        handle = self.workspace.publish(
            "derived",
            len(self.handles) + 1,
            (data, "image/png", preview),
            derivation=("chart", digest("series-v1", options, value, reference_count)),
        )
        self.handles.append(handle)
        self.latest = handle
        summary = item.table()
        if len(item.points) == 2:
            low, high = sorted(item.points, key=lambda p: Decimal(p[1]))
            delta = Decimal(high[1]) - Decimal(low[1])
            summary += f"\n{low[0]}比{high[0]}少 {delta:f}{item.unit}。" if delta else "\n两项相同。"
        return handle, summary
