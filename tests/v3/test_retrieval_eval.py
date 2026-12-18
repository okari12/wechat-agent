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
