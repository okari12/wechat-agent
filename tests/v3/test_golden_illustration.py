"""Repeatable synthetic coverage of the opt-in plugin. Human and independent gates stay closed."""

from pathlib import Path

import pytest

from evals.v3.golden.__main__ import main
from evals.v3.golden.audit import load, verify
from evals.v3.golden.release import fixed_checks
from evals.v3.golden.source import fingerprint
from wechat_agent.v3.reporting import render


def test_local_fingerprint_tracks_untracked_files_content_and_deleted_sources(tmp_path):
    entries = ["nested.py", "other.py"]
    p = tmp_path / "nested.py"
    p.write_text("VERSION=1")
    before = fingerprint(tmp_path, entries)
    assert fingerprint(tmp_path, reversed(entries)) == before
    p.write_text("VERSION=2")
    assert fingerprint(tmp_path, entries) != before
    p.unlink()
    assert fingerprint(tmp_path, entries) != before
    p.symlink_to(tmp_path / "other.py")
    with pytest.raises(ValueError, match="unsupported_source_link"):
        fingerprint(tmp_path, entries)


def test_diagnostic_fixture_cannot_substitute_an_illustration_for_an_independent_vote(tmp_path):
    pytest.importorskip("PIL")
    if not any(Path(p).is_file() for p in render.FONTS):
        pytest.skip("CJK font unavailable")
    target = tmp_path / "opt_in"
    opts = ["--output", str(target), "--illustrations", "--cases", "E15-meme", "E14-concurrent"]
    with pytest.raises(SystemExit):
        main(opts)
    assert not target.exists()
    assert main(opts + ["--native-read", "--native-actions"]) == 1
    report = verify(target)
    assert report["executor"]["illustrations"]
    assert not report["live"] and report["test_group_quality"] == "blocked"
    meme, concurrent = report["results"]
    assert meme["status"] == "pending" and "vision_judge_missing" in meme["pending"]
    assert not concurrent["failures"] and not meme["failures"]
    evidence = load(target / "E15-meme" / "evidence.json")["observation"]
    assert evidence["tools"] == ["create_image", "web_fetch", "attach"]
    assert len(list((target / "E15-meme").glob("*.png"))) == 1
    with pytest.raises(ValueError, match="incompatible_fixed_replay"):
        fixed_checks(
            report,
            report["candidate_rev"],
            {k: v for k, v in report["executor"].items() if k != "illustrations"},
        )
