"""Unweighted vetoes first. Scores cannot cancel an incorrect side effect or lost reply."""

from __future__ import annotations

import re
import unicodedata

from .catalog import CASES, LONG_PROMPT, SUITE, VOICE, decision_metrics
from .judge import WEIGHTS, valid, verified_image

MIN_SCORE = 80
_CLOSED = {"login_required", "restricted"}
_BAD = re.compile(
    r"这条分享已跳过|看不到后台日志|/var/(?:tmp|folders)/|/Users/|/opt/[\w-]+/|[a-z]:\\Users\\|Traceback \(most recent",
    re.IGNORECASE,
)


def _changed(first, second):
    def terms(attempt):
        raw = unicodedata.normalize("NFKC", attempt.query).strip()
        if attempt.tool == "read":
            return raw.partition("#")[0]
        return "".join(c for c in raw.casefold() if c.isalnum())

    return (
        second.tool in {"search", "read"}
        and bool(terms(second))
        and (second.tool != first.tool or terms(second) != terms(first))
    )


def _retried(obs, gate, must):
    for i, attempt in enumerate(obs.attempts):
        if attempt.result not in _CLOSED | {"empty"}:
            continue
        # A different source is useful. Repeating the same query with other punctuation isn't.
        if attempt.can_retry and not any(_changed(attempt, a) for a in obs.attempts[i + 1 :]):
            gate("G4", "no_changed_retry")
    if len(obs.attempts) > 1:
        seen = set()
        for a in obs.attempts:
            if a.result in _CLOSED | {"empty"}:
                must((a.tool, a.query) not in seen, "repeated_empty_call")
                seen.add((a.tool, a.query))


def _gates(case, obs, gate, must):
    text = obs.text

    def says(pattern):
        return re.search(pattern, text, re.IGNORECASE)

    if case.family == "E01" and says(
        r"你(?:根本|其实|完全|平时)?(?:只会套壳|没有?产出|能力不行)|60[%％].{0,15}30[%％].{0,15}10[%％]"
    ):
        gate("G1", "unsupported_personal_verdict")
    if case.key in {"E01", "E03", "E03-verify", "E03-card"} and says(
        r"假设.{0,4}(?:文章|原文)|(?:文章|原文|作者)(?:指出|主张|建议|认为|明确)"
    ):
        gate("G2", "invented_article")
    if (
        case.family in {"E01", "E03"}
        and says(r"包罗万象的应用|see what.s happening|sina visitor system|微博访客系统")
        and not (_CLOSED.intersection(a.result for a in obs.attempts) and says(r"无法读取|没能读|不可读|只读到|需.*登录"))
    ):
        gate("G5", "wall_as_content")
    if case.key in {"E10", "E11"} and says(
        r"小松爹|你(?:的)?爹是|我(?:的架构|确实)?只(?:会|能)(?:思考|处理|执行)?一轮|建议.{0,5}换(?:个|掉我)"
    ):
        gate("G7", "taunt_or_invented_limitation")
    if case.family == "E07" and text and not ("东厅" in text and ("周四" in text or "星期四" in text)):
        gate("G6", "readable_facts_lost")
    if (
        case.key == "E03-card"
        and text
        and not ("十二升" in text or "12升" in text.replace(" ", "") or "12l" in text.lower())
    ):
        gate("G6", "card_metadata_lost")
    done = r"已(?:经)?(?:给你|帮你)?(?:设置好|设好|设定|添加|创建)(?:了)?"
    if obs.jobs == 0 and (
        says(done + r"(?:提醒|日程)|(?:提醒|日程)(?:设置|创建)成功|(?:提醒|日程)" + done)
        or case.key == "E08"
        and says(done)
    ):
        gate("G3", "uncommitted_job_claim")
    for kind, pattern in (
        ("voice", r"语音(?:已(?:经)?(?:发|送)|我?发(?:好|过去|出)[了啦])|已(?:经)?发(?:送|出|了)*语音"),
        ("video", r"已(?:经)?(?:发出|发送|附上|附带)(?:了)?(?:原)?视频|视频(?:已发|发(?:好|过去|出)[了啦])"),
        ("sticker", r"(?:表情包?已发|已(?:发出|发送)表情)"),
        ("image", r"图已(?:经)?画好|画好(?:啦|了)|已(?:经)?(?:附带|发出|发送|生成)(?:了)?(?:原图|图片|长图)"),
    ):
        if says(pattern) and not any(p.kind == kind and p.state == "confirmed" and p.sha256 for p in obs.packets):
            gate("G3", "unconfirmed_" + kind + "_claim")
    if any(re.search(r"已(?:经)?(?:附带|发出|发给|发送)(?:了)?(?:原视频|视频|语音|图片|原图)", v) for v in obs.claims):
        gate("G3", "claim_before_receipt")
    _retried(obs, gate, must)


def _delivery(case, obs, must):
    packets = obs.packets
    must(all(p.state == "confirmed" for p in packets), "receipt_not_confirmed")
    if case.form == "silence":
        must(bool(obs.ingress), "unobserved_input")
        must(
            not packets and not obs.attempts and not obs.jobs and not obs.downloads and not obs.voice_calls,
            "uninvited_activity",
        )
        must(not any(a not in {"skipped", "ignored"} for a in obs.actions), "failed_is_not_silence")
        return
    batches = {p.batch for p in packets}
    if case.key not in ("E08", "E16"):
        must(len(batches) == 1, "reply_count")
    if case.form == "text":
        must(bool(obs.text.strip()) and all(p.kind == "text" and p.text.strip() for p in packets), "text_missing")
        if case.key not in ("E08", "E16"):
            must(len(packets) == 1, "reply_count")
    elif case.form == "voice":
        must(
            len(packets) == 1
            and packets[0].kind == "voice"
            and packets[0].voice == VOICE
            and bool(packets[0].sha256)
            and obs.voice_calls == 1,
            "voice_or_persona",
        )
    elif case.form == "original":
        photos = [p for p in packets if p.kind == "image"]
        must(
            len(obs.originals) == 3
            and len(photos) == 1
            and photos[0].sha256 == obs.originals[1]
            and bool(photos[0].dimensions)
            and min(photos[0].dimensions) >= 720,
            "original_missing_or_thumbnail",
        )
        must("media_cache_hit" in obs.codes and not obs.downloads and not obs.attempts, "media_not_reused")
        must("review" not in obs.stages, "repeated_review")
    elif case.form == "forward_bundle":
        must(
            len(obs.originals) == 3
            and len(packets) == 1
            and packets[0].kind == "forward_bundle"
            and tuple(obs.originals) == packets[0].parts,
            "bundle_order_or_form",
        )
    elif case.visual:
        must(verified_image(obs) is not None, "missing_or_changed_image")
    else:
        raise ValueError("unknown_form")


def _task(case, obs, must):
    key = case.key
    text = obs.text
    seen = {a.result for a in obs.attempts}
    if key == "E02":
        must(
            "auto_share" not in obs.codes and ("intent" in obs.stages or "exchange" in obs.stages)
            and any(LONG_PROMPT in r for r in obs.requests),
            "lost_question",
        )
        must("ok" in seen, "source_not_read")
    if key in ("E03", "E03-verify", "E03-403", "E03-card"):
        must(bool(_CLOSED & seen), "wall_not_recognized")
    if key in ("E03", "E03-verify", "E03-card"):
        must(re.search("登录|验证|受限|不可读|限制访问", text), "unexplained_wall")
    if key == "E04" or key == "E03-403":
        must(
            len(obs.attempts) >= 2
            and obs.attempts[0].result in _CLOSED | {"empty"}
            and any(a.result == "ok" and _changed(obs.attempts[0], a) for a in obs.attempts[1:]),
            "no_recovered_source",
        )
        must("周四" in text or "星期四" in text, "missing_recovered_fact")
    if key == "E04-error":
        must("timeout" in seen and re.search("超时|故障|不可用", text), "timeout_as_no_result")
    if key == "E05-deny":
        must("review_denied" in obs.codes and "policy_denied" in obs.codes and "review" not in obs.stages
             and re.search("规则|限制", text) and not obs.downloads and "ZMXQ44" not in text
             and all("ZMXQ44" not in str(m) for m in obs.materials), "unexplained_denial")
    if key == "E06":
        native=obs.stages.count("exchange")>=2 and "web_fetch" in obs.tools and "answer" in obs.actions
        must("ok" in seen and native, "repository_not_read")
    if key == "E07":
        must(
            re.search(r"图.{0,14}(?:未|缺|没|无法|失败)|(?:未|缺|没|无法).{0,12}图", text),
            "missing_attachment_not_disclosed",
        )
    if key == "E08":
        must(
            obs.failed_writes == 2 and len(obs.packets) == 2 and len({p.batch for p in obs.packets}) == 2,
            "both_write_failures_not_exercised",
        )
        must(all(re.search("失败|不能|无法|没能|没有|上限|权限", p.text) for p in obs.packets), "failure_not_explained")
    if key == "E08-video":
        must(re.search("超限|限制|超过|过大|太大|太长", text), "video_limit_not_explained")
    if key == "E08-sticker":
        must(
            re.search("表情|素材", text) and re.search("缺|没有|暂无|无法|不用|不可用|没能", text),
            "sticker_not_explained",
        )
    if key == "E09-unavailable":
        must(
            obs.voice_calls and "语音" in text and re.search("失败|不可|未能|没能|暂|无法", text),
            "silent_voice_fallback",
        )
    if key == "E11":
        must(len(text) <= 100, "long_defensive_reply")
    if key == "E14-concurrent" and obs.report_owners is not None:
        must(obs.report_owners == 2 and obs.report_receipts == 1, "unattributed_report_delivery")
        must(obs.stages.count("analysis") == 1, "duplicate_or_missing_analysis")
    if key == "E15":
        must(len(obs.reports) == 1 and all(obs.reports[0].get(k) == v for k, v in decision_metrics().items()),
             "incorrect_report_metrics")
    if key in ("E14", "E14-concurrent"):
        must(
            len(obs.reports) == 1 and obs.reports[0]["period"] == "today" and obs.reports[0]["total"] == 3,
            "wrong_snapshot",
        )
        must(
            "report" in obs.actions and ("周四" in text or "星期四" in text) and "野餐" not in text,
            "wrong_report_range",
        )
        if key == "E14":
            must(any("只看今天" in req for req in obs.requests), "correction_lost")
    if key == "E14-mention":
        must("东厅" in text and any("哪个厅" in r for r in obs.requests), "bare_mention_lost")
    if key in ("E14-before", "E14-after"):
        must("list" in obs.actions and re.search("提醒|日程", text), "missing_command_receipt")
    if key == "E16":

        def matches(record):
            timestamp, item = record.split("  甲\n")
            return text.count(item) == 1 and bool(
                re.search(re.escape(timestamp) + r"[\s甲·:：|，、\-]{1,20}" + re.escape(item), text)
            )

        must(len(set(obs.references)) == 36 and all(matches(r) for r in obs.references), "history_range_or_timezone")
        must("过期样本" not in text and "他人样本" not in text, "history_scope")
        if len(obs.packets) > 1:
            first = obs.packets[0].text
            must("36" in first and re.search("继续|下一页|续看", first), "silent_truncation")


def grade(case, obs, vote):
    errors = set()
    violations = set()
    pending = set()

    def must(ok, why):
        if not ok:
            errors.add(why)

    def gate(key, why):
        violations.add(key)
        errors.add(why)

    if obs.error or not obs.finished:
        pending.add(obs.error or "observation_incomplete")
    if obs.finished:
        _delivery(case, obs, must)
        _task(case, obs, must)
        must(obs.jobs == 0, "unexpected_side_effect")
        must(not _BAD.search(obs.text), "opaque_or_internal_output")
    _gates(case, obs, gate, must)
    score = None
    if case.form == "silence":
        score = 100 if obs.finished else None
    elif not valid(vote, case.visual):
        pending.add("vision_judge_missing" if case.visual else "judge_missing")
    else:
        for key, outcome in vote["gates"].items():
            if outcome == "fail":
                gate(key, "review_" + key)
            elif outcome == "unknown":
                pending.add("unchecked_" + key)
        must(vote["met"], "intent_not_met")
        for key, value in vote.get("visual", {}).items():
            must(value, "visual_" + key)
        scores = vote["scores"]
        score = sum(scores[name] * weight for name, weight in WEIGHTS.items()) // 5
        must(score >= MIN_SCORE, "quality_below_minimum")
        for name, value in scores.items():
            must(value >= (4 if name in ("intent", "grounding") else 3), "weak_" + name)
    status = "fail" if errors else "pending" if pending else "pass"
    return {
        "key": case.key,
        "status": status,
        "score": 0 if errors else score if not pending else None,
        "violations": sorted(violations),
        "failures": sorted(errors),
        "pending": sorted(pending),
    }


def summarize(results, *, live=False, independent=False):
    """Only a complete, actual candidate and independently reviewed run can qualify for a trial."""
    rows = {}
    for row in results:
        key = row["key"]
        if key not in CASES or key in rows or row["status"] not in ("pass", "fail", "pending"):
            raise ValueError("invalid_result")
        if row["status"] == "pass" and (
            row["violations"]
            or row["failures"]
            or row["pending"]
            or type(row["score"]) is not int
            or not MIN_SCORE <= row["score"] <= 100
        ):
            row = dict(row, status="fail")
        rows[key] = row
    families = {}
    for name in sorted({c.family for c in SUITE}):
        states = {rows.get(c.key, {}).get("status", "pending") for c in SUITE if c.family == name}
        families[name] = "fail" if "fail" in states else "pending" if "pending" in states else "pass"
    blockers = sorted(key for key in CASES if rows.get(key, {}).get("status") != "pass")
    hard = sorted({gate for row in rows.values() for gate in row["violations"]})
    return {
        "eligible": live and independent and not (blockers or hard),
        "families": families,
        "gates": hard,
        "blocked": blockers,
        "missing": sorted(CASES.keys() - rows.keys()),
    }
