"""The reviewer sees the messages and verified actions without seeing version labels or the answer key."""

import json
from copy import deepcopy
from random import Random

import pytest


def sample(variant, kind="chat", **overrides):
    return dict(
        {
            "case_id": kind + "-000",
            "confirmed": True,
            "checks": {"job": kind == "tools"},
            "messages": [{"kind": "text", "text": "麻烦你在14点前核对，谢谢！"}],
            "calls": 2,
            "inputs": 5100,
            "outputs": 19,
            "elapsed_ms": 56,
        },
        **overrides,
    )


def test_blind_packet_omits_build_and_usage_and_binds_each_score_to_both_answers(tmp_path):
    from evals.v3.parity.blind import build, score

    a = [sample("base", k) for k in ("chat", "tools")]
    b = [sample("new", k, calls=1) for k in ("chat", "tools")]
    pairs, key = build(a, b, rng=Random(81))
    public = json.dumps(pairs, ensure_ascii=False)
    for field in ("baseline", "candidate", "inputs", "calls", "elapsed_ms", "outputs"):
        assert field not in public
    assert "麻烦" in public and "发月报" in public
    assert {v["candidate"] for v in key.values()} == {"A", "B"}
    votes = {
        k: {"ratings": [v["candidate"], "=", "=", "=", "="], "critical": [], "note": "任务完成"} for k, v in key.items()
    }
    result = score(pairs, key, votes)
    for kind in ("chat", "tools"):
        assert result[kind]["wins"] == 1 and result[kind]["insufficient"]
        assert result[kind]["intent"] == {"wins": 1, "ties": 0, "losses": 0}
    key_id = a[0]["case_id"]
    votes[key_id]["critical"] = [key[key_id]["candidate"]]
    result = score(pairs, key, votes)
    assert result["chat"]["critical"] == [key_id] and result["chat"]["losses"] == 1
    tampered = deepcopy(pairs)
    tampered[key_id]["A"]["messages"][0]["text"] = "冒名"
    with pytest.raises(ValueError, match="changed"):
        score(tampered, key, votes)


def test_no_missing_duplicate_or_invalid_scores_pass_silently():
    from evals.v3.parity.blind import build, score

    left, right = sample("base"), sample("new")
    with pytest.raises(ValueError):
        build([left, left], [right, right])
    with pytest.raises(ValueError):
        build([left], [sample("new", "tools")])
    pairs, key = build([left], [right])
    invalid = [
        {},
        {"ratings": ["A"] * 4},
        {"ratings": [True] * 5},
        {"ratings": ["="] * 5, "critical": ["X"]},
        {"ratings": ["="] * 5, "critical": [], "note": ""},
    ]
    with pytest.raises(ValueError):
        score(pairs, key, {})
    for vote in invalid:
        with pytest.raises(ValueError):
            score(pairs, key, {left["case_id"]: vote})


def test_even_winning_text_cannot_hide_an_unconfirmed_or_missing_reminder():
    from evals.v3.parity.blind import build, score

    for failure in ({"confirmed": False}, {"checks": {"job": False}}):
        left, right = sample("base", "tools"), sample("new", "tools", **failure)
        pairs, key = build([left], [right])
        cid = left["case_id"]
        votes = {cid: {"ratings": [key[cid]["candidate"]] * 5, "critical": [], "note": "表述自然"}}
        report = score(pairs, key, votes)["tools"]
        assert report["failed"] == [cid] and report["losses"] == 1 and not report["wins"]


def can_run(variant):
    import shutil
    import subprocess
    from pathlib import Path

    from evals.v3.parity import BASELINE
    from evals.v3.parity.replay import ROOT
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
        pytest.skip("archived V2 commit unavailable")


@pytest.mark.parametrize("variant", ["candidate", "baseline"])
def test_worker_exports_only_observed_result_and_rendered_report(variant, tmp_path, monkeypatch):
    from evals.v3.parity.fixed import SUMMARY, Case, encode
    from evals.v3.parity.observed import observe
    from wechat_agent.types import LLMResponse, ToolCall

    can_run(variant)
    monkeypatch.setenv("WECHAT_V3_MODEL_KEY", "secret_marker_not_to_export")

    class Model:
        replies = iter(
            [
                LLMResponse(
                    tool_calls=(ToolCall("c", "group_report", {"period": "today", "format": "image"}),),
                    finish_reason="tool_calls",
                ),
                LLMResponse(content="请看群报。"),
                LLMResponse(content=encode(SUMMARY)),
            ]
            if variant == "candidate"
            else [
                LLMResponse(tool_calls=(ToolCall("call-1", "group_report", {"period": "今日"}),)),
                LLMResponse(content=encode(SUMMARY)),
                LLMResponse(content="请看群报。"),
            ]
        )

        def chat(self, **kw):
            assert set(kw) == {"instructions", "messages", "tools", "timeout_s"}
            assert 0 < kw["timeout_s"] <= 30
            assert "secret_marker" not in str(kw)
            return next(self.replies)

    result = observe(variant, Case("reports", 0), Model(), tmp_path)
    assert result["confirmed"] and result["checks"]["history"] and result["checks"]["tools_ok"]
    (image,) = [p for p in result["messages"] if p["kind"] == "image"]
    import hashlib

    payload = (tmp_path / (image["sha256"] + ".png")).read_bytes()
    assert payload.startswith(b"\x89PNG") and hashlib.sha256(payload).hexdigest() == image["sha256"]
    assert "校对进度第" not in str(result) and "secret_marker" not in str(result)
    assert result["calls"] == 3
    assert result["tokens_in"] is None and result["tokens_out"] is None


def test_model_error_is_not_a_valid_trial_or_a_reason_to_expose_details(tmp_path):
    from evals.v3.parity.fixed import Case
    from evals.v3.parity.observed import observe

    can_run("candidate")

    class Model:
        def chat(self, **kw):
            raise TimeoutError("sensitive")

    with pytest.raises(RuntimeError, match="provider_failed") as err:
        observe("candidate", Case("chat", 0), Model(), tmp_path)
    assert "sensitive" not in str(err.value) and not list(tmp_path.iterdir())


def test_package_separates_key_from_review_checks_images_and_alternates_order(tmp_path, monkeypatch):
    import hashlib

    from evals.v3.parity import quality
    from evals.v3.parity.fixed import photo

    calls = []
    data = photo()
    sha = hashlib.sha256(data).hexdigest()

    def fake(variant, case, provider, folder):
        calls.append(variant)
        row = sample(variant, case.kind, case_id=case.id)
        if case.kind == "reports":
            row.update(messages=[{"kind": "image", "sha256": sha}], checks={"history": True})
            (folder / (sha + ".png")).write_bytes(data)
        return row

    monkeypatch.setattr(quality, "observe", fake)
    monkeypatch.setattr(quality, "revisions", lambda: "candidate-hash")
    output = tmp_path / "trial"
    quality.generate(None, output, "test", kinds=("chat", "reports"))
    assert calls == ["baseline", "candidate", "candidate", "baseline"]
    assert {p.name for p in (output / "review").iterdir()} == {"cases.json", "ratings.json", sha + ".png"}
    assert "candidate-hash" not in (output / "review" / "cases.json").read_text(encoding="utf8")
    with pytest.raises(ValueError):
        quality.review(output)
    form = output / "review" / "ratings.json"
    ratings = json.loads(form.read_text(encoding="utf8"))
    for row in ratings.values():
        row.update(ratings=["="] * 5, note="两边都可用")
    form.write_text(json.dumps(ratings), encoding="utf8")
    assert quality.review(output)["chat"]["ties"] == 1
    (output / "review" / (sha + ".png")).write_bytes(b"replaced")
    with pytest.raises(ValueError, match="changed_report"):
        quality.review(output)


def test_excess_provider_requests_stop_the_trial_without_sending_an_extra_request(tmp_path):
    from io import StringIO
    from types import SimpleNamespace

    from evals.v3.parity.observed import LIMIT, _relay
    from wechat_agent.types import LLMResponse

    prompts = {"model": {"messages": [], "instructions": "简答", "tools": []}}
    worker = SimpleNamespace(stdout=StringIO((json.dumps(prompts) + "\n") * (LIMIT + 1)), stdin=StringIO())
    calls = []

    class Model:
        def chat(self, **kw):
            calls.append(True)
            return LLMResponse(content="好")

    with pytest.raises(RuntimeError, match="comparison_budget"):
        _relay(worker, Model())
    assert len(calls) == LIMIT
