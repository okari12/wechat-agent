"""Keep a rare decision visible among repeats without pulling in evidence outside the snapshot."""

import json

from evals.v3.scenarios import MONDAY
from wechat_agent.v3.contracts import Message
from wechat_agent.v3.reporting.reports import Evidence, select
from wechat_agent.v3.scheduling.calendar import stamp

from .support import ALICE, ROOM, bind


def analyze(rig, key="report", *, scope=ROOM, period="previous_week", **kw):
    bind(rig.app, scope, ALICE, key, {"action": "report", "period": period, **kw})
    rig.model.replies.extend([{}])
    run = rig.app.receive(scope, Message(key, ALICE, "总结一下", rig.now[0], True))
    assert rig.app.work_one() == run
    messages = json.loads(rig.model.calls[-1]["messages"][0]["content"])
    return rig.app.report(scope, run), messages


def test_sparse_speaker_is_not_drowned_out_in_one_busy_hour():
    entries = [Evidence(str(i), "bob" if i in (2, 7, 13) else "other", "收到", stamp(MONDAY) + i) for i in range(200)]
    sample = select(entries, limit=8)
    assert sample.total == 200 and sample.people == 2 and len(sample.rows) == 8
    assert {m.actor for m in sample.rows} == {"bob", "other"}
    assert [r.at for r in sample.rows] == sorted(r.at for r in sample.rows)
    assert sample == select(entries, limit=8)


def test_confirmation_correction_and_native_reply_keep_their_sources_in_a_busy_hour(rig):
    rig.app.grant(ROOM, ALICE, {"history.read", "memory.manage"})
    milestones = {3: "提议周三", 5: "确认周三", 7: "更正为周五", 9: "周五去哪？", 11: "去北门"}
    rig.app.backfill(
        ROOM,
        [
            Message(f"m{i}", "speaker", milestones.get(i, "收到"), stamp(MONDAY) + i, reply_to="m9" if i == 11 else "")
            for i in range(1000)
        ],
    )
    rig.app.link_evidence(ROOM, ALICE, "m3", "m5", "confirmed")
    rig.app.link_evidence(ROOM, ALICE, "m5", "m7", "superseded")
    report, rows = analyze(rig)
    assert report["total"] == 1000 and len(rows) == 100 and report["coverage"] == [["2026-12-07", 1000, 100]]
    known = {row[3]: row for row in rows}
    assert set(milestones.values()) <= known.keys()
    for parent, child, kind in ((3, 5, "confirmed"), (5, 7, "superseded"), (9, 11, "reply")):
        assert [kind, known[milestones[parent]][0]] in known[milestones[child]][4]
    assert "speaker" not in str(rows) and "m3" not in str(rows)


def test_linked_artifacts_cannot_cross_a_recent_limit_or_reintroduce_exclusions(rig):
    rig.app.grant(ROOM, ALICE, {"history.read", "memory.manage"})
    rig.app.backfill(
        ROOM,
        [
            Message("a", "u", "早于最近两条", stamp(MONDAY)),
            Message("b", "u", "不再显示", stamp(MONDAY) + 1),
            Message("c", "u", "新进展", stamp(MONDAY) + 2, reply_to="b"),
            Message("d", "u", "新决定", stamp(MONDAY) + 3),
        ],
    )
    rig.app.link_evidence(ROOM, ALICE, "a", "d", "superseded")
    rig.app.exclude(ROOM, "b")
    report, rows = analyze(rig, period="recent", count=2)
    assert report["total"] == 2 and [m[3] for m in rows] == ["新进展", "新决定"]
    assert all(len(m) == 4 for m in rows)


def test_late_edge_cannot_influence_an_already_frozen_request(rig):
    rig.app.backfill(ROOM, [Message("first", "u", "初稿", stamp(MONDAY))])
    bind(rig.app, ROOM, ALICE, "q", {"action": "report", "period": "previous_week"})
    rig.model.replies.extend([{}])
    run = rig.app.receive(ROOM, Message("q", ALICE, "上周群报", rig.now[0], True))
    rig.app.backfill(ROOM, [Message("late", "u", "晚到的更正", stamp(MONDAY) + 1, reply_to="first")])
    assert rig.app.work_one() == run
    material = json.loads(rig.model.calls[-1]["messages"][0]["content"])
    assert len(material) == 1 and material[0][3:] == ["初稿"]


def test_corrected_hour_has_material_even_when_fewer_slots_than_hours():
    from wechat_agent.v3.reporting.reports import material, select_index

    start = stamp(MONDAY)
    entries = [Evidence(str(i), "a", "提示", start + i * 3_600_000) for i in range(24)]

    def choose(links):
        return select_index(
            ((i, r.actor, r.at, "text", 2) for i, r in enumerate(entries)),
            lambda ids: [entries[i] for i in ids],
            8,
            links=links,
        )

    ordinary = choose([])
    assert not {"1", "2"}.intersection(r.key for r in ordinary.rows)
    sample = choose([(1, 2, "reply"), (1, 2, "superseded"), (2, 999, "confirmed")])
    assert len(sample.rows) == 8 and sample.total == 24
    by_key = {r.key: i for i, r in enumerate(sample.rows, 1)}
    assert {"1", "2"} <= by_key.keys()
    assert material(sample)[by_key["2"] - 1][4] == [["superseded", by_key["1"]]]
    assert sample.coverage == ordinary.coverage


def test_group_counts_do_not_include_outgoing_plain_text_even_if_adapter_did_not_flag_it(rig):
    rig.app.backfill(
        ROOM,
        [
            Message("real", "a", "原始讨论", stamp(MONDAY)),
            Message("echo", ROOM.account, "自动摘要", stamp(MONDAY) + 1, reply_to="real"),
        ],
    )
    report, rows = analyze(rig)
    assert report["total"] == report["people"] == 1
    assert len(rows) == 1 and rows[0][3:] == ["原始讨论"]


def test_long_recent_window_never_forces_an_unallocated_day_or_exposes_its_relationship():
    from wechat_agent.v3.reporting.reports import select_index

    entries = [Evidence(str(i), "a", "事宜", stamp(MONDAY) + i * 86_400_000) for i in range(16)]
    sample = select_index(
        ((i, r.actor, r.at, "text", 2) for i, r in enumerate(entries)),
        lambda ids: [entries[i] for i in ids],
        8,
        links=[(0, 1, "confirmed")],
    )
    assert len(sample.rows) == 8 and len(sample.coverage) == 16 and not sample.links
