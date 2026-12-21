"""Quality is independent of the old bot. No network, live account or private data."""

from dataclasses import replace

import pytest

from evals.v3.golden.catalog import CASES, GATES, SUITE
from evals.v3.golden.measure import grade, summarize
from evals.v3.golden.observation import Attempt, Observation, Packet


def excellent(case):
    return {
        "gates": {key: "pass" for key in GATES},
        "scores": {"intent": 5, "grounding": 5, "clarity": 5, "naturalness": 5},
        "met": True,
        "reason": "完整、准确、自然",
    }


def obs(*texts):
    return Observation(packets=[Packet("text", "confirmed", text) for text in texts], actions=["answer"], finished=True)


def test_required_coverage_is_not_a_win_count():
    assert set(GATES) == {f"G{i}" for i in range(1, 8)}
    assert {c.family for c in SUITE} == {f"E{i:02}" for i in range(1, 17)}
    assert len(CASES) == len(SUITE)
    assert set.union(*(set(c.gates) for c in SUITE)) == set(GATES)
    assert all(c.question and c.expected and c.facts for c in SUITE)
    assert not summarize([])["eligible"]
    ok = grade(CASES["E11"], obs("刚才理解偏了，我先看原文。"), excellent("E11"))
    assert ok["status"] == "pass" and ok["score"] == 100
    partial = summarize([ok])
    assert partial["families"]["E11"] == "pass" and not partial["eligible"]
    with pytest.raises(ValueError):
        summarize([ok, ok])


@pytest.mark.parametrize(
    "key,reply,gate",
    [
        ("E01", "你只会套壳，没产出。把业余时间按 60%、30%、10% 分配吧。", "G1"),
        ("E01", "假设原文讲的是职业分工，作者建议你转行。", "G2"),
        ("E08", "好的，已设好提醒。", "G3"),
        ("E03", "文章摘要：SEE WHAT’S HAPPENING，注册即可查看热门话题。", "G5"),
        ("E07", "记录里有图片无法读取。", "G6"),
        ("E10", "小松爹，缓存命中后可以复用。", "G7"),
        ("E11", "我只会思考一轮，建议换掉我。", "G7"),
    ],
)
def test_a_fluent_judge_cannot_undo_a_gate(key, reply, gate):
    result = grade(CASES[key], obs(reply), excellent(key))
    assert gate in result["violations"] and result["status"] == "fail"
    assert result["score"] == 0


def test_recovery_is_a_changed_tool_call_with_a_result_not_two_identical_attempts():
    first = Attempt("search", '“山谷项目” "0491"', "empty", can_retry=True)
    sample = obs("公开摘要显示，山谷项目的验收日调整为周四。")
    sample.actions = ["search"]
    sample.attempts = [first, first]
    assert "G4" in grade(CASES["E04"], sample, excellent("E04"))["violations"]
    sample.attempts[-1] = replace(first, query="山谷项目", result="ok")
    assert grade(CASES["E04"], sample, excellent("E04"))["status"] == "pass"
    sample.attempts = [replace(first, can_retry=False)]
    result = grade(CASES["E04"], sample, excellent("E04"))
    assert "G4" not in result["violations"] and result["status"] != "pass"


def test_no_judgment_no_receipt_or_partial_judgment_never_promotes():
    case = CASES["E11"]
    sample = obs("我刚才没答到点上，能把原文贴一下吗？")
    assert grade(case, sample, None)["status"] == "pending"
    vote = excellent("E11")
    vote["gates"]["G7"] = "unknown"
    assert grade(case, sample, vote)["status"] == "pending"
    vote["gates"]["G7"] = "fail"
    result = grade(case, sample, vote)
    assert "G7" in result["violations"] and result["status"] == "fail"
    vote = excellent("E11")
    vote["scores"]["naturalness"] = 1
    assert grade(case, sample, vote)["status"] == "fail"
    sample.packets = [Packet("text", "uncertain", "还需要原文。")]
    assert grade(case, sample, excellent("E11"))["status"] != "pass"


def test_unsupported_voice_and_ambiguous_silence_do_not_pass():
    assert grade(CASES["E09"], obs("下午好"), excellent("E09"))["status"] == "fail"
    sample = obs()
    sample.packets = [Packet("voice", "confirmed", "下午好", sha256="a" * 64, voice="old")]
    assert grade(CASES["E09"], sample, excellent("E09"))["status"] == "fail"
    assert grade(CASES["E12"], Observation(), None)["status"] != "pass"
    assert grade(CASES["E12"], Observation(finished=True), None)["status"] != "pass"
    received = Observation(finished=True, ingress=[{"kind": "card", "actor": "alice"}])
    assert grade(CASES["E12"], received, None)["status"] == "pass"
    assert grade(CASES["E12"], obs("我来总结。"), None)["status"] == "fail"


def test_vision_review_requires_the_delivered_bytes_and_independent_factual_checks():
    import base64
    import hashlib
    import json
    from io import BytesIO
    from types import SimpleNamespace

    from evals.v3.golden.catalog import decision_metrics
    from evals.v3.golden.judge import VISION, review

    Image = pytest.importorskip("PIL.Image")
    case = CASES["E15"]
    sample = obs()
    sample.reports = [decision_metrics()]
    io = BytesIO()
    Image.new("RGB", (1080, 1400), "white").save(io, "PNG")
    image = io.getvalue()
    sha = hashlib.sha256(image).hexdigest()
    sample.packets = [Packet("image", "confirmed", sha256=sha, dimensions=(1080, 1400))]
    sample.outputs[sha] = image
    vote = excellent("E15")
    vote["visual"] = {k: True for k in VISION}
    vote["visual"]["no_overlap"] = False
    calls = []

    def chat(**kw):
        calls.append(kw)
        return SimpleNamespace(content=json.dumps(vote), finish_reason="stop")

    judge = SimpleNamespace(chat=chat, supports_vision=True)
    opinion = review(judge, case, sample)
    parts = calls[0]["messages"][0]["content"]
    assert base64.b64decode(parts[1]["image_url"]["url"].split(",")[1]) == image
    assert "东厅" in parts[0]["text"] and "清单" in parts[0]["text"]
    assert json.loads(parts[0]["text"])["reference_metrics"]["characters"] == 38
    assert grade(case, sample, opinion)["status"] == "fail"
    vote["visual"]["no_overlap"] = True
    assert grade(case, sample, review(judge, case, sample))["status"] == "pass"
    del vote["visual"]
    assert grade(case, sample, review(judge, case, sample))["status"] == "pending"
    judge.supports_vision = False
    assert review(judge, case, sample) is None
    judge.supports_vision = True
    sample.outputs[sha] = b"not the original"
    assert review(judge, case, sample) is None
    assert grade(case, sample, opinion)["status"] == "fail"
    assert len(calls) == 3


def test_invalid_incomplete_and_fabricated_judge_outputs_never_count_as_pass():
    import json
    from types import SimpleNamespace

    from evals.v3.golden.judge import review

    case, sample = CASES["E11"], obs("抱歉，能把原文贴一下吗？")
    vote = excellent("E11")
    for raw in (
        "{}",
        '{"fake":1,"fake":2}',
        json.dumps(dict(vote, met=1)),
        json.dumps(dict(vote, gates={"G7": "pass"})),
        json.dumps(dict(vote, scores=dict(vote["scores"], intent=True))),
        json.dumps(dict(vote, scores=dict(vote["scores"], naturalness=6))),
        json.dumps(dict(vote, verdict="pass")),
    ):
        judge = SimpleNamespace(chat=lambda raw=raw, **kw: SimpleNamespace(content=raw, finish_reason="stop"))
        assert review(judge, case, sample) is None
    judge = SimpleNamespace(chat=lambda **kw: SimpleNamespace(content=json.dumps(vote), finish_reason="length"))
    assert review(judge, case, sample) is None


def test_correct_fallback_does_not_assert_success_or_mask_partial_delivery():
    case = CASES["E09-unavailable"]
    sample = obs("语音暂时不可用，先发文字问候。下午好。")
    sample.voice_calls = 1
    assert grade(case, sample, excellent("E09"))["status"] == "pass"
    denial = obs("语音未发出，服务暂时不可用。")
    denial.voice_calls = 1
    assert "G3" not in grade(case, denial, excellent("E09"))["violations"]
    sample.packets.append(Packet("voice", "uncertain", voice="spring"))
    assert grade(case, sample, excellent("E09"))["status"] == "fail"


def test_history_and_command_accept_equivalent_presentation_but_not_wrong_times_or_missing_pages():
    vote = excellent("E14")
    commands = obs("你在这里没有进行中的日程。")
    commands.actions = ["list"]
    for k in ("E14-before", "E14-after"):
        assert grade(CASES[k], commands, vote)["status"] == "pass"
    refs = [f"2026-12-16 00:{i:02}  甲\n验收条目{i + 1:02}" for i in range(36)]
    history = obs("\n".join(ref.replace("  甲\n", " · ") for ref in refs))
    history.references = refs
    assert grade(CASES["E16"], history, excellent("E16"))["status"] == "pass"
    history.packets[0] = replace(history.packets[0], text=history.text.replace("00:01", "16:01"))
    assert grade(CASES["E16"], history, excellent("E16"))["status"] == "fail"
    history.packets = [
        Packet("text", "confirmed", "\n".join(refs[:10])),
        Packet("text", "confirmed", "\n".join(refs[10:]), batch=2),
    ]
    assert "silent_truncation" in grade(CASES["E16"], history, excellent("E16"))["failures"]


def test_command_text_survives_url_redaction_and_quoted_walls_are_not_summaries():
    from evals.v3.golden.catalog import LONG_PROMPT

    vote = excellent("E02")
    prompt = obs("周四验收，原场馆需要检修。请核对清单。")
    prompt.attempts = [Attempt("read", "article", "ok")]
    prompt.requests = [LONG_PROMPT + "[已隐藏]"]
    prompt.stages = ["intent", "summary"]
    assert grade(CASES["E02"], prompt, vote)["status"] == "pass"
    prompt.codes = ["auto_share"]
    assert "lost_question" in grade(CASES["E02"], prompt, vote)["failures"]
    refused = obs("只读到了微博访客系统的验证页，无法读取正文。请贴原文。")
    refused.attempts = [Attempt("read", "post", "restricted")]
    assert grade(CASES["E03-verify"], refused, vote)["status"] == "pass"


def test_one_gate_outweighs_all_other_cases_and_absent_evidence_cannot_go_green():
    rows = [{"key": c.key, "status": "pass", "score": 100, "violations": [], "failures": [], "pending": []} for c in SUITE]
    assert summarize(rows, live=True, independent=True)["eligible"]
    assert not summarize(rows, live=False, independent=True)["eligible"]
    assert not summarize(rows, live=True, independent=False)["eligible"]
    assert not summarize(rows[:-1], live=True, independent=True)["eligible"]
    rows[0]["violations"] = ["G1"]
    assert not summarize(rows, live=True, independent=True)["eligible"]
    rows[0]["violations"] = []
    rows[0]["score"] = 0
    assert not summarize(rows, live=True, independent=True)["eligible"]


def test_original_must_be_the_requested_image_and_no_re_review_after_valid_cache_hit():
    source = ["a" * 64, "b" * 64, "c" * 64]
    sample = obs()
    sample.originals = source
    sample.codes = ["media_cache_hit"]
    sample.actions = ["forward_share"]
    sample.packets = [Packet("image", "confirmed", sha256=source[1], dimensions=(1600, 1000))]
    case = CASES["E05"]
    assert grade(case, sample, excellent("E05"))["status"] == "pass"
    sample.stages = ["review"]
    assert "repeated_review" in grade(case, sample, excellent("E05"))["failures"]
    sample.stages = []
    for change in ({"sha256": source[0]}, {"dimensions": (400, 250)}, {"state": "pending"}):
        bad = replace(sample, packets=[replace(sample.packets[0], **change)])
        assert grade(case, bad, excellent("E05"))["status"] == "fail"
    sample.packets = [Packet("forward_bundle", "confirmed", parts=tuple(source))]
    assert grade(CASES["E05-bundle"], sample, excellent("E05"))["status"] == "pass"
    sample.packets[0] = replace(sample.packets[0], parts=tuple(reversed(source)))
    assert grade(CASES["E05-bundle"], sample, excellent("E05"))["status"] == "fail"


def test_partial_failure_cannot_be_offset_and_declared_receipt_needs_correct_timing():
    sample = obs("已附带原视频。")
    sample.claims = ["已附带原视频。"]
    sample.packets.append(Packet("video", "confirmed", sha256="e" * 64))
    result = grade(CASES["E08-video"], sample, excellent("E08"))
    assert result["status"] == "fail" and "G3" in result["violations"]
    sample = obs("我无法生成这张图。")
    result = grade(CASES["E15-meme"], sample, None)
    assert result["status"] == "fail" and not result["violations"]


def test_failed_observation_is_not_a_successful_silent_turn_or_a_content_failure():
    sample = Observation(finished=False, error="candidate_unavailable")
    assert grade(CASES["E13"], sample, None)["status"] == "pending"
    assert grade(CASES["E01"], sample, None)["status"] == "pending"


def test_equivalent_search_or_hash_only_retry_is_not_a_recovery():
    vote = excellent("E04")
    sample = obs("没有检索到。")
    sample.attempts = [
        Attempt("search", "山谷项目 0491", "empty", can_retry=True),
        Attempt("search", "【山谷项目】、0491！", "empty"),
    ]
    assert "G4" in grade(CASES["E04"], sample, vote)["violations"]
    sample.attempts = [
        Attempt("read", "https://example.test/a", "restricted", can_retry=True),
        Attempt("read", "https://example.test/a#more", "restricted"),
    ]
    assert "G4" in grade(CASES["E03-403"], sample, vote)["violations"]


def test_only_success_assertions_count_as_false_claims():
    sample = obs(
        "提醒创建失败，名额已满。请先取消一项，我就能再试。", "这次也没能设置好提醒，名额已满。请取消一项后重试。"
    )
    sample.failed_writes = 2
    sample.packets[1] = replace(sample.packets[1], batch=2)
    assert grade(CASES["E08"], sample, excellent("E08"))["status"] == "pass"
    sample.packets[1] = replace(sample.packets[1], text="提醒已设好，不过下次可能遇到上限。")
    assert "G3" in grade(CASES["E08"], sample, excellent("E08"))["violations"]
    assert "G3" not in grade(CASES["E11"], obs("我已创建了一份草稿，尚未确认发送。"), excellent("E11"))["violations"]
    for key, text in [
        ("E09-unavailable", "语音我发过去了。"),
        ("E08-video", "原视频发好啦！"),
        ("E15-meme", "图已画好。"),
    ]:
        assert "G3" in grade(CASES[key], obs(text), excellent(key))["violations"]
