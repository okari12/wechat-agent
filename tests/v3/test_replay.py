"""Keep the executable rehearsal honest about counters, time anchors and evaluation inputs."""
from evals.v3.replay import compare


def test_local_replay_exercises_all_three_flows():
    result = compare()
    baseline = result["control_v2"]
    candidate = result["candidate_v3"]
    for key in ("uniform", "skewed"):
        assert baseline[key]["total"] == candidate[key]["total"] == 4200
        assert baseline[key]["people"] == candidate[key]["people"] == 12
    assert len(candidate["uniform"]["dates"]) == 7
    assert candidate["skewed"]["dates"] == [7, 8, 10, 11, 12, 13]
    assert candidate["manual"]["analysis_calls"] == 1
    assert candidate["manual"]["topics"] == 3
    assert candidate["manual"]["total"] > 15
    assert candidate["weekly"]["cutoff"] == "2026-12-18 21:00"
    assert candidate["weekly"]["total"] == 2
    assert candidate["monthly"] == {
        "original": "2027-01-04 09:00", "edited": "2027-01-05 09:00",
        "skipped_to": "2027-02-05 09:00", "model_calls_at_trigger": 0,
    }
