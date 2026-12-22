"""A stopped model response cannot certify a quoted price or a device receipt."""

from dataclasses import replace

import pytest

from .native_support import ARTICLE, receive, run
from .support import ALICE, ROOM, deliver
from .test_compound_tasks import SCHEDULE, SECOND
from .test_compound_tasks import combined as combined  # noqa: PLC0414
from .test_diagnostics import data, followup
from .test_hosted_image import ALLOW, DRAW, ORDER, preview
from .test_hosted_image import paid as paid  # noqa: PLC0414
from .test_read_assets import MEDIA, approved, load
from .test_read_assets import gallery as gallery  # noqa: PLC0414
from .test_task_goals import LOOKUP, PRICE, SEARCH_MUSEUM, results


@pytest.mark.parametrize("caption", ["这是我挑的两张原图。", "提示里写着“发送成功”，别看漏了。", "你收到了吗？"])
def test_original_caption_cannot_predict_a_wechat_confirmation(gallery, caption):
    r = gallery
    load(r, 2)
    r.model.replies.extend([approved(r, (1, 0)), caption])
    rid = run(r, MEDIA)
    assert r.app.status(ROOM, ALICE, rid)["delivery"] == ["pending"] * 3
    message = deliver(r).text
    assert message == caption
    assert r.app.status(ROOM, ALICE, rid)["delivery"] == ["confirmed", "pending", "pending"]


def test_generated_but_unselected_picture_explains_the_failure_on_follow_up(paid):
    r = paid
    r.model.replies = [DRAW, ALLOW, preview(r), "准备好了。", "还没选图，先不发。"]
    rid = run(r, ORDER)
    assert deliver(r).text == "还没选图，先不发。"
    info = data(r, rid)
    assert info["status"] == "partial"
    assert any(s["safe_code"] == "attachment_unselected" for s in info["steps"])
    assert "attachment_unselected" in str(followup(r)["last_issue"])
    assert len(r.paid) == 1 and not r.app.delivery.claim(ROOM, "desk")


@pytest.mark.parametrize(
    "title,body,response",
    [
        (ARTICLE.title, ARTICLE.text, "上海科技馆成人票价999元。"),
        ("上海科技馆", "周六成人票 60 元。", "周六成人票价 999 元。"),
        ("上海海洋馆", "周六成人票 999 元。", "周六票价 999 元。"),
        ("上海科技馆", "周六开门，预约电话 999。", "周六票价 999 元。"),
        ("上海科技馆", "周六可预约。", "票价还不知道。"),
        ("上海科技馆", "周六成人票 60 元。", "门票免费。"),
    ],
)
def test_unsubstantiated_price_cannot_complete_the_read_even_after_handoff(combined, title, body, response):
    r = combined
    r.web.pages = [[replace(ARTICLE, title=title, text=body)]]
    r.model.replies = [SCHEDULE, SEARCH_MUSEUM, response, response]
    rid = receive(r, LOOKUP + SECOND)
    assert r.app.work_one(lane="chat") == rid
    profile = r.app.native_read
    r.app.close()
    r.app = r.reopen(profile)
    assert r.app.work_one(lane="share") == rid
    message = deliver(r).text
    assert "999" not in message.split("已设置")[0] and "免费" not in message
    assert (response if "不知道" in response else "核实") in message
    assert "已设置" in message and len(r.app.jobs(ROOM, ALICE)) == 1
    assert [(v["result"], v["safe_code"]) for v in results(r, rid)] == [
        ("failed", "price_unverified"),
        ("completed", "ok"),
    ]
    ctx = followup(r)
    assert ctx["last_activity"]["goals"] == data(r, rid)["goals"]
    assert not r.app.delivery.claim(ROOM, "desk")


@pytest.mark.parametrize(
    "body,response",
    [
        (PRICE, "周六成人票 60.00 元。"),
        ("成人票 ¥60.00", PRICE),
        ("本周六免门票。", "周六免门票。"),
    ],
)
def test_public_price_can_be_grounded_without_matching_the_exact_wording(combined, body, response):
    r = combined
    r.web.pages = [[replace(ARTICLE, title="上海科技馆", text=body)]]
    r.model.replies = [SCHEDULE, SEARCH_MUSEUM, response]
    rid = run(r, LOOKUP + SECOND)
    assert response in deliver(r).text
    assert [v["result"] for v in results(r, rid)] == ["completed", "completed"]
    assert len(r.model.calls) == 3


def test_corrected_price_is_used_without_repeating_the_write(combined):
    r = combined
    r.web.pages = [[replace(ARTICLE, title="上海科技馆", text=PRICE)]]
    r.model.replies = [SCHEDULE, SEARCH_MUSEUM, "票价 999 元。", PRICE]
    rid = run(r, LOOKUP + SECOND)
    message = deliver(r).text
    assert "999" not in message.split("已设置")[0] and "60" in message
    assert len(r.app.jobs(ROOM, ALICE)) == 1 and len(r.model.calls) == 4
    assert [v["result"] for v in results(r, rid)] == ["completed", "completed"]


@pytest.mark.parametrize("reply", ["已收到你的消息。", "我已经收到你发来的文字了。"])
def test_acknowledging_user_input_does_not_assert_outgoing_delivery(trial, reply):
    trial.model.replies = [reply]
    run(trial, "能看见我说的话吗")
    assert deliver(trial).text == reply


def test_wrong_currency_does_not_match_a_local_price_and_is_explainable(trial):
    r = trial
    r.web.pages = [[replace(ARTICLE, title="上海科技馆", text=PRICE)]]
    r.model.replies = [SEARCH_MUSEUM, "周六是 60 美元。", "周六是 60 美元。"]
    rid = run(r, LOOKUP)
    message = deliver(r).text
    assert "美元" not in message and "核实价格" in message
    assert any(s["safe_code"] == "price_unverified" for s in data(r, rid)["steps"])
    assert "price_unverified" in str(followup(r)["last_issue"])
