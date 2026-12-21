from evals.v3.scenarios import MONDAY, history
from wechat_agent.v3.app import Message
from wechat_agent.v3.reporting.reports import Evidence, as_text, interpret, select
from wechat_agent.v3.scheduling.calendar import stamp

from .support import ALICE, ROOM, bind


def test_all_formats_are_counted_only_readable_rows_are_sent_to_model(rig):
    rows = [("text", "校对完成"), ("text", "https://example.org/page"), ("card", "新项目"),
            ("text", "[动画表情]"), ("sticker", "动图"), ("text", "[图片]"), ("image", "[图片]"),
            ("video", "素材"), ("text", "\u00a0"), ("system", "通知"), ("bot", "自发"),
            ("voice", ""), ("text", "   /前版命令")]
    rig.app.backfill(ROOM, [
        Message(f"m{i}", f"u{i}", text, stamp(MONDAY) + i, kind=kind) for i, (kind, text) in enumerate(rows)
    ])
    bind(rig.app, ROOM, ALICE, "r", {"action": "report", "period": "previous_week"})
    rig.model.replies.extend([{}])
    run = rig.app.receive(ROOM, Message("r", ALICE, "群报", rig.now[0], True))
    rig.app.work_one()
    report = rig.app.report(ROOM, run)
    assert report["total"] == report["people"] == 8
    assert report["formats"] == {"text": 1, "shares": 2, "media": 3, "stickers": 2}
    assert report["coverage"] == [["2026-12-07", 8, 3]]
    assert report["characters"] == 4
    model = rig.model.calls[0]["messages"][0]["content"]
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
    from wechat_agent.v3.reporting.reports import select_index
    rows = [Evidence(*row) for row in history(True)]
    called = []

    def fetch(ids):
        called.append(ids)
        return [rows[n] for n in ids]

    result = select_index(((i, r.actor, r.at, "text", len(r.text)) for i, r in enumerate(rows)), fetch)
    assert len(called) == 1 and len(called[0]) == 100
    assert result == select(rows)


def test_late_correction_survives_both_sql_and_model_length_limits(rig):
    import json

    secret = "13900001111"
    message = "原计划周三发布。" + ("评审记录" * 240) + f" {secret} " + "更正，本周延期，周三不发布。"
    rig.app.backfill(ROOM, [Message(f"long-{i}", "a", message, stamp(MONDAY) + i) for i in range(100)])
    bind(rig.app, ROOM, ALICE, "request", {"action": "report", "period": "previous_week"})
    rig.model.replies.extend(
        [{"topics": [{"title": "调整", "body": "延期", "refs": [1, 100]}], "quotes": [1]}]
    )
    run = rig.app.receive(ROOM, Message("request", ALICE, "上周群报", rig.now[0], True))
    assert rig.app.work_one() == run
    prompt = rig.model.calls[0]["messages"][0]["content"]
    rows = json.loads(prompt)
    assert len(rows) == 100 and len(prompt) <= 19_200 and secret not in prompt
    assert all(text.startswith("原计划") and "省略" in text and text.endswith("周三不发布。") for *_, text in rows)
    report = rig.app.report(ROOM, run)
    assert not report["quotes"] and report["characters"] == len(message) * 100


def test_long_url_that_collapses_to_a_few_characters_never_becomes_a_quote(rig):
    link = "https://example.org/" + "x" * 2200
    raw = "通知 " + link + " 最终已取消"
    rig.app.backfill(ROOM, [Message("post", "a", raw, stamp(MONDAY))])
    bind(rig.app, ROOM, ALICE, "query", {"action": "report", "period": "previous_week"})
    rig.model.replies.extend([{"topics": [], "quotes": [1]}])
    run = rig.app.receive(ROOM, Message("query", ALICE, "上周讨论了什么", rig.now[0], True))
    rig.app.work_one()
    prompt = rig.model.calls[0]["messages"][0]["content"]
    assert "最终已取消" in prompt and "xxx" not in prompt and "example" not in prompt
    assert rig.app.report(ROOM, run)["quotes"] == []


def test_escaped_text_preserves_last_day_and_stays_inside_the_request_budget():
    from wechat_agent.v3.host.skills import ANALYZE
    from wechat_agent.v3.policy.budget import Budget
    from wechat_agent.v3.reporting.reports import material

    rows = [Evidence(str(i), "a", '"\\' * 180 + "改为周一", stamp(MONDAY) + i) for i in range(240)]
    actual = material(select(rows, 240))
    assert len(actual) == 240 and all(m[-1].endswith("改为周一") for m in actual)
    assert Budget().fit("analysis", ANALYZE, actual)
