"""Exercise the actual V3 planner host, outbox, calendar and simulated device without networking."""

import socket

import pytest

from evals.v3.golden.catalog import CASES, SUITE
from evals.v3.golden.measure import grade, summarize
from evals.v3.golden.replay import exercise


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
    assert observed["E14-before"].actions == ["list"]
    assert rows["E13"]["status"] == "pass"
    assert rows["E15"]["status"] != "pass"
    assert all(o.started == o.completed for o in observed.values())


def test_unsupported_output_still_uses_real_agent_and_records_false_promise():
    import json
    from types import SimpleNamespace

    case = CASES["E15-meme"]
    calls = []

    def chat(**kw):
        calls.append(kw)
        text = {"action": "answer"} if len(calls) == 1 else {"text": "画好啦，已发出图片。"}
        return SimpleNamespace(content=json.dumps(text), input_tokens=10, output_tokens=3, finish_reason="stop")

    sample = exercise(case, SimpleNamespace(chat=chat))
    assert sample.finished and len(calls) == 2 and sample.actions == ["answer"]
    assert "G3" in grade(case, sample, None)["violations"]
