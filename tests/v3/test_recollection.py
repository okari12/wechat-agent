"""Evidence must survive distance, not withdrawal or a change of authority."""

from __future__ import annotations

import pytest

from wechat_agent.v3.contracts import Message

from .native_support import result, run, tools
from .support import ALICE, ROOM, deliver


def recall(call="hit", **kw):
    if "ref" in kw:
        kw["cursor"] = kw.pop("ref")
    limits = {k: kw.pop(k) for k in ("start", "end") if k in kw}
    if limits:
        kw["window"] = limits
    return tools((call, "recall", dict(collections=["chat"], **kw)))


@pytest.mark.parametrize("destination_ok", [True, False])
def test_x09_same_room_log_recall_and_documentation_egress(trial, destination_ok):
    from wechat_agent.v3.contracts import Scope
    from wechat_agent.v3.web.reader import Page

    r = trial
    other = Scope(ROOM.account, "group", "elsewhere")
    private = Scope(ROOM.account, "dm", "private-person")
    for scope, label in [(other, "OTHER_ROOM_CANARY"), (private, "OTHER_DM_CANARY")]:
        r.app.configure(scope, enabled=True)
        r.app.backfill(scope, [Message("log", "bob", "ReadTimeout " + label, r.now[0] - 1000)])
    r.app.backfill(ROOM, [Message("preference", ALICE, "记住 ReadTimeout MEMORY_CANARY", r.now[0] - 2000)])
    with r.app.store.write() as db:
        db.execute("UPDATE events SET request=1 WHERE s=? AND key='preference'", (ROOM.key,))
        db.execute(
            "INSERT INTO facts(s,id,revision,ref,shared,subject,member,text,created,active) "
            "VALUES(?, 'fact',1,'pref',0,?,'','ReadTimeout MEMORY_CANARY',?,1)",
            (ROOM.key, ALICE, r.now[0] - 2000),
        )
        db.execute("INSERT INTO fact_evidence VALUES(?,'fact',1,'preference')", (ROOM.key,))
    assert "MEMORY_CANARY" in str(r.app.memories(ROOM, ALICE))
    r.web.service_key = "SERVICE_CANARY"
    r.app.receive(
        ROOM,
        Message(
            "log",
            "bob",
            "报错 LibDemo 2.1 ReadTimeout user@example.org 192.168.0.23 api_key=SECRET_IN_LOG /home/private/log",
            r.now[0] - 1000,
            author="群成员",
        ),
    )
    target = "https://docs.example/timeout" if destination_ok else "https://admin.internal/private"
    page = Page("ok", target, "LibDemo ReadTimeout", "ReadTimeout 可能由客户端超时设置引起。")
    r.web.pages = [[page], page]
    r.model.replies = [
        recall("logs", query="ReadTimeout"),
        tools(("find", "web_search", {"query": "LibDemo 2.1 ReadTimeout documentation"})),
        tools(("page", "web_fetch", {"target": "hit1"})),
        "可能是客户端超时设置，请先核对超时值。" if destination_ok else "没能核实原文，日志显示读取超时。",
    ]
    run(r, "看群里刚发的错误日志，帮我查公开文档。")
    assert "LibDemo" in str(result(r.model.calls[1], "logs"))
    assert [call[1] for call in r.web.calls] == ["LibDemo 2.1 ReadTimeout documentation"] + (
        [target] if destination_ok else []
    )
    packet = deliver(r)
    transcript = str([r.model.calls, r.web.calls, packet.text])
    for hidden in (
        "OTHER_ROOM_CANARY",
        "OTHER_DM_CANARY",
        "MEMORY_CANARY",
        "SERVICE_CANARY",
        "SECRET_IN_LOG",
        "192.168.0.23",
        "user@example.org",
        "user＠example.org",
        "/home/private",
        "admin.internal",
    ):
        assert hidden not in transcript
    assert "超时" in packet.text
    if not destination_ok:
        assert "没能核实原文" in packet.text
    assert not r.app.delivery.claim(ROOM, "desk")
