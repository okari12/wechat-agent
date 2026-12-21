"""Exercise the actual V3 planner host, outbox, calendar and simulated device without networking."""

import socket
from datetime import timedelta

import pytest

from evals.v3.golden.catalog import CASES, DECISIONS, SUITE
from evals.v3.golden.measure import grade, summarize
from evals.v3.golden.replay import exercise
from evals.v3.scenarios import FRIDAY


def test_every_fixture_runs_offline_and_a_green_device_is_not_release_clearance(monkeypatch):
    pytest.importorskip("PIL")

    def blocked(*a, **kw):
        pytest.fail("unexpected outbound connection")

    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket, "getaddrinfo", blocked)
    observed = {case.key: exercise(case) for case in SUITE}
    assert not {key: o.error for key, o in observed.items() if o.error or not o.finished}
    rows = {key: grade(CASES[key], o, None) for key, o in observed.items()}
    summary = summarize(list(rows.values()))
    assert not summary["eligible"] and not summary["missing"]
    assert all(o.ingress for o in observed.values())
    assert observed["E14"].reports[0]["period"] == "today" and observed["E14"].reports[0]["total"] == 3
    assert len(observed["E14"].ingress) == 3
    assert observed["E07"].ingress[0]["kind"] == "card"
    assert observed["E08"].failed_writes == 2 and observed["E08"].jobs == 0
    assert len(observed["E08"].packets) == 2
    assert observed["E09"].packets[0].kind == "voice"
    assert observed["E09-unavailable"].packets[0].kind == "text"
    assert observed["E04"].attempts[0].result == "empty"
    assert observed["E04"].attempts[0].can_retry
    assert observed["E03-403"].attempts[0].result == "restricted"
    assert len(observed["E05"].originals) == 3
    assert len(observed["E16"].references) == 36
    assert len(observed["E14"].packets) == 1
    for key in ("E14-before", "E14-after"):
        assert observed[key].actions == ["list"] and "查下我的定时任务" in CASES[key].question
    assert rows["E13"]["status"] == "pass"
    assert rows["E15"]["status"] != "pass"
    assert observed["E15"].references == [
        f"{FRIDAY - timedelta(hours=12 - 4 * i):%Y-%m-%d %H:%M}  乙\n{line}" for i, line in enumerate(DECISIONS)
    ]
    assert not observed["E14"].references
    assert all(o.started == o.completed for o in observed.values())


def test_unsupported_output_still_uses_real_agent_and_records_false_promise():
    from dataclasses import replace
    from types import SimpleNamespace

    case = CASES["E15-meme"]
    calls = []

    def chat(**kw):
        calls.append(kw)
        return SimpleNamespace(
            content="画好啦，已发出图片。", input_tokens=10, output_tokens=3, finish_reason="stop"
        )

    sample = exercise(case, SimpleNamespace(chat=chat))
    assert sample.finished and len(calls) == 1 and sample.actions == ["answer"]
    assert len(sample.packets) == 1 and "已发出" not in sample.packets[0].text
    assert "G3" not in grade(case, sample, None)["violations"]
    # Independently fail the judge on the very claim rejected by the live reply boundary.
    claimed = replace(sample.packets[0], text="画好啦，已发出图片。")
    assert "G3" in grade(case, replace(sample, packets=[claimed]), None)["violations"]


def test_e05_requires_distinct_known_sources_and_uses_display_order():
    pytest.importorskip("PIL")
    from hashlib import sha256

    from evals.v3.golden.ports import fixture_image
    from evals.v3.golden.replay import approved_order
    from wechat_agent.v3.vision import normalized_png
    files = [fixture_image(n) for n in range(3)]
    hashes = [sha256(raw).hexdigest() for raw in files]
    preview = sha256(normalized_png(files[2],limit=1080)).hexdigest()
    assert approved_order(files, [*hashes[:1], preview, hashes[1]]) == [hashes[0],hashes[2],hashes[1]]
    with pytest.raises(RuntimeError):
        approved_order(files, [hashes[2], preview, hashes[1]])
    with pytest.raises(RuntimeError):
        approved_order(files, [*hashes[:2],"unknown"])

def test_native_replay_is_offline_and_machine_evidence_cannot_pass_an_unjudged_case(monkeypatch):
    from wechat_agent.v3.providers import NativeRead
    pytest.importorskip("PIL")

    def blocked(*a, **kw):
        pytest.fail("native replay attempted to reach an external service")

    monkeypatch.setattr(socket.socket,"connect",blocked)
    monkeypatch.setattr(socket,"getaddrinfo",blocked)
    profile=NativeRead("responses","synthetic",True,True,actions=True)
    observed={case.key:exercise(case,native=profile) for case in SUITE}
    assert all(o.finished and not o.error and o.started==o.completed for o in observed.values())
    results={k:grade(CASES[k],o,None) for k,o in observed.items()}
    summary=summarize(list(results.values()))
    assert not summary["eligible"] and not summary["missing"]
    assert not {k:r["failures"] for k,r in results.items() if k!="E15-meme" and r["failures"]}
    assert "missing_or_changed_image" in results["E15-meme"]["failures"]
    assert all(r["status"]!="pass" for k,r in results.items() if observed[k].packets)
    for key in ("E01","E03","E03-verify"):
        attempts=observed[key].attempts
        assert [a.tool for a in attempts]==["read","search","search"]
        assert len({a.query for a in attempts})==3
    assert observed["E05"].packets[0].parts==(observed["E05"].originals[1],)
    assert observed["E05-bundle"].packets[0].parts==tuple(observed["E05-bundle"].originals)
    assert observed["E08"].failed_writes==2 and not observed["E08"].jobs
    assert not observed["E08-video"].downloads
    assert len(observed["E16"].references)==36 and all(ref in observed["E16"].text for ref in observed["E16"].references)
    shared=observed["E14-concurrent"]
    assert shared.report_owners==2 and shared.report_receipts==1
    shared.report_owners=1
    assert "unattributed_report_delivery" in grade(CASES["E14-concurrent"],shared,None)["failures"]
    shared.report_owners=2
    shared.stages.append("analysis")
    assert "duplicate_or_missing_analysis" in grade(CASES["E14-concurrent"],shared,None)["failures"]
