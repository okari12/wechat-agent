"""Only the host may confirm a durable change or a device receipt."""

import pytest

from wechat_agent.v3.reply_claims import honest

from .native_support import run
from .support import ALICE, ROOM, deliver


@pytest.mark.parametrize("request_text,answer", [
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
])
def test_natural_prose_is_not_a_receipt(trial, request_text, answer):
    trial.model.replies = [answer]
    run(trial, request_text)
    assert deliver(trial).text == answer
    assert len(trial.model.calls) == 1


@pytest.mark.parametrize("claim", [
    "我帮你设好了闹钟。", "提醒已设置。", "提醒设置成功。", "我设好闹钟了。", "提醒取消成功。", "我把提醒删了。", "已将提醒取消。", "日程已改期。", "提醒已经取消。", "闹钟取消了。",
    "我帮你改到周五了。", "好，改到5号了。", "日程我帮你改好了。", "定时任务已经删掉了。",
    "已经保存到长期记忆。", "长期记忆已保存。", "偏好已经记住了。", "微信已签收。",
    "消息已送达。", "已经发出来了。", "图片发送成功。", "对方已收到。", "我到时会提醒你。",
])
def test_forged_receipt_is_blocked_even_in_a_copy_edit(claim):
    assert "没有可核实" in honest(claim, "帮我改一段文案")
    assert "回执" in honest(claim, "帮我润色", has_attachments=True)


@pytest.mark.parametrize("question,answer", [
    ("把提醒改到明天", "我帮你改好了。"),
    ("把发月报改到每月5号", "两条都改好了。"),
    ("帮我记住喜欢喝茶", "好，记住了。"),
    ("这份偏好存进长期记忆", "我记下了。"),
])
def test_short_acknowledgements_cannot_confirm_an_uncommitted_action(trial, question, answer):
    trial.model.replies = [answer, answer]
    run(trial, question)
    assert answer not in deliver(trial).text
    assert not trial.app.jobs(ROOM, ALICE) and not trial.app.memories(ROOM, ALICE)


@pytest.mark.parametrize("bad", ["已经发出来了。", "微信已签收！", "图片发送成功；", "日程已经改期。"])
def test_remove_only_unconfirmed_sentence_and_keep_quotes_and_persona(bad):
    first = "选青松馆吧，能省 6 元。"
    last = "至于「微信已签收。」，那是示例里的原话。"
    assert honest(first + bad + last, "分析并发图", has_attachments=True) == first + last
    assert honest(bad + "\n" + first, "附上图", has_attachments=True) == first
    assert honest(first + "\n" + bad, "看下", has_attachments=True) == first
