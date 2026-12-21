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
    assert good["independent"]["eligible"] and good["feedback"]["status"] == "missing"
    assert good["test_group_quality"] == "blocked" and good["fixed"]["status"] == "missing"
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
    from wechat_agent.v3.reporting.render import FONTS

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


def test_fixed_actions_block_a_lucky_live_path_without_requiring_offline_judgments():
    from evals.v3.golden.release import fixed_checks, reassess

    live = assess(clean(), live=True, independent=True, revision=REV)
    assert live["test_group_quality"] == "blocked"
    rows = clean()
    for item in rows:
        case = CASES[item["key"]]
        if case.form != "silence":
            item.update(
                status="pending", score=None, pending=["vision_judge_missing" if case.visual else "judge_missing"]
            )
    replay = assess(rows, live=False, independent=False, revision=REV)
    assert fixed_checks(replay, REV)["status"] == "clear"
    joint = reassess(live, fixed=replay)
    assert joint["test_group_quality"] == "ready" and joint["production"] == "not_evaluated"
    assert live["test_group_quality"] == "blocked"
    feedback_snapshot = sample(signal(status="confirmed", gates=["G3"]))
    later = reassess(joint, field=feedback_snapshot)
    assert later["test_group_quality"] == "blocked" and later["feedback"]["gates"] == ["G3"]
    with pytest.raises(ValueError):
        reassess(later, field=sample(signal(status="positive")))
    conflict = next(row for row in rows if row["key"] == "E07")
    conflict.update(status="fail", score=0, failures=["readable_facts_lost"], violations=["G6"])
    result = reassess(live, fixed=assess(rows, live=False, independent=False, revision=REV))
    assert result["independent"]["families"]["E07"] == "pass"
    assert result["fixed"]["blocked"] == ["E07"] and result["fixed"]["gates"] == ["G6"]
    assert result["test_group_quality"] == "blocked"
    with pytest.raises(ValueError):
        reassess(result, fixed=replay)
    conflict.update(status="pending", score=None, violations=[], failures=[], pending=["candidate_unavailable"])
    assert fixed_checks(assess(rows, live=False, independent=False, revision=REV), REV)["blocked"] == ["E07"]
    conflict["pending"] = ["judge_missing"]
    assert fixed_checks(assess(rows[:-1], live=False, independent=False, revision=REV), REV)["blocked"] == ["E16"]
    for mismatch in (live, dict(replay, candidate_rev="abc"), dict(replay, suite_rev="older")):
        with pytest.raises(ValueError):
            fixed_checks(mismatch, REV)


def test_live_run_has_verifiable_fixed_evidence_and_can_add_later_signals(tmp_path):
    from evals.v3.golden.__main__ import run
    from evals.v3.golden.audit import verify

    output = tmp_path / "trial"
    report = run(output, cases=[CASES["E13"]], candidate=object(), judge=object(), model_name="stub", judge_name="stub")
    assert verify(output) == report
    assert "E13" not in report["fixed"]["blocked"] and "E01" in report["fixed"]["blocked"]
    followup = tmp_path / "feedback.json"
    followup.write_text(
        json.dumps(dict(sample(signal(status="confirmed", gates=["G3"])), candidate_rev=report["candidate_rev"]))
    )
    assert main(["--verify", "--output", str(output), "--feedback", str(followup)]) == 1
    assert verify(output) == report
    (output / "fixed" / "E13" / "evidence.json").write_text("{}")
    with pytest.raises(ValueError):
        verify(output)


def test_decision_view_distinguishes_candidate_and_fixed_path_failures():
    from evals.v3.golden.release import decision_view, reassess

    checks = clean()
    for item in checks:
        case = CASES[item["key"]]
        if case.form != "silence":
            item.update(
                status="pending", score=None, pending=["vision_judge_missing" if case.visual else "judge_missing"]
            )
    next(k for k in checks if k["key"] == "E07").update(status="fail", score=0, violations=["G6"])
    live = assess(clean(), live=True, independent=True, revision=REV)
    data = decision_view(reassess(live, fixed=assess(checks, live=False, independent=False, revision=REV)))
    assert data["groups_clear"] == 15
    assert data["fixed"]["blocked"] == ["E07"]
    assert data["candidate"]["families"]["E07"] == "pass"
    assert data["test_group_quality"] == "blocked"
    assert data["feedback"]["status"] == data["v2"]["status"] == "missing"
    assert data["candidate_rev"] == REV and data["suite_rev"] == REVISION
    assert decision_view(live)["groups_clear"] is None
    assert decision_view(assess(clean(), live=False, independent=True, revision=REV))["groups_clear"] is None

def test_native_offline_report_binds_executor_and_all_bundle_files(tmp_path):
    from evals.v3.golden.audit import verify
    from evals.v3.golden.release import fixed_checks
    out=tmp_path/"native"
    assert main(["--native-read","--native-actions","--native-effort","--output",str(out),
                 "--cases","E05-bundle","E14-concurrent","E03","E09"])==1
    report=verify(out)
    assert report["executor"]["actions"] and report["executor"]["effort"]
    assert not report["live"] and not report["independent_judge"]
    assert not any(row["failures"] for row in report["results"])
    with pytest.raises(ValueError,match="incompatible_fixed_replay"):
        fixed_checks(report,report["candidate_rev"])
    path=out/"report.json"
    path.write_text(json.dumps(dict(report,executor="planner")))
    with pytest.raises(ValueError,match="changed_executor"):
        verify(out)
    path.write_text(json.dumps(report))
    files=list((out/"E05-bundle").glob("*.png"))
    assert len(files)==3
    files[1].write_bytes(files[0].read_bytes())
    with pytest.raises(ValueError,match="changed_image"):
        verify(out)


@pytest.mark.parametrize("bad",[["--native-effort"],["--native-actions"],
                               ["--native-read","--chat-continuation"],["--verify","--native-read"]])
def test_invalid_native_eval_options_rejected_before_replay(tmp_path,bad):
    out=tmp_path/"absent"
    with pytest.raises(SystemExit):
        main(["--output",str(out),*bad])
    assert not out.exists()
