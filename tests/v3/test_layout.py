from datetime import timedelta
from io import BytesIO
from pathlib import Path

import pytest

from evals.v3.scenarios import MONDAY
from wechat_agent.v3.reporting.render import FONTS, image_bytes
from wechat_agent.v3.reporting.reports import Evidence, as_text, interpret, select
from wechat_agent.v3.scheduling.calendar import stamp


def sample():
    entries = [Evidence(f"m{i}", str(i), "一起确认过这份说明" * 7,
                        stamp(MONDAY + timedelta(days=i)), "甲" * 16) for i in range(7)]
    return interpret(select(entries), stamp(MONDAY), stamp(MONDAY + timedelta(days=7)), {
        "topics": [{"title": "一起检查交付物" * 4, "body": "确认" * 80, "refs": [i + 1, i + 2]}
                   for i in range(6)],
        "quotes": [1, 3, 5, 7],
    })


def test_full_week_and_source_ranges_are_readable_in_plain_text():
    result = as_text(sample())
    assert "群聊周报" in result and "12月7日" in result
    assert "12/07–12/08" in result and "12/12–12/13" in result
    assert "7 条消息" in result and "7 人" in result


def test_dense_chinese_report_fits_one_canvas():
    image = pytest.importorskip("PIL.Image")
    if not any(Path(p).is_file() for p in FONTS):
        pytest.skip("CJK font required")
    raw = image_bytes(sample())
    assert len(raw) < 4 * 1024 * 1024
    with image.open(BytesIO(raw)) as png:
        assert png.width == 1080 and png.height <= 7200
        assert png.crop((0, png.height - 130, 1080, png.height - 10)).getbbox()
        assert len(png.crop((0, png.height - 24, 1080, png.height)).getcolors()) == 1


@pytest.mark.parametrize("value", ["我们已经修好了。", "只要完成了，这就够了。", "前往「资料目录」进行检查。"])
def test_wrapping_preserves_text_without_orphan_punctuation(value):
    from wechat_agent.v3.reporting.render import wrap_lines
    for width in range(5, 9):
        lines = wrap_lines(value, width, len)
        assert all(len(line) <= width for line in lines)
        assert "".join(lines) == value
        assert all(line[0] not in "，。、」" and line[-1] != "「" for line in lines)


@pytest.mark.parametrize("title", ["待办：补齐说明", "待办: 补齐说明", "待办 · 补齐说明", "【待办】补齐说明"])
def test_model_label_is_not_duplicated_by_text_or_png(title):
    from wechat_agent.v3.reporting.reports import topic_title
    assert topic_title({"kind": "todo", "title": title}) == "待办 · 补齐说明"
    assert topic_title({"kind": "todo", "title": "待办事项列表"}) == "待办 · 待办事项列表"


@pytest.mark.parametrize("token", ["24", "12月", "18:20", "Windows", "3.12", "SDK"])
def test_numbers_and_short_english_words_stay_together(token):
    from wechat_agent.v3.reporting.render import wrap_lines
    value = "这次我们导出了" + token + "份文件，需要继续确认。"
    lines = wrap_lines(value, 8, len)
    assert "".join(lines) == value and all(len(line) <= 8 for line in lines)
    assert any(token in line for line in lines)


def test_ascii_word_longer_than_the_line_can_still_be_split():
    from wechat_agent.v3.reporting.render import wrap_lines
    lines = wrap_lines("a" * 80, 7, len)
    assert "".join(lines) == "a" * 80 and max(map(len, lines)) <= 7


@pytest.mark.parametrize("theme", ["paper", "ink"])
def test_empty_topic_note_never_overlaps_the_quote_heading(monkeypatch, theme):
    labels = _drawn_text(monkeypatch, dict(sample(), topics=[]), theme)
    boxes = {part: box for part in ("话题", "原话回放") for text, box in labels if part in text and box[1] > 600}
    assert boxes["话题"][3] + 16 <= boxes["原话回放"][1]


def _drawn_text(monkeypatch, report, theme):
    drawing = pytest.importorskip("PIL.ImageDraw")
    if not any(Path(p).is_file() for p in FONTS):
        pytest.skip("CJK font required")
    boxes = []
    original = drawing.ImageDraw.text

    def record(draw, xy, text, *args, **kw):
        box = draw.textbbox(xy, text, font=kw["font"], anchor=kw["anchor"])
        boxes.append((text, box))
        return original(draw, xy, text, *args, **kw)

    monkeypatch.setattr(drawing.ImageDraw, "text", record)
    image_bytes(report, theme=theme)
    return boxes


def test_a_quiet_day_has_no_invented_peak(monkeypatch):
    start = stamp(MONDAY)
    report = interpret(select([]), start, start + 3600000, {})
    labels = _drawn_text(monkeypatch, report, "paper")
    assert not any("最高" in text or "最活跃" in text for text, _ in labels)
    assert any("没有可用" in text for text, _ in labels)


@pytest.mark.parametrize("theme", ["paper", "ink"])
def test_hourly_figure_shows_counts_and_does_not_clip_timestamps_or_author_names(monkeypatch, theme):
    report = sample()
    report.update(total=3712, people=200, hours=[113, 1000, 507, 91, 991, 800, 210] + [0] * 17)
    for topic in report["topics"]:
        topic.update(members=["很长的作者昵称例子"] * 2 + ["测试小组同学乙丙丁", "小莫", "其他成员"],
                     last_at=topic["first_at"] + 36000000)
    labels = _drawn_text(monkeypatch, report, theme)
    assert {"113", "1000", "507", "91", "991", "800", "210"}.issubset(text for text, _ in labels)
    assert any("参与发言" in text for text, _ in labels)
    for i, (text, (x1, y1, x2, y2)) in enumerate(labels):
        assert 0 <= x1 < x2 <= 1080, text
        for other, (a, b, c, d) in labels[:i]:
            assert x1 >= c or a >= x2 or y1 >= d or b >= y2, (text, other)


@pytest.mark.parametrize("available", [
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
])
def test_linux_cjk_discovery_when_only_one_common_font_exists(monkeypatch, available):
    font_api = pytest.importorskip("PIL.ImageFont")
    from wechat_agent.v3.reporting import cloud, render

    monkeypatch.setattr(Path, "is_file", lambda path: path.as_posix() == available)
    monkeypatch.setattr(font_api, "truetype", lambda path, size, **kwargs: (path, size))
    assert render.typeface()(36) == (available, 36)
    assert render.typeface(candidates=cloud.FONTS)(30) == (available, 30)


def test_damaged_installed_font_falls_through_without_masking_explicit_path(monkeypatch, tmp_path):
    pytest.importorskip("PIL.ImageFont")
    from wechat_agent.v3.reporting import render

    working = next((p for p in FONTS if Path(p).is_file()), "")
    if not working:
        pytest.skip("CJK font required")
    damaged = tmp_path / "invalid-font.ttc"
    damaged.write_bytes(b"not a font")
    monkeypatch.setattr(render, "FONTS", (str(damaged), working))
    assert render.typeface()(29).getlength("校对") > 0
    with pytest.raises(OSError):
        render.typeface(damaged)(29)
