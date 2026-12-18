import json

import pytest

from wechat_agent.v3.agent import Kernel, Skill, parse
from wechat_agent.v3.app import Message, Scope
from wechat_agent.v3.contracts import Rejected
from evals.v3.scenarios import MONDAY, MONTHLY
from wechat_agent.v3.calendar import stamp

from .support import MONTH, ROOM, ALICE, ask, deliver


@pytest.mark.parametrize("raw", [
    '[]', 'null', '42', 'invalid', '{"action":"list","action":"create"}',
    '{"a": {"count":1,"count":2}}', '{"key":NaN}', '{"key":1e500}', '{"x":"\\ud800"}',
])
def test_invalid_decisions_rejected(raw):
    with pytest.raises(Rejected):
        parse(raw)


def test_catalog_late_skill_and_disabled_action():
    skills = tuple(Skill(f"cap{i}", f"description {i}", (f"op{i}",), f"details {i}") for i in range(10))
    kernel = Kernel(skills)
    calls = []

    def call(stage, instructions, context):
        calls.append(instructions)
        if len(calls) == 1:
            return '{"action":"open_skill","name":"cap9"}'
        return '{"action":"op9"}'

    result = kernel.decide({"request": "换个说法"}, {s.name for s in skills}, call)
    assert result.value == {"action": "op9"} and result.mounted == ("cap9",)
    assert "details 9" not in calls[0] and "details 9" in calls[1]
    with pytest.raises(Rejected, match="denied"):
        kernel.decide({}, {"cap1"}, call)


def test_duplicate_replay_and_stale_ref_dont_change_jobs(rig):
    ask(rig, "m1", MONTHLY, MONTH)
    deliver(rig)
    job, = rig.app.jobs(ROOM, ALICE)
    ask(rig, "m2", MONTHLY, MONTH)
    assert "重复" in deliver(rig).text
    assert rig.app.jobs(ROOM, ALICE) == [job]
    for action, state in [("pause", "paused"), ("resume", "active")]:
        current, = rig.app.jobs(ROOM, ALICE)
        ask(rig, action, "修改日程", {"action": action, "ref": current.ref})
        deliver(rig)
        assert rig.app.jobs(ROOM, ALICE)[0].state == state
    ask(rig, "old", "取消", {"action": "cancel", "ref": job.ref})
    assert "变更" in deliver(rig).text
    current, = rig.app.jobs(ROOM, ALICE)
    ask(rig, "del", "取消", {"action": "cancel", "ref": current.ref})
    assert "取消" in deliver(rig).text
    assert not rig.app.jobs(ROOM, ALICE)
    rig.now[0] = current.next_at
    assert rig.app.register_due() == 0


def test_cross_member_cannot_use_visible_ref(rig):
    ask(rig, "m", MONTHLY, MONTH)
    deliver(rig)
    job, = rig.app.jobs(ROOM, ALICE)
    ask(rig, "x", "取消", {"action": "cancel", "ref": job.ref}, actor="bob")
    assert rig.app.jobs(ROOM, ALICE) == [job]
    assert job.ref not in json.dumps(rig.model.calls[-1], ensure_ascii=False)


@pytest.mark.parametrize("scope", [Scope("b", "group", "a"), Scope("account", "group", "b"),
                                  Scope("account", "dm", "a")])
def test_same_event_key_other_scope_and_actor_do_not_share(rig, scope):
    rig.app.configure(scope, enabled=True)
    rig.app.backfill(scope, [Message("same", ALICE, "other scope", stamp(MONDAY))])
    rig.app.backfill(ROOM, [Message("same", ALICE, "current scope", stamp(MONDAY))])
    rig.model.replies.extend([{"action": "report", "period": "previous_week"}, {}])
    run = rig.app.receive(ROOM, Message("r", ALICE, "总结上周", rig.now[0], True))
    assert rig.app.work_one() == run
    assert "other scope" not in str(rig.model.calls[-1])
    assert rig.app.report(scope, run) is None
    assert rig.app.delivery.claim(scope, "desk") is None


def test_plain_text_only_fallback_after_render_error(rig):
    def missing_font(*args):
        raise OSError("internal/path")

    rig.app.renderer = missing_font
    rig.model.replies.extend([{"action": "report", "period": "previous_week", "format": "image"}, {}])
    rig.app.backfill(ROOM, [Message("same", ALICE, "资料", stamp(MONDAY))])
    run = rig.app.receive(ROOM, Message("r", ALICE, "上周群报", rig.now[0], True))
    assert rig.app.work_one() == run
    reply = deliver(rig)
    assert "文字版" in reply.text and "internal" not in reply.text
    assert reply.kind == "text" and not reply.asset
    status = rig.app.status(ROOM, ALICE, run)
    assert status["outcome"] == "confirmed"
    assert [t["code"] for t in status["trace"] if t["stage"] == "render"] == ["render_failed"]
    assert "internal" not in str(status)


def test_real_png_and_confirmed_report_theme_change(rig):
    image = pytest.importorskip("PIL.Image")
    from pathlib import Path
    from wechat_agent.v3.render import FONTS
    if not any(Path(p).is_file() for p in FONTS):
        pytest.skip("CJK font required")
    rig.app.backfill(ROOM, [Message("a", ALICE, "周五校对", stamp(MONDAY))])
    rig.model.replies.extend([{"action": "report", "period": "previous_week", "format": "image"},
                              {"topics": [{"title": "校对", "body": "一起完成校对", "refs": [1]}]}])
    run = rig.app.receive(ROOM, Message("r", ALICE, "上周群报", rig.now[0], True))
    assert rig.app.work_one() == run
    original = deliver(rig)
    rerender = ask(rig, "again", "换个风格", {"action": "render", "theme": "ink"})
    second = deliver(rig)
    assert rig.app.report(ROOM, run) == rig.app.report(ROOM, rerender)
    assert original.kind == second.kind == "image"
    pngs = [rig.app.store.root / p.asset for p in [original, second]]
    assert pngs[0].read_bytes() != pngs[1].read_bytes()
    for png in pngs:
        with image.open(png) as im:
            assert im.size[0] == 1080 and im.size[1] > 1080
            im.verify()
    assert len(rig.model.calls) == 3


def test_user_can_cancel_own_run_but_not_another_member(rig):
    run = rig.app.receive(ROOM, Message("m", ALICE, MONTHLY, rig.now[0], True))
    assert not rig.app.cancel(ROOM, "bob", run)
    assert rig.app.cancel(ROOM, ALICE, run)
    assert rig.app.work_one() is None
    assert not rig.model.calls and not rig.app.jobs(ROOM, ALICE)


def test_unauthorized_grant_change_does_not_drop_unrelated_user_work(rig):
    run = rig.app.receive(ROOM, Message("m", ALICE, MONTHLY, rig.now[0], True))
    rig.app.grant(ROOM, "bob", {"history.read"})
    rig.model.replies.append(MONTH)
    assert rig.app.work_one() == run
    assert len(rig.app.jobs(ROOM, ALICE)) == 1


def test_unavailable_media_not_counted_as_text_and_tabs_are_not_messages(rig):
    rows = [Message(str(i), ALICE, text, stamp(MONDAY)) for i, text in enumerate(["\t\n", "  /旧入口", "正文"])]
    rig.app.backfill(ROOM, rows)
    rig.model.replies.extend([{"action": "report", "period": "previous_week"}, {}])
    run = rig.app.receive(ROOM, Message("r", ALICE, "总结上周", rig.now[0], True))
    rig.app.work_one()
    assert rig.app.report(ROOM, run)["total"] == 1
