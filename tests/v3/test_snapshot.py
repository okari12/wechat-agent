from evals.v3.scenarios import MONDAY, history
from wechat_agent.v3.app import Message
from wechat_agent.v3.calendar import stamp
from wechat_agent.v3.reports import Evidence, as_text, interpret, select

from .support import ALICE, ROOM


def test_all_formats_are_counted_only_readable_rows_are_sent_to_model(rig):
    rows = [("text", "校对完成"), ("text", "https://example.org/page"), ("card", "新项目"),
            ("text", "[动画表情]"), ("sticker", "动图"), ("text", "[图片]"), ("image", "[图片]"),
            ("video", "素材"), ("text", "\u00a0"), ("system", "通知"), ("bot", "自发"),
            ("voice", ""), ("text", "   /前版命令")]
    rig.app.backfill(ROOM, [
        Message(f"m{i}", f"u{i}", text, stamp(MONDAY) + i, kind=kind) for i, (kind, text) in enumerate(rows)
    ])
    rig.model.replies.extend([{"action": "report", "period": "previous_week"}, {}])
    run = rig.app.receive(ROOM, Message("r", ALICE, "群报", rig.now[0], True))
    rig.app.work_one()
    report = rig.app.report(ROOM, run)
    assert report["total"] == report["people"] == 8
    assert report["formats"] == {"text": 1, "shares": 2, "media": 3, "stickers": 2}
    assert report["coverage"] == [["2026-12-07", 8, 3]]
    assert report["characters"] == 4
    model = rig.model.calls[1]["messages"][0]["content"]
    assert "校对完成" in model and "新项目" in model
    for value in ("example.org", "[图片]", "动图", "素材", "自发", "通知"):
        assert value not in model


def test_worksheet_topic_uses_actual_dates_and_wechat_plain_text():
    a, b = [Evidence(*row) for row in history(True) if row[0] in {"e-0-0", "e-1-0"}]
    sample = select([a, b])
    report = interpret(sample, a.at, b.at + 1, {
        "topics": [{"title": "### **结论**", "body": "确定`周五`完成**校对**", "refs": [2, 1]}],
        "quotes": [1],
    })
    topic, = report["topics"]
    assert topic["first_at"] == a.at and topic["last_at"] == b.at
    assert topic["title"] == "结论" and topic["body"] == "确定周五完成校对"
    assert "**" not in as_text(report) and report["quotes"][0]["text"] == a.text


def test_positional_selection_fetches_only_picked_rows_once():
    from wechat_agent.v3.reports import select_index
    rows = [Evidence(*row) for row in history(True)]
    called = []

    def fetch(ids):
        called.append(ids)
        return [rows[n] for n in ids]

    result = select_index(((i, r.actor, r.at, "text", len(r.text)) for i, r in enumerate(rows)), fetch)
    assert len(called) == 1 and len(called[0]) == 100
    assert result == select(rows)
