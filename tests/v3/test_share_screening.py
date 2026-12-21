import pytest

from wechat_agent.v3 import share_review


@pytest.mark.parametrize(
    ("sample", "strict", "relaxed"),
    [
        ("未成年性暗示", "minor_safety", "minor_safety"),
        ("中国政治", "cn_politics", "cn_politics"),
        ("成人内容与中国政治", "explicit_sexual", "cn_politics"),
        ("成人内容", "explicit_sexual", ""),
        ("性交易", "sexual_services", ""),
        ("出门看风景", "", ""),
    ],
)
@pytest.mark.parametrize("enabled", [False, True])
def test_local_screening_uses_categories_not_reasons(
    monkeypatch, sample, strict, relaxed, enabled
):
    monkeypatch.setenv("WECHAT_V3_RELAX_SCREEN", str(int(enabled)))
    monkeypatch.setattr(
        share_review, "verdict", lambda app, run, decision: decision.category
    )
    category = relaxed if enabled else strict
    assert share_review.denies(sample) == bool(category)
    assert share_review.screen(None, None, text=sample) == category
