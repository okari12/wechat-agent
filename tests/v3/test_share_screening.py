import pytest

from wechat_agent.v3.web import screening as share_review


@pytest.mark.parametrize(
    ("sample", "category"),
    [
        ("未成年性暗示", "minor_safety"),
        ("未成年性交易", "minor_safety"),
        ("未成年性·交·易", "minor_safety"),
        ("未成年成人内容与中国政治", "minor_safety"),
        ("中国政治", "cn_politics"),
        ("成人内容与中国政治", "cn_politics"),
        ("儿子大了，该知道约炮和嫖娼的区别了", ""),
        ("成人内容", ""),
        ("性交易", ""),
        ("出门看风景", ""),
    ],
)
@pytest.mark.parametrize("enabled", [False, True])
def test_local_screening_uses_categories_not_reasons(monkeypatch, sample, category, enabled):
    monkeypatch.setenv("WECHAT_V3_RELAX_SCREEN", str(int(enabled)))
    monkeypatch.setattr(share_review, "verdict", lambda app, run, decision: decision.category)
    assert share_review.denies(sample) == bool(category)
    assert share_review.screen(None, None, text=sample) == category
