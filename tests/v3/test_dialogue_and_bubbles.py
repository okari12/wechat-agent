"""Natural V2-style dialogue rendering and multi-bubble conversational delivery in V3."""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx

from wechat_agent.v3.context.dialogue import render_messages
from wechat_agent.v3.contracts import Message
from wechat_agent.v3.delivery.bubbles import split_conversational_bubbles
from wechat_agent.v3.hosted.providers import fast_for, provider_for

from .support import ALICE, ROOM, deliver


def test_render_messages_emits_natural_multiturn_dialogue_without_persona_duplication():
    payload = {
        "nearby": [
            {"speaker": "lzz", "at": "12-23 19:20", "requester": False, "text": "五一准备去泰国玩几天",
             "msg": "m1a2b3c4", "uid": "u1111111", "ref": "n1", "member_ref": "m1"},
            {"speaker": "moozy", "at": "12-23 19:20", "requester": True, "text": "别不小心去了东南亚就行",
             "msg": "m2b3c4d5", "uid": "u2222222", "ref": "n2", "member_ref": "m2", "reply_to": "n1",
             "context_warning": "banter"},
            {"speaker": "助手", "origin": "assistant", "context_only": True, "at": "12-23 19:21",
             "text": "泰国本来就在东南亚吧。"},
        ],
        "turns": [
            {"question": "给我打点钱", "answer": "想得挺美，自己挣去。"},
        ],
        "preferences": [],
        "group_notes": ["lzz · 希望语气符合人设"],
        "style": {"name": "刻晴", "style": "SECRET_LONG_PERSONA_BODY", "video_delivery": "body"},
        "quote": {"author": "lzz", "text": "五一准备去泰国玩几天"},
        "request": "那你觉得去哪玩比较好",
        "now": "12-23 19:22",
        "trigger": {"msg": "m3c4d5e6", "uid": "u2222222"},
    }
    tail = {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "x", "arguments": "{}"}}]}
    rendered = render_messages([{"role": "user", "content": json.dumps(payload, ensure_ascii=False)}, tail])

    assert [m["role"] for m in rendered] == ["user", "assistant", "user", "assistant"]
    assert rendered[0] == {"role": "user", "content": "给我打点钱"}
    assert rendered[1] == {"role": "assistant", "content": "想得挺美，自己挣去。"}
    assert rendered[3] is tail

    body = rendered[2]["content"]
    assert "SECRET_LONG_PERSONA_BODY" not in body
    assert '"context_only"' not in body and '"requester"' not in body
    assert "video_delivery=body" in body
    assert "[群备注]" in body and "lzz · 希望语气符合人设" in body
    assert "19:20 [lzz]: 五一准备去泰国玩几天 [m1a2b3c4]" in body
    assert "19:20 [moozy] (回复 lzz): 别不小心去了东南亚就行 [m2b3c4d5]" in body
    assert "19:21 [你]: 泰国本来就在东南亚吧。" in body
    assert "[群友 uid] lzz=u1111111, moozy=u2222222" in body
    assert "[引用 lzz 的消息：五一准备去泰国玩几天]" in body
    assert "那你觉得去哪玩比较好" in body
    assert "[附加信息]" not in body


def test_render_messages_preserves_multimodal_images_and_extra_tool_fields():
    payload = {
        "request": "看看这张图",
        "now": "12-23 19:22",
        "style": {"name": "刻晴", "style": "人设正文"},
        "files": [{"id": "f1", "name": "a.csv"}],
        "previous_observations": [{"tool": "web_search", "result": {"safe_code": "ok"}}],
    }
    img = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}
    rendered = render_messages([{"role": "user", "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}, img]}])
    assert len(rendered) == 1
    parts = rendered[0]["content"]
    assert isinstance(parts, list) and parts[1] == img
    text = parts[0]["text"]
    assert "人设正文" not in text
    assert "[附加信息]" in text and '"f1"' in text and "previous_observations" in text


def test_render_messages_formats_participation_and_leaves_non_json_untouched():
    join = {
        "text": "别不小心去了东南亚就行",
        "mode": "free",
        "stickers": ["吃瓜", "无语"],
        "role": {"name": "刻晴", "style": "LONG_PERSONA"},
        "nearby": [{"speaker": "lzz", "at": "19:20", "text": "准备去泰国"}],
    }
    rendered = render_messages([{"role": "user", "content": json.dumps(join, ensure_ascii=False)}])
    assert len(rendered) == 1
    text = rendered[0]["content"]
    assert "LONG_PERSONA" not in text
    assert "19:20 [lzz]: 准备去泰国" in text
    assert "别不小心去了东南亚就行" in text
    assert "[可用表情] 吃瓜、无语" in text

    plain = [{"role": "user", "content": "普通纯文本"}]
    assert render_messages(plain) == plain


def test_provider_for_and_fast_for_wire_dialogue_formatter():
    captured = []

    def handler(request):
        captured.append(json.loads(request.content))
        return httpx.Response(200, json={
            "model": "deepseek-flash",
            "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "好"}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 2},
        })

    args = SimpleNamespace(codex_auth="", base_url="http://127.0.0.1:9999/v1", model="deepseek-flash",
                           chat_continuation=True, fast_base_url="http://127.0.0.1:9999/v1",
                           fast_model="deepseek-flash", fast_model_pricing=None, fast_verified_output_limit=False)
    provider = provider_for(args)
    provider._client = httpx.Client(transport=httpx.MockTransport(handler))
    raw_msg = json.dumps({"turns": [{"question": "嗨", "answer": "在呢"}], "request": "吃了吗",
                          "style": {"name": "刻晴", "style": "PERSONA"}}, ensure_ascii=False)
    provider.chat(instructions="PERSONA", messages=[{"role": "user", "content": raw_msg}])
    assert [m["role"] for m in captured[0]["messages"]] == ["system", "user", "assistant", "user"]
    assert captured[0]["messages"][1]["content"] == "嗨"
    assert captured[0]["messages"][2]["content"] == "在呢"
    assert "PERSONA" not in captured[0]["messages"][3]["content"]

    with fast_for(args) as fast:
        fast._client = httpx.Client(transport=httpx.MockTransport(handler))
        join_msg = json.dumps({"mode": "free", "text": "哈哈哈哈", "role": {"name": "刻晴", "style": "PERSONA"}},
                              ensure_ascii=False)
        fast.chat(instructions="PERSONA", messages=[{"role": "user", "content": join_msg}])
    assert "PERSONA" not in captured[1]["messages"][1]["content"]
    assert "哈哈哈哈" in captured[1]["messages"][1]["content"]


def test_split_conversational_bubbles_rules():
    assert split_conversational_bubbles("") == []
    assert split_conversational_bubbles("短句。也很短。") == ["短句。也很短。"]
    long_reply = "泰国本来就在东南亚吧，你这提醒等于没提醒。真要去的话记得把行程和酒店提前订好，别临出发才手忙脚乱。"
    parts = split_conversational_bubbles(long_reply)
    assert parts == [
        "泰国本来就在东南亚吧，你这提醒等于没提醒。",
        "真要去的话记得把行程和酒店提前订好，别临出发才手忙脚乱。",
    ]
    assert split_conversational_bubbles("📕 小红书 · 标题很长很长很长很长。第二句话也很长很长很长很长。") == [
        "📕 小红书 · 标题很长很长很长很长。第二句话也很长很长很长很长。"
    ]
    assert split_conversational_bubbles("第一句带链接 https://example.com 很长很长很长。第二句也很长很长很长。") == [
        "第一句带链接 https://example.com 很长很长很长。第二句也很长很长很长。"
    ]


def test_outbox_splits_long_conversational_reply_and_preserves_full_turn_history(rig):
    from wechat_agent.v3.contracts import Scope

    long_reply = "泰国本来就在东南亚吧，你这提醒等于没提醒。真要去的话记得把行程和酒店提前订好，别临出发才手忙脚乱。"
    rig.model.replies.append(long_reply)
    run = rig.app.receive(ROOM, Message("b1", ALICE, "我五一去泰国", rig.now[0], addressed=True))
    assert rig.app.work_one() == run

    first = deliver(rig)
    second = deliver(rig)
    assert first is not None and second is not None
    assert first.text == "泰国本来就在东南亚吧，你这提醒等于没提醒。"
    assert second.text == "真要去的话记得把行程和酒店提前订好，别临出发才手忙脚乱。"
    assert rig.app.delivery.claim(ROOM, "dev") is None

    # In a group with archive enabled, both bubbles appear in nearby without duplicating in turns.
    rig.model.replies.append("行")
    rig.now[0] += 1000
    run2 = rig.app.receive(ROOM, Message("b2", ALICE, "还有啥建议", rig.now[0], addressed=True))
    assert rig.app.work_one() == run2
    prompt = json.loads(rig.model.calls[-1]["messages"][0]["content"])
    nearby_texts = [row.get("text") for row in prompt.get("nearby", ())]
    assert first.text in nearby_texts and second.text in nearby_texts

    # In DM (no nearby), turns reconstructs the full multi-bubble answer.
    dm = Scope("account", "dm", ALICE)
    rig.app.configure(dm, enabled=True)
    rig.model.replies.append(long_reply)
    run3 = rig.app.receive(dm, Message("d1", ALICE, "我五一去泰国", rig.now[0], addressed=True))
    assert rig.app.work_one() == run3
    assert deliver(rig, scope=dm).text == first.text
    assert deliver(rig, scope=dm).text == second.text
    rig.model.replies.append("好")
    rig.now[0] += 1000
    run4 = rig.app.receive(dm, Message("d2", ALICE, "还有啥建议", rig.now[0], addressed=True))
    assert rig.app.work_one() == run4
    turns = json.loads(rig.model.calls[-1]["messages"][0]["content"])["turns"]
    assert turns == [{"question": "我五一去泰国", "answer": first.text + "\n" + second.text}]
