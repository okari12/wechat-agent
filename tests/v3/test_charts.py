"""A data drawing uses the requesting user's figures only. It never becomes a report."""
from io import BytesIO
from pathlib import Path

import pytest

from wechat_agent.v3.app import Message, Scope
from wechat_agent.v3.contracts import Rejected
from wechat_agent.v3.reporting import render
from wechat_agent.v3.workspace.assets import load_image

from .support import ALICE, ANALYSIS, ROOM, ask, bind, deliver, visible

INPUT = "请画折线图，标题「本周净增」，单位人。周一 -12 人，周二 0 人，周三 43 人。"
CHART = {
    "action": "chart",
    "kind": "line",
    "title": "本周净增",
    "unit": "人",
    "points": [["周一", -12], ["周二", 0], ["周三", 43]],
}


@pytest.fixture
def charts(rig):
    rig.app.grant(ROOM, ALICE, {"charts.draw", "history.read"})
    return rig


def test_draw_requires_permission_and_skill_is_absent_when_disabled(rig):
    for key in ["no_grant", "turned_off"]:
        if key == "turned_off":
            rig.app.grant(ROOM, ALICE, {"charts.draw"})
            rig.app.set_skill(ROOM, "charts", enabled=False)
        ask(rig, key, INPUT, CHART)
        assert "chart" not in visible(rig.app)
        assert deliver(rig).kind == "text"
    assert not list(rig.app.store.root.glob("v3-*.png"))


@pytest.mark.parametrize("changed", [
    {"points": [["周一", 12], ["周三", 43]]}, {"points": [["周一", -12], ["周二", 43]]},
    {"points": [["周一", -12], ["周一", -12]]}, {"points": [["周一", True], ["周二", 0]]},
    {"points": [["周一", "-12"], ["周三", "4"]]}, {"points": [["周三", 43], ["周一", -12]]},
    {"points": [["周六", 12], ["周日", 43]]}, {"points": [["周一", "-1.2e1"], ["周二", 0]]},
    {"kind": "report"}, {"title": "别的群日报"}, {"unit": "千人"}, {"scope": "other"}, {"code": "plot()"},
    {"data": "/tmp/data"}, {"points": []}, {"points": CHART["points"]*10},
])
def test_unsupported_fields_or_unverified_pairs_are_not_drawn(charts, changed):
    rid = ask(charts, "bad", INPUT, dict(CHART, **changed))
    row = deliver(charts)
    assert row.kind == "text" and charts.app.status(ROOM,ALICE,rid)["reason"] == "chart_data"
    assert not list(charts.app.store.root.glob("v3-*.png"))


@pytest.mark.parametrize("kind", ["bar", "line"])
def test_data_rendering_preserves_mixed_sign_precision_labels_and_extremes(kind, monkeypatch):
    from wechat_agent.v3.reporting import charts
    image = pytest.importorskip("PIL.Image")
    from PIL import ImageDraw
    if not any(Path(f).is_file() for f in render.FONTS):
        pytest.skip("CJK font")
    points = [[f"第{i+1}项跨地区协作和文档维护及项目复盘时间开销占比", str(i-5)+".1250"] for i in range(12)]
    title = "测试项目跟进中每周用于跨地区协作和项目复盘的时间占比变化"
    source = title + "\n" + "\n".join(f"{k} {v}%" for k, v in points)
    data = charts.validate(source, dict(CHART, kind=kind, title=title, unit="%", points=points))
    seen, text = [], ImageDraw.ImageDraw.text

    def capture(self, xy, msg, *args, **kw):
        box = self.textbbox(xy, msg, font=kw["font"], anchor=kw.get("anchor"))
        assert box[0] >= 0 and box[1] >= 0 and box[2] <= self._image.width and box[3] < self._image.height
        seen.append(msg)
        return text(self, xy, msg, *args, **kw)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", capture)
    with image.open(BytesIO(charts.draw(data))) as png:
        assert png.width == 1080 and 720 < png.height <= 7200
    content = "".join(seen)
    assert title in content and all(k in content and v in content for k, v in points)


def test_number_matching_does_not_merge_digits_from_labels_decimal_or_ranges():
    from wechat_agent.v3.reporting import charts

    args = {"action": "chart", "kind": "bar", "points": [["设备1", 23], ["设备2", -3.5]]}
    data = charts.validate("设备1 为 23，设备2 为 -3.50", args)
    assert data.points == (("设备1","23"), ("设备2","-3.50"))
    for value in ("设备123，设备2 -3.50", "设备1 230，设备2 -3.50", "设备1 23.9，设备2 -3.50",
                  "设备1 23，设备2 3.50", "设备1 23，设备2 -3.501", "设备1 23,400，设备2 -3.50"):
        with pytest.raises(Rejected):
            charts.validate(value, args)


def test_missing_font_uses_verified_table_without_changing_data(charts, monkeypatch):
    from wechat_agent.v3.reporting import charts as drawing
    monkeypatch.setattr(drawing, "draw", lambda *_: (_ for _ in ()).throw(OSError("missing_font")))
    run = ask(charts, "table", INPUT, CHART)
    row = deliver(charts)
    from wechat_agent.v3.console import records
    with charts.app.store.read() as db:
        details = records.trace(db, ROOM.key, run)
    assert [t["code"] for t in details["trace"] if t["stage"] == "render"] == ["missing_font"]
    assert details["outcome"] == "confirmed"
    assert row.kind == "text" and all(word in row.text for word in ("本周净增", "-12", "周二", "43", "人"))
    assert not charts.model.calls


def test_new_chart_and_report_do_not_exchange_titles_artifacts_or_targets(charts):
    if not any(Path(f).is_file() for f in render.FONTS):
        pytest.skip("CJK font")
    r = charts
    other = Scope("account", "group", "different")
    r.app.configure(other, enabled=True)
    r.app.grant(other, ALICE, {"history.read"})
    r.app.backfill(other, [Message("e", "bob", "文档校对完成", r.now[0]-5000)])
    bind(r.app, ROOM, ALICE, "a", CHART)
    bind(r.app, other, ALICE, "b", {"action": "report", "period": "today", "format": "image"})
    r.model.replies = [ANALYSIS]
    run = r.app.receive(ROOM, Message("a", ALICE, INPUT, r.now[0], True))
    summary = r.app.receive(other, Message("b", ALICE, "做一张今天的群报", r.now[0], True))
    assert r.app.work_one() == run and r.app.work_one() == summary
    first, second = deliver(r), deliver(r, scope=other)
    assert first.kind == second.kind == "image" and first.asset != second.asset
    assert first.asset.startswith("v3-chart-") and second.asset.startswith("v3-report-")
    assert "本周净增" in first.text and "本周净增" not in second.text
    assert "本周净增" not in str(r.app.report(other, summary))
    assert r.app.report(ROOM, run) is None
    assert all(load_image(r.app.store.root, x.asset) for x in [first, second])
    assert len(r.model.calls) == 1


def test_permission_revoked_during_drawing_cancels_artifact(charts, monkeypatch):
    from wechat_agent.v3.reporting import charts as drawing
    original = drawing.draw

    def revoke(*a):
        charts.app.grant(ROOM, ALICE, set())
        return original(*a)

    monkeypatch.setattr(drawing, "draw", revoke)
    ask(charts, "cancel", INPUT, CHART)
    assert not charts.app.delivery.claim(ROOM, "desk")
    assert not list(charts.app.store.root.glob("v3-*.png"))


def test_plot_includes_short_names_and_numbers_above_the_table(monkeypatch):
    from wechat_agent.v3.reporting import charts
    if not any(Path(f).is_file() for f in render.FONTS):
        pytest.skip("CJK font")
    from PIL import ImageDraw
    seen = []
    original = ImageDraw.ImageDraw.text

    def capture(self, xy, text, *args, **kw):
        if xy[1] < 735:
            seen.append(text)
        return original(self, xy, text, *args, **kw)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", capture)
    charts.draw(charts.validate(INPUT, CHART))
    assert all(word in seen for word in ("周一", "周二", "周三", "-12", "43"))


@pytest.mark.parametrize("source", ["苹果 8 个，香蕉 3 斤", "苹果 8 万个，香蕉 3 个",
                                    "苹果 8 个，香蕉 3 个，西瓜 2 个", "苹果 8-12 个，香蕉 3 个"])
def test_no_silent_mixed_units_ranges_or_dropped_rows(source):
    from wechat_agent.v3.reporting import charts
    with pytest.raises(Rejected):
        charts.validate(
            source, {"action": "chart", "kind": "bar", "unit": "个", "points": [["苹果", 8], ["香蕉", 3]]}
        )
