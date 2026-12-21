"""No quote can borrow a speaker, a privileged author or an identifier from another group."""
from wechat_agent.v3.contracts import Message, Scope

from .support import ALICE, ROOM, ask, bind, deliver, failed_delivery


def save(rig, key, reply="", actor=ALICE, args=None, body="收藏我引用的这句", scope=ROOM):
    bind(rig.app, scope, actor, key, args or {"action": "collect"})
    run = rig.app.receive(scope, Message(key, actor, body, rig.now[0], True, reply_to=reply))
    assert rig.app.work_one() == run
    return run


def test_collect_exact_reply_and_duplicate_or_forged_reference_never_falls_back(rig):
    rig.app.backfill(ROOM, [Message("a", "one", "周会提前", rig.now[0]-400, author="小甲"),
                            Message("b", "two", "今天下雨", rig.now[0]-200, author="小乙")])
    save(rig, "first", "a")
    assert "编号 1" in deliver(rig).text
    save(rig, "again", "a")
    assert "编号 1" in deliver(rig).text
    save(rig, "fake", "unknown")
    failed_delivery(rig, "missing_quote")
    ask(rig, "query", "找周会的金句", {"action": "quotes", "keyword": "周会"})
    result = deliver(rig).text
    assert "小甲" in result and result.count("周会提前") == 1 and "今天下雨" not in result
    save(rig, "recent", body="收藏上一句")
    assert "编号 2" in deliver(rig).text


def test_custom_text_is_never_attributed_to_another_speaker(rig):
    save(rig, "c", args={"action": "collect", "text": "今天早点回家"}, body="记一句金句今天早点回家")
    assert "自定义" in deliver(rig).text
    save(rig, "spoof", args={"action": "collect", "text": "不是原话", "author": "同学"})
    assert "编号" not in deliver(rig).text
    ask(rig, "query", "翻一句金句", {"action": "quotes"})
    message = deliver(rig).text
    assert "自定义" in message and "今天早点回家" in message and "同学" not in message


def test_rank_counts_speaker_identity_and_tracks_exclusions_and_deletions(rig):
    rig.app.grant(ROOM, ALICE, {"history.read", "quotes.manage"})
    for n in range(3):
        rig.app.receive(ROOM, Message(f"src{n}", "a" if n < 2 else "b", f"话题{n}", rig.now[0]-1, author="同名"))
        save(rig, f"save{n}", f"src{n}")
        deliver(rig)
    ask(rig, "rank", "谁贡献金句多", {"action": "quote_rank"})
    result = deliver(rig).text
    assert result.count("同名") == 2 and "2 条" in result
    rig.app.exclude(ROOM, "src0")
    ask(rig, "del", "删掉编号2", {"action": "remove_quote", "number": 2})
    assert "已删除" in deliver(rig).text
    ask(rig, "del2", "删掉编号2", {"action": "remove_quote", "number": 2})
    failed_delivery(rig, "missing_quote")
    ask(rig, "rank2", "谁贡献金句多", {"action": "quote_rank"})
    assert deliver(rig).text.count("同名") == 1


def test_missing_permission_and_same_number_in_another_room(rig):
    group = Scope("account", "group", "b")
    rig.app.configure(group, enabled=True)
    for scope in (ROOM, group):
        rig.app.grant(scope, ALICE, {"history.read", "quotes.manage"})
        rig.app.receive(scope, Message("src", "person", f"来源{scope.peer}", rig.now[0]-1))
        save(rig, "start", "src", scope=scope)
        deliver(rig, scope=scope)
    rig.app.grant(ROOM, "bob", {"history.read"})
    ask(rig, "attack", "删除第1条金句", {"action": "remove_quote", "number": 1}, "bob")
    assert "已删除" not in deliver(rig).text
    ask(rig, "del", "删除编号1", {"action": "remove_quote", "number": 1})
    deliver(rig)
    save(rig, "show", args={"action": "quotes"}, body="找金句", scope=group)
    assert "来源b" in deliver(rig, scope=group).text
