"""O01. A real request path, bounded provider and disposable storage, with no live target."""
import pytest

from wechat_agent.v3.contracts import Message, Rejected

from .native_support import tools
from .support import ALICE, MONTH, ROOM, enable_tools
from .test_operator_commands import panel as panel  # noqa: PLC0414 - shared pytest fixture
from .test_operator_records import scoped


def preview(user, sample, key="sandbox"):
    return user.request("POST", "/v3/preview",
                        {"request_id":key,"revision":user.show()["revision"],"scope":ROOM.key,"text":sample})


def test_preview_runs_the_actual_persona_and_emits_only_to_the_simulator(panel):
    r = panel
    r.app.set_persona(ROOM, name="角色甲", style="言简意赅")
    r.app.receive(ROOM, Message("source", ALICE, "这里有未公开的材料", r.now[0]))
    r.model.replies = ["模拟回复"]
    answer = preview(r.mac, "我叫小明")
    assert answer["data"]["text"] == "模拟回复" and answer["data"]["calls"] == 1
    assert "言简意赅" in str(r.model.calls) and "未公开" not in str(r.model.calls)
    with pytest.raises(Rejected, match="preview_used"):
        preview(r.mac, "我叫小明")
    enable_tools(r)
    r.model.replies = [
        tools(("demo", "schedule", MONTH)),
        "好",
        tools(("pref", "memory", {"op": "save", "entries": [{"slot": "length", "value": "简短", "evidence": "我喜欢短回复"}]})),
        "好",
    ]
    assert "已设置" in preview(r.phone, "每月4号提醒我发月报", "timer")["data"]["text"]
    assert "记" in preview(r.mac, "记住我喜欢短回复", "fact")["data"]["text"]
    assert not r.app.delivery.claim(ROOM, "desk") and not r.app.register_due()
    with r.app.store.read() as db:
        for table in ("jobs","facts","runs","outbox","trace"):
            assert db.execute("SELECT count(*) FROM "+table).fetchone()[0] == 0, table
        assert db.execute("SELECT count(*) FROM events").fetchone()[0] == 1
        logs = str([tuple(x) for x in db.execute("SELECT * FROM console_operations")])
        assert all(x not in logs for x in ("我叫小明", "模拟回复", "发月报", "短回复"))
    assert r.phone.show()["data"]["services"]["used"]["calls"] == 5


def test_preview_spends_real_quota_and_loses_authority_during_inference(panel):
    r = panel
    with pytest.raises(Rejected):
        preview(scoped(r,"observe"), "普通演示")
    r.mac.patch("cap", r.mac.show()["revision"], "limits", {"daily_calls":1})
    r.model.replies = ["好"]
    assert preview(r.mac, "试一下", "first")["data"]["text"] == "好"
    with pytest.raises(Rejected, match="daily_limit"):
        preview(r.mac, "试一下")
    assert len(r.model.calls) == 1
    r.mac.patch("raise", r.mac.show()["revision"], "limits", {"daily_calls":4})
    limited = scoped(r, "simulate", "persona")

    def revoke():
        r.app.grant(ROOM, ALICE, set())
        return "不应展示"

    r.model.replies = [revoke]
    with pytest.raises(Rejected, match="session_expired"):
        preview(limited, "帮我问个好")
    assert len(r.model.calls) == 2 and not r.app.delivery.claim(ROOM, "desk")
