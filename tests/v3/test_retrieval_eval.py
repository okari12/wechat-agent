"""M03. Compare the same search inputs, without counting a supplied synonym as model quality."""


def test_labelled_scope_first_top_five_and_abstentions():
    from evals.v3.retrieval import LABELS, evaluate

    assert len(LABELS) >= 20
    results = evaluate()
    for kind in ("short", "member", "rephrased", "with_hint", "foreign", "forgotten"):
        group = results[kind]
        for version in ("v2", "v3"):
            assert group[version]["queries"] == len(LABELS)
            assert 0 <= group[version]["p95_ms"]
        assert group["v3"]["foreign"] == 0
        assert group["v3"]["incorrect"] == 0
    for kind in ("short", "member", "with_hint"):
        assert results[kind]["v3"]["hit_at_5"] == len(LABELS)
        assert results[kind]["v3"]["hit_at_5"] >= results[kind]["v2"]["hit_at_5"]
    for kind in ("foreign", "forgotten"):
        assert results[kind]["v3"]["correct_empty"] == len(LABELS)
    assert results["rephrased"]["v3"]["hit_at_5"] >= results["rephrased"]["v2"]["hit_at_5"]
    for version in ("v2", "v3"):
        assert (
            results["with_hint"][version]["second_lookups"] == len(LABELS) - results["rephrased"][version]["hit_at_5"]
        )
    assert results["short"]["v2"]["hit_at_5"] == len(LABELS)


def test_clue_evaluation_only_provides_the_paraphrase_and_scores_actual_retrieval():
    import json
    from types import SimpleNamespace

    from evals.v3.clue_quality import evaluate
    from evals.v3.retrieval import LABELS

    class Model:
        calls = 0

        def chat(self, *, instructions, messages, tools, **options):
            _, answer, phrase = LABELS[self.calls]
            assert not tools and len(messages) == 1
            payload = json.loads(messages[0]["content"])
            assert set(payload) == {"request"} and phrase in payload["request"]
            assert answer not in payload["request"]
            self.calls += 1
            return SimpleNamespace(
                content=json.dumps({"terms": [answer] if self.calls % 2 else []}), input_tokens=25, output_tokens=3
            )

    model = Model()
    result = evaluate(model)
    assert model.calls == result["calls"] == len(LABELS)
    assert result["hit_at_5"] == result["top_one"] == len(LABELS) // 2
    assert result["input_tokens"] == 25 * len(LABELS)
    assert result["foreign"] == result["incorrect"] == 0
    assert len(result["missed"]) == len(LABELS) // 2
    assert LABELS[0][0] not in str(result)


def test_fixed_validation_set_does_not_overlap_original_and_is_not_gradeable_by_literal_match():
    from evals.v3.clue_quality import VALIDATION
    from evals.v3.retrieval import LABELS

    assert len(VALIDATION) == 24
    assert len({term for _, term, _ in LABELS + VALIDATION}) == len(VALIDATION) + len(LABELS)
    assert all(term not in phrase for _, term, phrase in VALIDATION)
