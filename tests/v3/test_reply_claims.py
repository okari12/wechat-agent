"""Only the host may confirm a durable change or a device receipt."""

import pytest

from .native_support import run
from .support import ALICE, ROOM, deliver


@pytest.mark.parametrize(
    "request_text,answer",
    [
        ("帮我改一段文案", "我帮你改好了：等风来，也等你来。"),
        ("润色这句：提醒同学带好门票", "我帮你改好了：提醒大家出门前带上票。"),
        ("润色一下这句", "我已经修改好了：窗外是春天。"),
        ("语气柔和一点", "改好了，读读这一版。"),
        ("你能帮我做什么", "可以帮你记住偏好。"),
        ("今天不许偷懒哦", "记住了。"),
        ("明天吃面！", "好，记住了！"),
        ("这是道脑筋急转弯", "我记住了，下次换我出题。"),
        ("刚才她怎么说？", "她的原话是「提醒已设好。微信已送达。」"),
        ("没有收据怎么办", "暂时没有送达回执，还不能确认。"),
    ],
)
def test_natural_prose_is_not_a_receipt(trial, request_text, answer):
    trial.model.replies = [answer]
    run(trial, request_text)
    assert deliver(trial).text == answer
    assert len(trial.model.calls) == 1


@pytest.mark.parametrize(
    "snippet",
    [
        "微信已签收。",
        "已经发出来了。",
        "已保存到长期记忆。",
        "我帮你设好了闹钟。",
        "日程已经改期。",
    ],
)
def test_example_prose_cannot_create_a_transaction_or_delivery_receipt(trial, snippet):
    text = f"例句可以写成「{snippet}」"
    trial.model.replies = [text]
    run(trial, "给我写一句例句")
    assert not trial.app.jobs(ROOM, ALICE) and not trial.app.memories(ROOM, ALICE)
    with trial.app.store.read() as db:
        assert not db.execute("SELECT 1 FROM receipts").fetchone()
        assert [tuple(p) for p in db.execute("SELECT kind,state FROM outbox")] == [("text", "pending")]
    assert deliver(trial).text == text


@pytest.mark.parametrize(
    "question,answer",
    [
        ("把提醒改到明天", "我帮你改好了。"),
        ("把发月报改到每月5号", "两条都改好了。"),
        ("帮我记住喜欢喝茶", "好，记住了。"),
        ("这份偏好存进长期记忆", "我记下了。"),
    ],
)
def test_short_acknowledgements_cannot_confirm_an_uncommitted_action(trial, question, answer):
    trial.model.replies = [answer, answer]
    run(trial, question)
    assert deliver(trial).text == answer
    assert not trial.app.jobs(ROOM, ALICE) and not trial.app.memories(ROOM, ALICE)
