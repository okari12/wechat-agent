"""Long-task checks use the real SQLite queue, clock injection and synthetic tool endpoints."""

from dataclasses import replace

import pytest

from wechat_agent.v3 import progress
from wechat_agent.v3.contracts import Message, Rejected
from wechat_agent.v3.delivery import enqueue
from wechat_agent.v3.runtime import (
    NATIVE_LEASE_MS,
    claim_run,
    read_deadline,
    renew_step,
)

from .native_support import ARTICLE, LINK, receive, tools
from .support import ALICE, ROOM, deliver

OTHER = "https://elsewhere.example.net/b"
REQUEST = f"帮我核对这两篇 {LINK} {OTHER}"
B = replace(ARTICLE, url=OTHER, text="乙文周六")
LATER = replace(B, status="restricted", text="", safe_code="rate_limited")
PAIR = tools(("a", "web_fetch", {"target": "link1"}), ("b", "web_fetch", {"target": "link2"}))
ANSWER = "甲文是周五，乙文是周六。"


def row(r, rid):
    with r.app.store.read() as db:
        return dict(db.execute(
            "SELECT r.*,w.phase,w.cutoff,w.stage,w.notice,w.quiet,n.tools,n.started,n.checkpoint "
            "FROM runs r JOIN read_runs n ON r.s=n.s AND r.id=n.run LEFT JOIN task_work w USING(s,run) "
            "WHERE r.s=? AND r.id=?", (ROOM.key, rid),
        ).fetchone())


def packets(r, rid):
    with r.app.store.read() as db:
        return [dict(v) for v in db.execute("SELECT * FROM outbox WHERE run=? ORDER BY part", (rid,))]


def tick(r):
    with r.app.store.write() as db:
        progress.tick(db, ROOM.key, r.now[0], enqueue)


def handoff(r, actor=ALICE, key="request"):
    r.model.replies.append(PAIR)
    rid = r.app.receive(ROOM, Message(key, actor, REQUEST, r.now[0], True))
    assert r.app.work_one(lane="chat") == rid
    return rid


def parked(r):
    rid = handoff(r)
    r.web.pages += [ARTICLE, LATER]
    assert r.app.work_one(lane="share") == rid
    state = row(r, rid)
    assert (state["phase"], state["stage"], state["state"]) == ("held", "material", "queued")
    assert state["checkpoint"] and state["tools"] == 2
    return rid


def finish(r, rid):
    r.web.pages.append(B)
    r.model.replies.append(ANSWER)
    assert r.app.work_one(lane="share") == rid
    assert row(r, rid)["state"] == "committed"
    assert "周六" in packets(r, rid)[0]["text"]


def notice(r, rid):
    r.now[0] += 11_000
    tick(r)
    child = row(r, rid)["notice"]
    assert child and packets(r, child)[0]["state"] == "pending"
    return child


def test_cutoff_includes_initial_queue_renew_restart_and_revision(trial):
    r = trial
    start = r.now[0]
    r.model.replies = [PAIR]
    rid = receive(r, REQUEST)
    r.now[0] += 23_000
    assert r.app.work_one(lane="chat") == rid
    assert row(r, rid)["deadline"] == start + 300_000
    with r.app.store.write() as db:
        lease = claim_run(db, r.now[0])
        assert lease["until_ms"] == r.now[0] + NATIVE_LEASE_MS
        for _ in range(3):
            r.now[0] += 40_000
            updated = renew_step(db, lease, r.now[0])
            assert updated["until_ms"] == r.now[0] + 45_000
            assert read_deadline(lease) == start + 300_000
    r.app.close()
    r.app = r.reopen()
    r.now[0] += NATIVE_LEASE_MS
    with r.app.store.write() as db:
        second = claim_run(db, r.now[0])
        assert second["id"] == rid and second["read"]["checkpoint"]
        assert second["read"]["tools"] == 2 and read_deadline(second) == start + 300_000
        with pytest.raises(Rejected, match="lease_lost"):
            renew_step(db, lease, r.now[0])
    assert r.app.amend(ROOM, rid, 1, Message("edit", ALICE, "改成只查第一篇", r.now[0], True)) == 2
    state = row(r, rid)
    assert state["phase"] == "held" and state["deadline"] == state["cutoff"] == start + 300_000
    assert state["tools"] == 2 and state["checkpoint"] is None
    r.now[0] = start + 300_000
    assert not r.app.work_one()
    assert row(r, rid)["state"] == "expired" and row(r, rid)["phase"] == "done"
    assert not r.web.calls


def test_recovery_beyond_ninety_seconds_keeps_verified_material(trial):
    r = trial
    rid = parked(r)
    r.app.close()
    r.app = r.reopen()
    r.now[0] += 196_000
    finish(r, rid)
    assert len(r.web.calls) == 3 and len(r.model.calls) == 2
    assert "周五" in str(r.model.calls[-1]["messages"])


@pytest.mark.parametrize("configured,hard,expected", [(35, 60, 35), (120, 37, 37)])
def test_host_and_authorization_cap(trial, configured, hard, expected):
    r = trial
    start = r.now[0]
    r.app.budget = replace(r.app.budget, heavy_ms=configured * 1000)
    rid = receive(r, REQUEST)
    with r.app.store.write() as db:
        db.execute("UPDATE runs SET deadline=? WHERE id=?", (start + hard * 1000, rid))
    r.now[0] += 15_000
    r.model.replies = [PAIR]
    assert r.app.work_one(lane="chat") == rid
    assert row(r, rid)["deadline"] == start + expected * 1000
    r.now[0] = start + expected * 1000
    assert not r.app.work_one()
    assert row(r, rid)["state"] == "expired" and not r.web.calls


def test_slots_across_workers_keep_chat_lane_free_and_waiting_costs_time(trial):
    r = trial
    r.app.grant(ROOM, "bob", {"history.read", "links.read", "web.search"})
    first = parked(r)
    r.now[0] += 1_000
    other = r.reopen()
    second = handoff(r, "bob", "two")
    assert row(r, second)["phase"] == "waiting"
    assert not other.work_one(lane="share") and len(r.web.calls) == 2
    chat = other.receive(ROOM, Message("hello", "cindy", "你好呀", r.now[0], True))
    r.model.replies.append("你好呀！")
    assert other.work_one(lane="chat") == chat
    assert "你好" in deliver(r).text
    r.now[0] += 20_000
    assert r.app.cancel(ROOM, ALICE, first)
    with other.store.write() as db:
        claimed = claim_run(db, r.now[0], lane="share")
        assert claimed["id"] == second and claimed["read"]["heavy"]
        assert read_deadline(claimed) - r.now[0] == 280_000
    assert row(r, first)["phase"] == "done" and row(r, second)["phase"] == "held"


@pytest.mark.parametrize(("stage", "expected"), [
    ("computed", "算出一部分结果了，完成后回复。"),
    ("prepared", "部分附件准备好了，完成后回复。"),
    ("previewed", "已读取部分内容，还在整理，完成后回复。"),
])
def test_notice_uses_only_the_verified_stage(trial, stage, expected):
    rid = parked(trial)
    with trial.app.store.write() as db:
        db.execute("UPDATE task_work SET stage=? WHERE run=?", (stage, rid))
    notice(trial, rid)
    assert deliver(trial).text == expected
    assert len(trial.model.calls) == 1


def test_single_progress_after_verified_checkpoint_and_restart(trial):
    r = trial
    rid = parked(r)
    r.now[0] += 10_999
    tick(r)
    assert not row(r, rid)["notice"]
    r.now[0] += 1
    tick(r)
    child = row(r, rid)["notice"]
    assert child and not packets(r, rid) and len(r.model.calls) == 1
    assert r.app.status(ROOM, ALICE, child)["parent"] == rid
    assert deliver(r).text == "查到一部分资料了，还在整理，完成后回复。"
    r.app.close()
    r.app = r.reopen()
    tick(r)
    assert not r.app.delivery.claim(ROOM, "desk") and row(r, rid)["notice"] == child
    with r.app.store.read() as db:
        assert db.execute("SELECT count(*) FROM events").fetchone()[0] == 1
        assert db.execute("SELECT 1 FROM trace WHERE run=? AND stage='view' AND code='activity'", (child,)).fetchone()
    finish(r, rid)
    assert packets(r, rid)[0]["part"] == 0 and "周六" in deliver(r).text


@pytest.mark.parametrize("mode", ["pending", "leased", "failed", "submitting", "uncertain", "confirmed"])
def test_terminal_wins_except_already_submitted_notice(trial, mode):
    r = trial
    rid = parked(r)
    child = notice(r, rid)
    d = r.app.delivery
    if mode in {"uncertain", "confirmed"}:
        deliver(r, "failed" if mode == "uncertain" else mode)
    if mode == "failed":
        failed = d.claim(ROOM, "desk")
        assert d.receipt(ROOM, "desk", failed.attempt, "failed") == "failed"
    if mode in {"leased", "submitting"}:
        packet = d.claim(ROOM, "desk")
        if mode == "submitting":
            assert d.begin(ROOM, "desk", packet.attempt)
    finish(r, rid)
    expect = "cancelled" if mode in {"pending", "leased"} else mode
    assert packets(r, child)[0]["state"] == expect
    if mode == "leased":
        assert not d.begin(ROOM, "desk", packet.attempt)
    if mode == "submitting":
        d.receipt(ROOM, "desk", packet.attempt, "confirmed")
        assert packets(r, child)[0]["state"] == "confirmed"
    assert "周六" in deliver(r).text and not d.claim(ROOM, "desk")


@pytest.mark.parametrize("when", ["before", "pending", "leased", "confirmed"])
def test_manual_progress_read_suppresses_auto_and_never_calls_model(trial, when):
    r = trial
    rid = parked(r)
    ref = ""
    if when != "before":
        child = notice(r, rid)
        if when == "leased":
            packet = r.app.delivery.claim(ROOM, "desk")
        if when == "confirmed":
            deliver(r)
            ref = packets(r, child)[0]["id"]
    ask = receive(r, "到哪了？", "status", reply_to=ref)
    assert r.app.status(ROOM, ALICE, ask)["parent"] == rid
    assert row(r, rid)["quiet"]
    if when == "leased":
        assert not r.app.delivery.begin(ROOM, "desk", packet.attempt)
    assert deliver(r).text == "查到一部分资料了，还在整理。"
    r.now[0] += 15_000
    tick(r)
    assert not r.app.delivery.claim(ROOM, "desk")
    assert len(r.model.calls) == 1 and len(r.web.calls) == 2
    finish(r, rid)


@pytest.mark.parametrize("when", ["pending", "leased", "submitting"])
def test_stop_is_an_immediate_fence_for_execution_and_pending_progress(trial, when):
    r = trial
    rid = parked(r)
    child = notice(r, rid)
    d = r.app.delivery
    if when != "pending":
        packet = d.claim(ROOM, "desk")
        if when == "submitting":
            assert d.begin(ROOM, "desk", packet.attempt)
    control = receive(r, "停一下", "halt", reply_to="request")
    assert r.app.status(ROOM, ALICE, control)["parent"] == rid
    assert row(r, rid)["state"] == "cancelled" and not row(r, rid)["checkpoint"]
    if when == "submitting":
        assert packets(r, child)[0]["state"] == "submitting"
        assert d.receipt(ROOM, "desk", packet.attempt, "confirmed") == "confirmed"
    else:
        assert packets(r, child)[0]["state"] == "cancelled"
        if when == "leased":
            assert not d.begin(ROOM, "desk", packet.attempt)
    assert "停止" in deliver(r).text
    r.now[0] += 17_000
    assert not r.app.work_one() and not d.claim(ROOM, "desk")
    assert len(r.web.calls) == 2 and not packets(r, rid)
    assert len(r.model.calls) == 1


@pytest.mark.parametrize("mode", ["pending", "leased", "submitting", "confirmed"])
def test_late_stop_reports_exact_delivery_state(trial, mode):
    r = trial
    rid = parked(r)
    r.now[0] += 6_000
    finish(r, rid)
    d = r.app.delivery
    if mode in {"leased", "submitting"}:
        packet = d.claim(ROOM, "desk")
        if mode == "submitting":
            assert d.begin(ROOM, "desk", packet.attempt)
    if mode == "confirmed":
        deliver(r)
    ctrl = receive(r, "停一下", "stop", reply_to="request")
    assert r.app.status(ROOM, ALICE, ctrl)["parent"] == rid
    if mode == "leased":
        assert not d.begin(ROOM, "desk", packet.attempt)
    if mode == "submitting":
        assert d.receipt(ROOM, "desk", packet.attempt, "confirmed") == "confirmed"
    reply = deliver(r).text
    if mode == "confirmed":
        assert "确认送达" in reply and "取消" not in reply
    elif mode == "submitting":
        assert "还不能确认" in reply and "取消" not in reply
    else:
        assert "取消" in reply and packets(r, rid)[0]["state"] == "cancelled"


@pytest.mark.parametrize("phase", ["before_claim", "before_begin"])
def test_delivery_rechecks_parent_even_without_a_terminal_transition(trial, phase):
    r = trial
    rid = parked(r)
    child = notice(r, rid)
    d = r.app.delivery
    if phase == "before_begin":
        packet = d.claim(ROOM, "desk")
    # Manual clarification hold keeps the original run active, but a notice would be stale.
    with r.app.store.write() as db:
        db.execute("INSERT INTO clarification_holds VALUES(?,?,?)", (ROOM.key, rid, child))
    if phase == "before_begin":
        assert not d.begin(ROOM, "desk", packet.attempt)
    else:
        assert d.claim(ROOM, "desk") is None
    assert packets(r, child)[0]["state"] == "cancelled"


@pytest.mark.parametrize("prefix", ["event:", "join:", "auto-share:", "follow:", "ambient:"])
def test_silent_without_material_or_explicit_request(trial, prefix):
    r = trial
    rid = handoff(r)
    r.now[0] += 12_000
    tick(r)
    assert not row(r, rid)["notice"]
    if prefix != "event:":
        with r.app.store.write() as db:
            db.execute("UPDATE runs SET request_key=? WHERE id=?", (prefix + "other", rid))
            db.execute("UPDATE task_work SET stage='material' WHERE run=?", (rid,))
    tick(r)
    assert not row(r, rid)["notice"] and not r.app.delivery.claim(ROOM, "desk")


def test_foreign_quoted_request_cannot_cancel_own_or_others_task(trial):
    r = trial
    r.app.grant(ROOM, "bob", {"links.read", "web.search"})
    first = parked(r)
    second = handoff(r, "bob", "two")
    ctrl = receive(r, "停一下", "foreign", reply_to="two")
    assert r.app.status(ROOM, ALICE, ctrl)["parent"] is None
    assert "自己的原请求" in deliver(r).text
    assert row(r, first)["phase"] == "held" and row(r, second)["phase"] == "waiting"


def test_cancel_during_external_call_blocks_next_operation_and_final(trial):
    r = trial
    rid = handoff(r)

    def interrupt():
        receive(r, "停一下", "stop")
        return ARTICLE

    r.web.pages += [interrupt, B]
    assert r.app.work_one(lane="share") == rid
    assert row(r, rid)["state"] == "cancelled"
    assert len(r.web.calls) == 1 and len(r.model.calls) == 1
    assert "停止" in deliver(r).text and not packets(r, rid)


def test_explicit_authority_change_while_parked_discards_work_and_notice(trial):
    r = trial
    rid = parked(r)
    child = notice(r, rid)
    r.app.grant(ROOM, ALICE, set())
    assert not r.app.delivery.claim(ROOM, "desk")
    assert not r.app.work_one()
    assert row(r, rid)["state"] == "cancelled"
    assert packets(r, child)[0]["state"] == "cancelled" and len(r.web.calls) == 2


def test_ambiguous_same_owner_needs_quote_then_releases_other_task(trial):
    r = trial
    first = receive(r, REQUEST, "one")
    second = receive(r, REQUEST, "two")
    r.model.replies = [PAIR, PAIR]
    assert r.app.work_one(lane="chat") == first
    assert r.app.work_one(lane="chat") == second
    assert row(r, first)["phase"] == "held" and row(r, second)["phase"] == "waiting"
    receive(r, "到哪了", "ask")
    assert "引用" in deliver(r).text
    receive(r, "停一下", "stop")
    assert "暂停" in deliver(r).text
    assert not r.app.work_one(lane="share") and not r.web.calls
    receive(r, "停一下", "specific", reply_to="one")
    assert "停止" in deliver(r).text and row(r, first)["state"] == "cancelled"
    r.web.pages.append(ARTICLE)
    finish(r, second)
    assert len(r.web.calls) == 2


def test_late_evidence_and_timer_use_real_workers(trial, monkeypatch):
    from threading import Event

    from wechat_agent.v3.service import workers

    r = trial
    rid = handoff(r)
    r.now[0] += 12_000
    tick(r)
    assert not row(r, rid)["notice"]
    r.web.pages += [ARTICLE, LATER]
    assert r.app.work_one(lane="share") == rid
    checked = Event()
    real = progress.tick

    def check(*args):
        real(*args)
        checked.set()

    monkeypatch.setattr(progress, "tick", check)
    with workers(r.app, ROOM, interval=0.02):
        assert checked.wait(timeout=3)
    assert row(r, rid)["notice"] and "查到一部分资料" in deliver(r).text
    assert len(r.model.calls) == 1 and len(r.web.calls) == 2


@pytest.mark.parametrize("failure", ["connection", "budget", "selection"])
def test_resume_refuses_changed_binding_spent_budget_or_stale_selection_before_io(trial, failure):
    import json

    from wechat_agent.v3 import quota

    r = trial
    rid = parked(r)
    with r.app.store.write() as db:
        if failure == "connection":
            db.execute("UPDATE read_runs SET connection='different' WHERE run=?", (rid,))
        elif failure == "budget":
            limits = quota.limits(db, ROOM.key, r.app.budget)
            quota.configure(db, ROOM.key, r.app.budget, **dict(limits, max_calls=1))
        else:
            raw = db.execute("SELECT checkpoint FROM read_runs WHERE run=?", (rid,)).fetchone()[0]
            checkpoint = json.loads(raw)
            checkpoint["extensions"]["workspace"]["chosen"] = ["expired-asset"]
            db.execute("UPDATE read_runs SET checkpoint=? WHERE run=?", (json.dumps(checkpoint), rid))
    r.now[0] += 6000
    assert r.app.work_one(lane="share") == rid
    assert len(r.web.calls) == 2 and len(r.model.calls) == 1
    expected = {"connection": "service_unavailable", "budget": "budget_exhausted", "selection": "invalid_asset"}
    assert row(r, rid)["reason"] == expected[failure]


def test_unknown_second_request_not_reissued_after_worker_lost(trial):
    class WorkerLost(BaseException):
        pass

    def lost():
        raise WorkerLost()

    r = trial
    rid = handoff(r)
    r.web.pages += [ARTICLE, lost]
    with pytest.raises(WorkerLost):
        r.app.work_one(lane="share")
    r.app.close()
    r.app = r.reopen()
    r.now[0] += 2 * NATIVE_LEASE_MS + 1
    r.model.replies += ["第一篇说周五。"]
    assert r.app.work_one(lane="share") == rid
    assert "result_unknown" in str(r.model.calls[-1]) and len(r.web.calls) == 2
    assert row(r, rid)["phase"] == "done"


def test_revision_suppresses_queued_notice_and_does_not_issue_another(trial):
    r = trial
    rid = parked(r)
    child = notice(r, rid)
    correction = Message("fix", ALICE, "对比一下日期，" + REQUEST, r.now[0], True)
    assert r.app.amend(ROOM, rid, 1, correction) == 2
    assert packets(r, child)[0]["state"] == "cancelled" and row(r, rid)["stage"] == ""
    r.model.replies += [PAIR]
    r.web.pages += [ARTICLE, LATER]
    assert r.app.work_one(lane="share") == rid
    assert row(r, rid)["stage"] == "material"
    tick(r)
    assert row(r, rid)["notice"] == child and len(packets(r, child)) == 1
    assert not r.app.delivery.claim(ROOM, "desk")


def test_ordinary_chat_keeps_original_budget_and_no_heavy_slot(trial):
    r = trial
    rid = receive(r, "你好")
    with r.app.store.write() as db:
        task = claim_run(db, r.now[0])
        assert task["id"] == rid and not task["read"]["heavy"]
        assert read_deadline(task) == r.now[0] + 90_000
    assert row(r, rid)["phase"] == "light"


def test_expired_notification_does_not_turn_into_a_second_one(trial):
    r = trial
    rid = parked(r)
    child = notice(r, rid)
    r.now[0] += progress.NOTICE_TTL
    assert not r.app.delivery.claim(ROOM, "desk")
    tick(r)
    assert packets(r, child)[0]["state"] == "expired" and row(r, rid)["notice"] == child
    finish(r, rid)
    assert "周六" in deliver(r).text


def test_committed_changes_keep_receipt_but_not_unsent_media(trial):
    r = trial
    rid = parked(r)
    r.now[0] += 6000
    finish(r, rid)
    with r.app.store.write() as db:
        db.execute("UPDATE runs SET reason='batch' WHERE id=?", (rid,))
        db.execute("UPDATE outbox SET text='已保存两条提醒。' WHERE run=?", (rid,))
        enqueue(db, ROOM.key, rid, r.now[0], "图表", "synthetic.png", part=1, kind="image")
    receive(r, "停一下", "stop", reply_to="request")
    assert [p["state"] for p in packets(r, rid)] == ["pending", "cancelled"]
    assert "已保存两条提醒" in deliver(r).text
    assert "已提交的操作仍然生效" in deliver(r).text


def test_manual_status_before_upgrade_stays_quiet_after_promotion(trial):
    r = trial
    rid = receive(r, REQUEST)
    ask = receive(r, "到哪了", "ask")
    assert r.app.status(ROOM, ALICE, ask)["parent"] == rid
    assert "还没有可确认" in deliver(r).text
    r.model.replies.append(PAIR)
    r.web.pages += [ARTICLE, LATER]
    assert r.app.work_one(lane="chat") == rid
    assert r.app.work_one(lane="share") == rid
    r.now[0] += 11_000
    tick(r)
    assert row(r, rid)["quiet"] and not row(r, rid)["notice"]
    assert not r.app.delivery.claim(ROOM, "desk")


def test_scheduled_work_never_announces_progress(trial):
    from wechat_agent.v3.runtime import reserve_work

    from .test_job_tasks import CAPS, change, current, request

    r = trial
    r.app.grant(ROOM, ALICE, CAPS)
    change(r, **request(r))
    r.now[0] = current(r).next_at
    assert r.app.register_due() == 1
    with r.app.store.write() as db:
        lease = claim_run(db, r.now[0])
        assert lease["job"] and reserve_work(db, lease, r.now[0], 300_000)
        db.execute("UPDATE task_work SET stage='computed', quiet=0 WHERE run=?", (lease["id"],))
    r.now[0] += 11_000
    tick(r)
    assert not row(r, lease["id"])["notice"] and not r.app.delivery.claim(ROOM, "desk")


def test_concurrent_timer_writers_cannot_emit_duplicate_notices(trial):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    r = trial
    rid = parked(r)
    other = r.reopen()
    both = Barrier(2, timeout=3)
    r.now[0] += 11_000

    def issue(app):
        both.wait()
        with app.store.write() as db:
            progress.tick(db, ROOM.key, r.now[0], enqueue)

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(issue, (r.app, other)))
    assert len(packets(r, row(r, rid)["notice"])) == 1
    assert "一部分资料" in deliver(r).text
    assert not other.delivery.claim(ROOM, "desk")


def test_another_member_can_chat_during_an_active_share_call(trial):
    r = trial
    rid = handoff(r)
    other = r.reopen()

    def interleave():
        assert row(r, rid)["state"] == "running" and row(r, rid)["phase"] == "held"
        chat = other.receive(ROOM, Message("hi", "bob", "你好", r.now[0], True))
        assert other.work_one(lane="chat") == chat
        assert "你好" in deliver(r).text
        return ARTICLE

    r.model.replies.append("你好！")
    r.web.pages.append(interleave)
    finish(r, rid)
    assert len(r.web.calls) == 2


def test_final_before_first_timer_does_not_enqueue_progress(trial):
    r = trial
    rid = parked(r)
    r.now[0] += 10_999
    finish(r, rid)
    r.now[0] += 1
    tick(r)
    assert row(r, rid)["notice"] is None
    assert "周六" in deliver(r).text and not r.app.delivery.claim(ROOM, "desk")


def test_replayed_input_returns_parent_and_not_the_progress_child(trial):
    r = trial
    accepted = r.now[0]
    rid = parked(r)
    child = notice(r, rid)
    duplicate = Message("request", ALICE, REQUEST, accepted, True)
    assert r.app.receive(ROOM, duplicate) == rid != child
    assert len(r.model.calls) == 1


def test_lost_worker_rechecks_latest_authorized_deadline(trial):
    r = trial
    r.app.budget = replace(r.app.budget, heavy_ms=60_000)
    rid = handoff(r)
    with r.app.store.write() as db:
        current = claim_run(db, r.now[0])
        assert read_deadline(current) == r.now[0] + 60_000
    r.app.close()
    r.app = r.reopen()
    r.now[0] += NATIVE_LEASE_MS
    with r.app.store.write() as db:
        claimed = claim_run(db, r.now[0])
        assert claimed["id"] == rid
        assert claimed["until_ms"] == read_deadline(claimed) == r.now[0] + 15_000
        assert renew_step(db, claimed, r.now[0])["until_ms"] == claimed["until_ms"]
