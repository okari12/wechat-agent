"""E18. Retraction wins while a public request waits; partial edits retain a verifiable goal."""

import json

import httpx
import pytest

from wechat_agent.v3.app import Message

from .native_support import attachment_limit, names, receive, result, run, tools
from .support import ALICE, MONTH, ROOM, deliver
from .test_public_ports import feed, provider
from .test_read_assets import gallery as gallery  # noqa: PLC0414
from .test_workbench import (
    CHECK_BOTH,
    FIND,
    PLOT,
    PRIMARY_PRICES,
    calc,
    pick,
    preview,
    price_pages,
)
from .test_workbench import bench as bench  # noqa: PLC0414
from .test_workbench import drawing as drawing  # noqa: PLC0414

SEARCH = tools(("start", "web_search", {"query": "春展", "scope": "x", "include_media": True}))
REQUEST = "帮我搜一下 X 上春展几点开门，顺便发张海报。"
LOCAL = "算了别搜了，按我刚才贴的通知告诉我时间就行"
COUNT = "刚数漏了，改成七个人，其他照旧"


def say(r, key, body, who=ALICE, **kw):
    return r.app.receive(ROOM, Message(key, who, body, r.now[0], **kw))


@pytest.mark.parametrize("reboot", [True, False])
def test_withdraw_external_authority_during_backoff_has_one_reply_and_no_poster(gallery, reboot):
    r = gallery
    calls = provider(r, [httpx.Response(429), feed()])
    assert say(r, "notice", "春展通知，周六 09:30 开门。") is None
    r.model.replies = [SEARCH, "按你贴的通知，周六 09:30 开门。"]
    rid = run(r, REQUEST)
    assert r.app.status(ROOM, ALICE, rid)["reason"] == "waiting_read"
    assert len(calls) == 1 and not r.web.downloads
    assert say(r, "else", "继续搜啊", "bob") is None
    assert say(r, "correction", LOCAL) == rid
    assert say(r, "correction", LOCAL) == rid
    if reboot:
        r.app.close()
        r.app = r.reopen()
    assert r.app.work_one(lane="chat") == rid
    view = json.loads(r.model.calls[-1]["messages"][0]["content"])
    assert "09:30" in str(view["nearby"]) and "海报" not in str(view)
    assert attachment_limit(r.model.calls[-1]) == 0
    assert names(r.model.calls[-1]) == {"recall", "attach"}
    assert "09:30" in deliver(r).text
    r.now[0] += 8000
    assert len(calls) == 1 and not r.web.downloads and not r.app.work_one()
    assert r.app.status(ROOM, ALICE, rid)["revision"] == 2 and not r.app.delivery.claim(ROOM, "desk")


@pytest.mark.parametrize(
    "body,who,reply",
    [
        (LOCAL, "bob", ""),
        ("她说" + LOCAL, ALICE, ""),
        (LOCAL, ALICE, "other"),
        ("别搜了，按我刚才贴的通知告诉我时间就行，再每周一提醒我开门", ALICE, ""),
        ("算了，先放一放", ALICE, ""),
        ("改成七个人", ALICE, ""),
    ],
)
def test_unrelated_chat_cannot_revise_an_inflight_task(gallery, body, who, reply):
    r = gallery
    provider(r, [httpx.Response(429), feed()])
    r.model.replies = [SEARCH]
    rid = run(r, REQUEST)
    assert say(r, "chat", body, who, reply_to=reply) is None
    assert r.app.status(ROOM, ALICE, rid)["revision"] == 1


def test_explicit_change_to_headcount_rechecks_original_request_and_independent_reminder(drawing):
    r = drawing
    price_pages(r)
    r.model.replies = [
        FIND,
        FIND,
        CHECK_BOTH,
        lambda: calc(
            "import re\n"
            "fees=[int(re.search('[0-9]+', item[0]['text'])[0]) for item in sources]\n"
            "[['青松馆',fees[0]*7*9//10],['白鹭馆',fees[1]*7]]",
            inputs=[result(r.model.calls[-1], k)["evidence_id"] for k in ("pine", "egret")],
            outputs=dict(PLOT, title="周六七人总价"),
        ),
        preview(r),
        pick(r),
        tools(("job", "schedule", dict(MONTH, evidence="每月4号提醒发月报"))),
        "七人青松馆378元，白鹭馆385元，省7元。",
    ]
    rid = receive(r, PRIMARY_PRICES + "另外每月4号提醒发月报")
    assert r.app.work_one(lane="chat") == rid and not r.web.calls
    assert say(r, "new", COUNT) == rid
    assert r.app.work_one() == rid
    current = json.loads(r.model.calls[1]["messages"][0]["content"])
    assert "七个人" in current["request"] and "六个人" not in current["request"]
    assert current["last_correction"] == COUNT and "schedule" in names(r.model.calls[1])
    assert len(r.web.calls) == 3 and len(r.app.jobs(ROOM, ALICE)) == 1
    assert "378元" in deliver(r).text and deliver(r).kind == "image"
    assert r.app.status(ROOM, ALICE, rid)["model_calls"] == 8
    assert not r.app.delivery.claim(ROOM, "desk")


def test_local_pivot_uses_the_issuers_notice_as_of_correction_for_context_and_recall(gallery):
    r = gallery
    calls = provider(r, [httpx.Response(429)])
    say(r, "old", "通知，10:30开门")
    r.model.replies = [
        SEARCH,
        tools(("history", "recall", {"collections": ["chat"], "query": "通知"})),
        "按你最新的通知是09:30。",
    ]
    rid = run(r, REQUEST)
    r.now[0] += 1000
    say(r, "changed", "更正通知，09:30开门")
    say(r, "reply", "通知，08:30开门", "bob")
    r.now[0] += 1000
    assert say(r, "local", LOCAL) == rid
    say(r, "tooLate", "其他通知，11:30开门")
    assert r.app.work_one() == rid
    assert len(calls) == 1 and len(r.model.calls) == 3
    context = json.loads(r.model.calls[1]["messages"][0]["content"])
    history = json.loads(
        next(m["content"] for m in r.model.calls[2]["messages"] if m.get("tool_call_id") == "history")
    )
    for items in [context["nearby"], history["items"]]:
        assert "09:30" in str(items[-1])
        assert "08:30" not in str(items) and "11:30" not in str(items)
    with r.app.store.read() as db:
        row = db.execute("SELECT anchor FROM runs WHERE id=?", (rid,)).fetchone()
    assert row[0] == r.now[0] - 2000 and "09:30" in deliver(r).text


def test_quoting_original_request_suppresses_an_external_retry(gallery):
    r = gallery
    calls = provider(r, [httpx.Response(429), feed()])
    say(r, "notice", "通知，09:30开门")
    r.model.replies = [SEARCH, "按通知，09:30开门。"]
    rid = run(r, REQUEST)
    assert say(r, "local", LOCAL, reply_to="request") == rid
    r.now[0] += 6000
    assert r.app.work_one() == rid
    assert len(calls) == 1 and "09:30" in deliver(r).text
    assert attachment_limit(r.model.calls[-1]) == 0
    assert names(r.model.calls[-1]) == {"recall", "attach"}


@pytest.mark.parametrize("revoked", [False, True])
def test_user_can_mix_chat_and_public_evidence_and_attach_original_plus_chart(gallery, drawing, revoked):
    """One real chain. Every argument after the lookup uses a handle actually observed by the model."""
    from dataclasses import replace
    from hashlib import sha256

    from .native_support import ARTICLE
    from .test_read_assets import PICTURES, confirm
    from .test_shares import ALLOW
    from .test_workbench import GRANTS, image_id

    r = drawing
    assert r is gallery
    r.app.grant(ROOM, ALICE, GRANTS | {"links.media"})
    say(r, "quote", "A17 90", who="bob")
    r.web.pages = [[replace(ARTICLE, title="A17", text="105", images=PICTURES[:1])]]

    def local_read_and_search():
        handle = result(r.model.calls[-1], "local")["evidence_id"]
        return tools(
            ("detail", "web_fetch", {"target": handle, "range": [0, 1]}),
            ("retail", "web_search", {"query": "A17 US list price", "include_media": True}),
        )

    def compute():
        current = r.model.calls[-1]
        detail = result(current, "detail")
        assert detail["data"][0]["text"] == "A17 90"
        return calc(
            "[['群内',int(inputs[0][0]['text'].split()[1])],['零售',int(inputs[1][0]['text'])]]",
            inputs=[detail["asset_id"], result(current, "retail")["evidence_id"]],
            outputs={"title": "两种报价", "unit": "元", "kind": "bar"},
        )

    def inspect_chart():
        current = r.model.calls[-1]
        # The reviewed original stays available while the new chart awaits preview.
        attach = next(t["function"] for t in current["tools"] if t["function"]["name"] == "attach")
        choices = attach["parameters"]["properties"]["asset_ids"]["items"]["enum"]
        assert choices == result(current, "retail")["asset_ids"]
        assert image_id(r) not in choices
        return tools(("see", "web_fetch", {"target": image_id(r)}))

    def select():
        current = r.model.calls[-1]
        assert current["messages"][-1]["content"][-1]["type"] == "image_url"
        original = result(current, "retail")["asset_ids"][0]
        chart = image_id(r)
        assert chart != original and result(current, "calc")["value"] == [["群内", 90], ["零售", 105]]
        return tools(("select", "attach", {"asset_ids": [original, chart]}))

    def finish():
        if revoked:
            r.app.grant(ROOM, ALICE, GRANTS)
        return "两种报价相差 15 元。"

    r.model.replies = [
        tools(("local", "recall", {"query": "A17", "collections": ["chat"]})),
        local_read_and_search,
        json.dumps(ALLOW),
        compute,
        inspect_chart,
        select,
        finish,
    ]
    rid = run(r, "查群里 A17 的报价，再查公开零售价。画一张对比图，并把商品原图和图表一起发给我。")
    assert [c[1] for c in r.web.calls] == ["A17 US list price"]
    assert r.web.downloads == [PICTURES[0]]
    assert not r.model.replies
    if revoked:
        assert r.app.status(ROOM, ALICE, rid)["state"] == "cancelled"
    else:
        assert "15" in deliver(r).text
        packet, state = confirm(r)
        assert state == "confirmed" and packet.kind == "forward_bundle" and len(packet.parts) == 2
        assert packet.parts[0][1] == sha256(r.web.files[PICTURES[0]]).hexdigest() != packet.parts[1][1]
    assert not r.app.delivery.claim(ROOM, "desk")
