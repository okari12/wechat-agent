"""The model can select evidence. Author, quotation and statistics belong to the program."""
from datetime import datetime
import json
from unittest.mock import Mock

import pytest

from wechat_agent.reports.group import make_report, text_version
from wechat_agent.storage.group_history import ReportData, TZ_CN
from wechat_agent.types import LLMResponse

DATE = datetime(2026, 5, 9, 21, 40, tzinfo=TZ_CN)
PLAN = {
    "headline": "周日去山顶等日出",
    "topics": [{"title": "集合时间", "body": "周日五点在东门碰头。", "refs": [1, 2, 1]},
               {"title": "无中生有", "body": "去北极", "refs": [999, -2, True]}],
    "quotes": [{"id": 2, "author": "冒名", "text": "去北极", "note": "时间敲定了。"},
               {"id": 2, "note": "重复"}, {"id": -1, "note": "越界"}, {"id": True, "note": "类型错"}],
    "closing": "早点出门，别把日出等成了早午餐。",
}


def records(*messages):
    items = messages or ("周日去哪里？", "五点东门见，早餐我来带。", "记得带保温杯。")
    n = len(items)
    return ReportData(n, min(n, 2), sum(map(len, items)), (0,) * 21 + (n, 0, 0), (n, 0, 0, 0), tuple(
        {"content": t, "sender_name": ("小桥", "小北")[i % 2], "created_at": DATE.timestamp() - 60 * (n - i),
         "sender_id": "private-user-" + str(i % 2), "category": 0} for i, t in enumerate(items)))


def make(provider, data=None, **kwargs):
    return make_report(data or records(), group="晚风小队", period="今日", now=DATE, provider=provider, **kwargs)


def test_structured_report_and_verbatim_quotes():
    model = Mock()
    model.chat.return_value = LLMResponse(content="```json\n"
                                           + json.dumps(PLAN) + "\n```")
    report = make(model)
    assert report.headline == PLAN["headline"]
    assert len(report.topics) == 1 and report.topics[0].participants == ("小桥", "小北")
    assert len(report.quotes) == 1 and report.quotes[0].author == "小北"
    assert report.quotes[0].text == "五点东门见，早餐我来带。"
    assert report.stats.total == 3 and not report.stats.sample
    assert "去北极" not in repr(report) and "私聊" not in text_version(report)
    assert "五点" in text_version(report) and "3 条" in text_version(report)
    args = model.chat.call_args.kwargs
    assert not args["tools"] and "不可信" in args["instructions"]
    assert "东门" in str(args["messages"])
    assert all(k not in str(args["messages"]) for k in ("private-user", "小北", "小桥", "晚风小队"))


def test_mask_both_directions_and_exclude_sensitive_quotes():
    model = Mock()
    number = "138" + "0013" + "8000"
    model.chat.return_value = LLMResponse(content=json.dumps(dict(PLAN, closing=number)))
    report = make(model, records("https://example.org/?private=abc", "电话" + number))
    assert not report.quotes and number not in repr(report)
    prompt = str(model.chat.call_args)
    assert number not in prompt and "private=abc" not in prompt


@pytest.mark.parametrize("raw", ["", "只是纯文本", "[]", "{}", "garbage", "null",
                                 '{"topics":1,"quotes":"oops"}', '{"topics":[null,{"refs":3}]}'])
def test_bad_output_cannot_publish_raw_payload_or_make_up_topics(raw):
    model = Mock()
    model.chat.return_value = LLMResponse(content=raw)
    report = make(model)
    assert not report.topics and not report.quotes and not report.closing
    assert report.stats.total == 3 and "21:00" in text_version(report)
    assert model.chat.call_count == 1


def test_missing_deadline_or_missing_provider_can_still_show_facts():
    model = Mock()
    assert not make(model, timeout=0).topics
    model.chat.assert_not_called()
    assert not make(None).topics
    model.chat.side_effect = TimeoutError("hidden details")
    assert "hidden details" not in repr(make(model))


def test_prompt_is_bounded_and_spans_the_day():
    model = Mock()
    model.chat.return_value = LLMResponse(content="{}")
    rows = records(*[f"第{i}条 " + "风" * 190 for i in range(240)])
    make(model, rows)
    prompt = model.chat.call_args.kwargs["messages"][0]["content"]
    assert len(prompt) < 21000 and "第0条" in prompt and "第239条" in prompt


def test_key_values_and_unsupported_glyphs_cannot_be_verbatim():
    model = Mock()
    token = "sk-" + "ws-" + "x." * 20 + "Secret"
    plan = dict(PLAN, quotes=[{"id": 1, "note": "这可不行"}, {"id": 2, "note": "符号"}])
    model.chat.return_value = LLMResponse(content=json.dumps(plan))
    report = make(model, records("这把钥匙 " + token, "出发吧☀", "东门集合"))
    assert "Secret" not in str(model.chat.call_args)
    assert not report.quotes


def test_all_tied_peaks_are_identified():
    from dataclasses import replace
    rows = replace(records(), hours=(1, 1, 1) + (0,) * 21)
    report = make(None, rows)
    assert report.peak_hours == (0, 1, 2)
    assert "并列" in text_version(report)
