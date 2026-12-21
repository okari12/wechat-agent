"""Only fixed provider output, synthetic conversations, no network or WeChat."""

import pytest


def record(i, **kw):
    return dict(
        {
            "case_id": f"chat-{i:03d}",
            "confirmed": True,
            "ok": True,
            "ms": i,
            "begin_ms": 0.1,
            "calls": 1,
            "inputs": 30,
            "outputs": 10,
            "images": 0,
            "failure": "",
        },
        **kw,
    )


def test_release_floor_counts_failed_costs_but_only_confirmed_latency():
    from evals.v3.parity import summarize

    rows = [record(n) for n in range(1, 21)]
    below = summarize(rows[:19])
    assert below["p95_ms"] is None and below["rate"] is None
    assert below["inputs_per_confirmation"] is None
    rows.append(record(21, confirmed=False, ms=3000, ok=False, failure="not_confirmed", inputs=300))
    enough = summarize(rows)
    assert enough["p95_ms"] == 19 and enough["passed"] == 20
    assert enough["inputs_per_confirmation"] == 45
    assert enough["failures"] == {"not_confirmed": 1}
    none = summarize([record(n, confirmed=False, ok=False, failure="silent") for n in range(25)])
    assert none["rate"] == 0 and none["p95_ms"] is None and none["inputs_per_confirmation"] is None
    assert summarize(rows[1:])["p95_ms"] is None


def test_delivery_alone_cannot_pass_or_compare_different_replays():
    from evals.v3.parity import compare

    left = [record(i) for i in range(20)]
    right = [record(i) for i in range(20)]
    right[0].update(ok=False, failure="missing_job")
    stats = compare(left, right)
    assert stats["candidate"]["confirmed"] == 20 and stats["candidate"]["passed"] == 19
    assert "behavior" in stats["regressions"]
    with pytest.raises(ValueError):
        compare(left, right[:-1])
    with pytest.raises(ValueError):
        compare(left, right[:-1] + [right[0]])
    assert compare(left[:5], right[:5])["insufficient"]


@pytest.mark.parametrize("variant", ["baseline", "candidate"])
def test_both_runtimes_replay_the_same_requests_without_external_network(variant):
    import shutil
    import subprocess
    from pathlib import Path

    from evals.v3.parity import BASELINE, KINDS
    from evals.v3.parity.replay import ROOT, execute
    from wechat_agent.v3.reporting.render import FONTS

    pytest.importorskip("PIL")
    if not any(Path(p).is_file() for p in FONTS):
        pytest.skip("report replay needs a CJK font")
    if variant == "baseline" and (
        not shutil.which("git")
        or subprocess.run(
            ["git", "cat-file", "-e", BASELINE], check=False, cwd=ROOT, capture_output=True
        ).returncode
    ):
        pytest.skip("archived V2 commit unavailable in this checkout")
    results = execute(variant, 1)
    assert set(results["groups"]) == set(KINDS)
    for kind, rows in results["groups"].items():
        [turn] = rows
        assert turn["case_id"] == kind + "-000"
        assert turn["confirmed"] and turn["ok"], turn
        assert turn["inputs"] and turn["calls"] and turn["begin_ms"] >= 0
        assert (turn["images"] > 0) == (kind == "media")
        assert not ({"prompt", "messages", "reply", "device"} & turn.keys())


def test_first_chat_gets_a_one_call_reply_and_catalog_uses_less_text_than_original():
    from pathlib import Path
    from tempfile import TemporaryDirectory

    from evals.v3.parity.candidate import Session
    from evals.v3.parity.fixed import Case
    from evals.v3.parity.worker import run_turn

    pytest.importorskip("PIL")
    with TemporaryDirectory() as folder, Session(Path(folder), None) as session:
        chat = run_turn(session, Case("chat", 0))
        media = run_turn(session, Case("media", 0))
    assert chat["calls"] == 1 and chat["ok"]
    assert media["calls"] == 1 and media["images"] == 1 and media["ok"]
    # Upper bounds from the original fixed provider requests. Count images separately.
    assert chat["inputs"] <= 5275 and media["inputs"] <= 5414
