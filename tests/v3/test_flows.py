"""Exercise all three flows through the real database with synthetic model responses."""
from datetime import timedelta

from evals.v3.scenarios import FRIDAY, MONDAY, MONTHLY, WEEKLY, history
from wechat_agent.v3.app import Message
from wechat_agent.v3.scheduling.calendar import display, stamp

from .support import ALICE, ANALYSIS, MONTH, ROOM, WEEK, ask, bind, deliver


def test_create_edit_skip_and_restart_no_inference_on_due(rig):
    run = ask(rig, "m", MONTHLY, MONTH)
    app = rig.app
    assert app.receive(ROOM, Message("m", ALICE, MONTHLY, rig.now[0], addressed=True)) == run
    assert app.work_one() is None
    assert "2027-01-04 09:00" in deliver(rig).text
    job, = app.jobs(ROOM, ALICE)
    ask(rig, "edit", "改五号吧", {"action": "edit", "ref": job.ref, "changes": {"day": 5}})
    assert "2027-01-05 09:00" in deliver(rig).text
    current, = app.jobs(ROOM, ALICE)
    assert current.id == job.id and current.revision == 2
    ask(rig, "skip", "下个月那次跳过", {"action": "skip", "ref": current.ref})
    assert "2027-02-05 09:00" in deliver(rig).text
    rig.now[0] = app.jobs(ROOM, ALICE)[0].next_at
    calls = len(rig.model.calls)
    assert app.register_due() == 1
    app.close()
    rig.app = rig.reopen()
    assert rig.app.register_due() == 0
    assert "发月报" in deliver(rig).text
    assert rig.app.delivery.claim(ROOM, "desk") is None
    assert display(rig.app.jobs(ROOM, ALICE)[0].next_at) == "2027-03-05 09:00"
    assert len(rig.model.calls) == calls


def test_weekly_report_recovers_due_but_uses_scheduled_cutoff(rig):
    ask(rig, "w", WEEKLY, WEEK)
    deliver(rig)
    at = stamp(FRIDAY)
    for idx, t in enumerate([stamp(MONDAY + timedelta(days=7)), at - 1, at, at + 1]):
        rig.app.receive(ROOM, Message("n" + str(idx), "bob", "校对", t))
    rig.now[0] = at + 600_000
    assert rig.app.register_due() == 1
    rig.app.close()
    rig.app = rig.reopen()
    rig.model.replies.append(ANALYSIS)
    request = rig.app.work_one()
    report = rig.app.report(ROOM, request)
    assert report["end"] == at and report["total"] == 2
    assert rig.app.register_due() == 0
    assert rig.app.work_one() is None
    assert deliver(rig).kind in ("image", "text")


def test_report_and_render_reuse_frozen_snapshot(rig):
    rig.app.backfill(ROOM, (Message(*m) for m in history(True)))
    bind(rig.app, ROOM, ALICE, "report", {"action": "report", "period": "previous_week", "format": "text"})
    rig.model.replies.extend([ANALYSIS])
    run = rig.app.receive(ROOM, Message("report", ALICE, "总结上周", rig.now[0], addressed=True))
    assert rig.app.work_one() == run
    assert "4200" in deliver(rig).text
    first = rig.app.report(ROOM, run)
    assert first["total"] == 4200
    rig.app.backfill(ROOM, [Message("late", "bob", "补录", stamp(MONDAY))])
    second = ask(rig, "render", "把刚才总结做成长图", {"action": "render", "theme": "paper"})
    assert first == rig.app.report(ROOM, second)
    assert len(rig.model.calls) == 1
    deliver(rig)


def test_no_writes_for_unauthorized_or_forged_target(rig):
    rig.app.grant(ROOM, "bob", set(), denied={"schedule.repeat"})
    ask(rig, "other", MONTHLY, MONTH, "bob")
    assert not rig.app.jobs(ROOM, "bob")
    ask(rig, "forged", MONTHLY, dict(MONTH, target="other"))
    assert not rig.app.jobs(ROOM, ALICE)


def test_ambiguous_receipt_is_never_retried(rig):
    ask(rig, "m", MONTHLY, MONTH)
    row = rig.app.delivery.claim(ROOM, "desk")
    assert rig.app.delivery.begin(ROOM, "desk", row.attempt)
    rig.now[0] += 200_000
    assert rig.app.delivery.claim(ROOM, "desk") is None
    assert rig.app.delivery.receipt(ROOM, "desk", row.attempt, "confirmed") == "confirmed"
    assert rig.app.delivery.receipt(ROOM, "desk", row.attempt, "uncertain") == "confirmed"


def test_claim_churn_stops_after_three(rig):
    ask(rig, "m", MONTHLY, MONTH)
    attempts = 0
    for _ in range(1042):
        row = rig.app.delivery.claim(ROOM, "desk")
        if row:
            attempts += 1
            rig.now[0] += 65_000
    assert attempts == 3


def test_monthly_confirmation_fits_on_a_phone_and_separates_the_reference(rig):
    ask(rig, "monthly", "每个月4号提醒发月报", MONTH)
    lines = deliver(rig).text.splitlines()
    job, = rig.app.jobs(ROOM, ALICE)
    assert any("本群" in line for line in lines) and any("北京时间" in line for line in lines)
    assert "发月报" in lines[0] and "已设置" in lines[0]
    assert any("每月4号 09:00" in line for line in lines)
    assert any("2027-01-04 09:00" in line for line in lines)
    assert lines[-1] == "编号 " + job.id[:6]
    assert all(len(line) <= 24 for line in lines)
