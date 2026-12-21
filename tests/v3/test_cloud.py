from io import BytesIO
from pathlib import Path

import pytest

from evals.v3.scenarios import MONDAY
from wechat_agent.v3.contracts import Message
from wechat_agent.v3.reporting import cloud
from wechat_agent.v3.reporting.render import FONTS
from wechat_agent.v3.scheduling.calendar import DAY, stamp
from wechat_agent.v3.workspace.assets import load_image

from .support import ALICE, ROOM, ask, deliver

CMD = {"action": "wordcloud", "period": "previous_week"}


def populate(rig):
    sample = ["月报", "计划", "小组", "开会", "讨论", "音乐", "咖啡", "文档", "故事", "工作"]
    rows = [Message(str(i), "reader", ("月报 " * 2 + sample[i % len(sample)] + " 设计 SQLite"),
                    stamp(MONDAY) + i*500) for i in range(100)]
    rows.extend([Message("bad", "reader", "本周工作", stamp(MONDAY)+7*DAY),
                 Message("private", "reader", "隐藏秘密", stamp(MONDAY)),
                 Message("c", "reader", "定时操作", stamp(MONDAY), addressed=True),
                 Message("bot", "reader", "机器人", stamp(MONDAY), kind="bot"),
                 Message("u", "reader", "https://example.invalid/abc", stamp(MONDAY))])
    rig.app.backfill(ROOM, rows)
    rig.app.exclude(ROOM, "private")


def test_local_wordcloud_is_bounded_and_recoverable_if_blob_disappears(rig):
    pil = pytest.importorskip("PIL.Image")
    if not any(Path(p).is_file() for p in FONTS):
        pytest.skip("CJK font required")
    populate(rig)
    run = ask(rig, "a", "上周的词云", CMD)
    got = rig.app.delivery.claim(ROOM, "desk")
    assert got.kind == "image" and not rig.model.calls
    data = load_image(rig.app.store.root, got.asset)
    with pil.open(BytesIO(data)) as png:
        assert png.size == (1080, 1350)
    (rig.app.store.root / got.asset).unlink()
    fallback = rig.app.delivery.downgrade(ROOM, "desk", got.attempt, lambda _: pytest.fail("not a report"))
    assert fallback.kind == "text" and "月报" in fallback.text
    assert rig.app.delivery.begin(ROOM, "desk", fallback.attempt)
    rig.app.delivery.receipt(ROOM, "desk", fallback.attempt, "confirmed")
    assert rig.app.status(ROOM, ALICE, run)["delivery"] == ["confirmed"]


def test_missing_font_still_has_frequencies_without_excluded_words(rig, monkeypatch):
    populate(rig)
    monkeypatch.setattr(cloud, "FONTS", ())
    run = ask(rig, "a", "给我上周词云", CMD)
    message = deliver(rig).text
    trace = rig.app.status(ROOM, ALICE, run)["trace"]
    assert [t["code"] for t in trace if t["stage"] == "render"] in (["missing_font"], ["missing_renderer"])
    assert all(w in message for w in ("词频", "月报", "210", "100 条", "12-07"))
    assert not any(w in message for w in ("本周", "隐藏", "定时", "机器人", "example"))


def test_no_wordcloud_for_empty_window_or_wrong_scope(rig):
    run = ask(rig, "a", "看看上周词云", CMD)
    assert "没有" in deliver(rig).text
    assert all(t["stage"] != "render" for t in rig.app.status(ROOM, ALICE, run)["trace"])
    populate(rig)
    rig.app.grant(ROOM, "bob", set(), denied={"history.read"})
    ask(rig, "b", "看看上周词云", CMD, "bob")
    assert not deliver(rig).asset


def test_layout_has_no_overlap_and_is_repeatable():
    size = lambda text, n: (n * len(text), n)
    data = [(f"词语{i}", 90-i) for i in range(50)]
    boxes = cloud.place(data, size)
    assert 18 <= len(boxes) <= 50 and boxes == cloud.place(data, size)
    for i, (word, n, x, y, w, h) in enumerate(boxes):
        assert 0 <= x <= 940-w and 0 <= y <= 744-h
        for _, _, ax, ay, aw, ah in boxes[:i]:
            assert x+w <= ax or ax+aw <= x or y+h <= ay or ay+ah <= y


def test_timed_wordcloud_uses_occurrence_cutoff_and_no_new_model_call(rig, monkeypatch):
    from .support import WEEK
    monkeypatch.setattr(cloud, "FONTS", ())
    ask(rig, "weekly", "每周五晚上九点发本周的词云", dict(WEEK, format="wordcloud"))
    assert "词云" in deliver(rig).text
    item, = rig.app.jobs(ROOM, ALICE)
    rig.now[0] = item.next_at + 5*60_000
    rig.app.backfill(ROOM, [Message("before", "bob", "校对 计划", item.next_at-1),
                            Message("after", "bob", "撤销", item.next_at)])
    assert rig.app.register_due() == 1
    rig.app.backfill(ROOM, [Message("late", "bob", "补录", item.next_at-100)])
    assert rig.app.work_one()
    result = deliver(rig).text
    assert "1 条" in result and "校对" in result and "撤销" not in result and "补录" not in result
    assert not rig.model.calls


def test_scheduled_wordcloud_obeys_archive_and_report_switches(rig):
    from wechat_agent.v3.contracts import Rejected

    from .support import WEEK
    act = dict(WEEK, format="wordcloud")
    with pytest.raises(Rejected):
        rig.app.manage(ROOM, ALICE, "bad", dict(act, focus="tasks"))
    with pytest.raises(Rejected):
        rig.app.manage(ROOM, "bob", "no", act)
    rig.app.manage(ROOM, ALICE, "original", act)
    rig.app.manage(ROOM, ALICE, "normal", WEEK)
    rig.app.set_skill(ROOM, "archive", enabled=False)
    plans = {j.format: j for j in rig.app.jobs(ROOM, ALICE)}
    assert plans["wordcloud"].state == "paused" and plans["image"].state == "active"
    with pytest.raises(Rejected, match="skill_disabled"):
        rig.app.manage(ROOM, ALICE, "resume", {"action":"resume", "ref":plans["wordcloud"].ref})
    rig.app.set_skill(ROOM, "archive", enabled=True)
    rig.app.manage(ROOM, ALICE, "resume2", {"action":"resume", "ref":plans["wordcloud"].ref})
    rig.app.grant(ROOM, ALICE, {"history.read"})
    assert all(j.state == "paused" for j in rig.app.jobs(ROOM, ALICE))
