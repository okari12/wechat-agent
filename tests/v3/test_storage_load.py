"""O03. The same synthetic run with and without concurrent index jobs."""
import pytest


@pytest.mark.parametrize("backfill", [False, True])
def test_concurrent_rebuild_preserves_receipts_and_reports(backfill):
    pytest.importorskip("PIL")
    from evals.v3.storage_load import exercise

    result = exercise(6, concurrent=backfill)
    assert result["events"] == result["reports"] == result["confirmed"] == 6
    assert result["extra_submissions"] == 0
    assert result["low_space"] and result["indexed"] == 13
    assert 0 <= result["busy"] <= 6 and result["wal_peak_bytes"] > 0
    if backfill:
        assert 2 * (6 - result["busy"]) <= result["indexed_during_load"] <= 12 - result["busy"]
    else:
        assert result["indexed_during_load"] == 0
    assert result["foreground_p95_ms"] > 0 and result["write_wait_p95_ms"] >= 0
