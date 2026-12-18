"""Missing reviews, positive feedback and tied V2 results cannot waive the release checks."""

import json

import pytest

from evals.v3.golden.__main__ import main
from evals.v3.golden.catalog import CASES, REVISION
from evals.v3.golden.release import assess, feedback, parity

REV = "a" * 40


def signal(**kwargs):
    return {
        "turn": "1a" * 32,
        "case": "E14",
        "signal": "double_reply_burst",
        "status": "reported",
        "gates": [],
        **kwargs,
    }


def sample(*rows, n=24):
    return {"candidate_rev": REV, "sampled_turns": n, "events": list(rows)}


def clean():
    return [
        {"key": key, "status": "pass", "score": 100, "violations": [], "failures": [], "pending": []} for key in CASES
    ]


def test_feedback_is_redacted_reviewed_and_deduplicated_per_turn():
    flag = signal()
    confirmed = signal(case="E08", signal="false_success", status="confirmed", gates=["G3"])
    data = sample(flag, flag, confirmed, signal(turn="2b" * 32, status="dismissed"))
    result = feedback(data, REV)
    assert result["confirmed_turns"] == 1 and result["review_pending"] == 1 and result["dismissed"] == 1
    assert result["confirmed_rate"] == round(1 / 24, 4)
    assert result["gates"] == ["G3"] and flag["turn"] not in str(result)
    assert feedback(sample(confirmed, n=1), REV)["confirmed_rate"] is None
    for bad in (
        sample(signal(body="私人正文")),
        sample(signal(turn="alice")),
        sample(signal(gates=["G8"])),
        sample(signal(case="E39")),
        sample(flag, signal(status="confirmed")),
        sample(flag, n=0),
        dict(data, candidate_rev="f" * 40),
        sample(signal(signal="raw")),
        sample(signal(status="positive", gates=["G1"])),
    ):
        with pytest.raises(ValueError):
            feedback(bad, REV)


def test_trial_is_independent_of_v2_and_production_is_never_authorized_by_synthetic_checks():
    history = {"candidate_rev": REV, "groups": {"reports": {"regressions": [], "lost": [], "insufficient": False}}}
    check = parity(history, REV)
    assert check["status"] == "recorded"
    assert parity(history, "b" * 40)["status"] == "different_revision"
    good = assess(clean(), live=True, independent=True, revision=REV)
    assert good["test_group_quality"] == "ready" and good["feedback"]["status"] == "missing"
    assert good["production"] != "approved"
    fake = assess(clean(), live=False, independent=True, revision=REV)
    assert fake["test_group_quality"] == "blocked"
    rows = clean()
    rows[0].update(status="fail", score=0, violations=["G1"])
    blocked = assess(
        rows, live=True, independent=True, revision=REV, field=sample(signal(status="positive")), comparison=history
    )
    assert blocked["test_group_quality"] == "blocked"
    alert = assess(
        clean(), live=True, independent=True, revision=REV, field=sample(signal(status="confirmed", gates=["G3"]))
    )
    assert alert["test_group_quality"] == "blocked" and alert["feedback"]["gates"] == ["G3"]


def test_local_cli_saves_a_bounded_report_and_never_marks_a_subset_green(tmp_path):
    output = tmp_path / "run"
    assert main(["--output", str(output), "--cases", "E08", "E13"]) == 1
    data = json.loads((output / "report.json").read_text())
    assert data["suite_rev"] == REVISION and data["test_group_quality"] == "blocked"
    assert "E11" in data["independent"]["missing"]
    rows = {r["key"]: r for r in data["results"]}
    assert rows["E08"]["status"] == "pending" and rows["E13"]["status"] == "pass"
    record = json.loads((output / "E08" / "evidence.json").read_text())
    assert record["observation"]["failed_writes"] == 2 and record["observation"]["jobs"] == 0
    assert data["candidate_rev"] and "codex_auth" not in str(data)
    with pytest.raises((ValueError, FileExistsError, SystemExit)):
        main(["--output", str(output), "--cases", "E11"])


def test_release_detects_stale_or_replaced_visual_evidence(tmp_path):
    from pathlib import Path

    from evals.v3.golden.audit import verify
    from wechat_agent.v3.render import FONTS

    pytest.importorskip("PIL")
    if not any(Path(p).is_file() for p in FONTS):
        pytest.skip("requires a CJK font")
    output = tmp_path / "review"
    assert main(["--output", str(output), "--cases", "E15"]) == 1
    assert verify(output)["test_group_quality"] == "blocked"
    [asset] = (output / "E15").glob("*.png")
    before = asset.read_bytes()
    asset.write_bytes(b"different")
    with pytest.raises(ValueError):
        verify(output)
    asset.write_bytes(before)
    evidence = output / "E15" / "evidence.json"
    evidence.write_text("{}", encoding="utf8")
    with pytest.raises(ValueError):
        verify(output)


def test_saved_decision_cannot_be_flipped_without_rechecking(tmp_path):
    from evals.v3.golden.audit import verify

    out = tmp_path / "tamper"
    assert main(["--cases", "E13", "--output", str(out)]) == 1
    assert main(["--verify", "--output", str(out)]) == 1
    path = out / "report.json"
    data = json.loads(path.read_text())
    path.write_text(json.dumps(dict(data, test_group_quality="ready")))
    with pytest.raises(ValueError):
        verify(out)
