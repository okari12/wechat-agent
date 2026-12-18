"""Calendar scheduling and semantic notification quality use different denominators."""

import json
from types import SimpleNamespace


def test_ten_year_calendar_emits_only_expected_slots_and_never_promotes_unknown():
    from evals.v3.proactive import monthly

    result = monthly()
    assert result["planned"] == 120 and result["on_time"] == 60 and result["recovered"] == 20
    assert result["skipped"] == result["expired"] == result["uncertain"] == 20
    assert result["registered"] == 100 and result["attempts"] == 80
    assert result["confirmed"] == 60
    assert result["duplicates"] == result["missing"] == result["early"] == result["model_calls"] == 0


def test_event_watch_counts_individual_sources_not_just_sent_packets():
    from evals.v3.proactive import Reference, evaluate

    result = evaluate(Reference())
    assert result["cases"] == 72 and result["batches"] == 12 and result["calls"] == 12
    assert result["expected"] == 24 and result["correct_notices"] == 24
    assert result["packets"] == 9 and result["silent_batches"] == 3
    assert result["false_positives"] == result["misses"] == result["failed_batches"] == result["duplicates"] == 0
    assert result["idle_calls"] == 0 and not result["unexpected_packets"]
    assert "招聘" not in json.dumps(result, ensure_ascii=False)


def test_incorrect_event_decisions_produce_false_positives_and_misses():
    from evals.v3.proactive import evaluate

    class First:
        def chat(self, **kwargs):
            return SimpleNamespace(content='{"matches":[1]}')

    result = evaluate(First())
    assert result["failed_batches"] == 0
    assert result["false_positives"] > 0 and result["misses"] > 0
    assert result["correct_notices"] + result["false_positives"] == 12
    assert result["misses"] + result["correct_notices"] == 24


def test_no_evaluation_or_failed_provider_is_not_silent_success():
    from evals.v3.proactive import evaluate

    class Fail:
        def chat(self, **kwargs):
            raise TimeoutError("test")

    result = evaluate(Fail())
    assert result["failed_batches"] == 12 and result["silent_batches"] == 0
    assert result["correct_notices"] == result["packets"] == 0
    assert result["misses"] == 24 and result["idle_calls"] == 0
