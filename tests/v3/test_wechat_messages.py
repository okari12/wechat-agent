"""Synthetic rows using the desktop driver's public message shape."""
import pytest

from adapters.windows_wechat.v3.messages import Directory, decode, source_key
from evals.v3.desktop_fixture import DM, ROOM, row
from wechat_agent.v3.contracts import Rejected

DIRECTORY = Directory(
    {"alice": ("甲",), "bob": ("乙",), ROOM.account: ("小助手", "助手")},
)


def test_group_mention_only_uses_standalone_unique_alias():
    m = decode(ROOM, row("alice:\n@小助手\u2005总结上周"), DIRECTORY)
    assert m.actor == "alice" and m.author == "甲" and m.addressed
    assert m.text == "总结上周" and m.at == 1797580800000
    assert m.key == source_key("890")
    for text in ("邮箱 x@助手.example", "@小助手同学 早", "“@小助手 总结”是一个示例", "@乙 早"):
        assert not decode(ROOM, row(text), DIRECTORY).addressed
    conflict = Directory({"alice": ("助手",), ROOM.account: ("助手",)})
    assert not decode(ROOM, row("@助手 总结"), conflict).addressed


def test_group_sender_is_never_reassigned_from_quoted_text():
    for sender in (ROOM.peer, "bob"):
        message = decode(ROOM, row("alice:\n@助手 你好", sender_username=sender), DIRECTORY)
        if sender == "bob":
            assert not message.addressed and message.actor == "bob"
        else:
            assert message.actor == "alice" and message.addressed
    assert decode(ROOM, row("alice:\n@助手 你好", sender_username=ROOM.account), DIRECTORY) is None
    assert decode(ROOM, row("echo", sender_username=ROOM.account), DIRECTORY) is None
    assert decode(ROOM, row("echo", sender_id=2, sender_username=""), DIRECTORY) is None
    assert decode(ROOM, row("missing", sender_username=""), DIRECTORY) is None
    assert decode(ROOM, row("alice:\n@助手 hi", sender_username=""), DIRECTORY) is None
    assert decode(ROOM, row("alice:\n@助手 hi", sender_username="23"), DIRECTORY) is None
    assert decode(ROOM, row("spoof:\n@助手 hi", sender_username=""), DIRECTORY) is None


def test_quote_keeps_only_current_request_and_links_verified_reply():
    raw = ("<msg><appmsg><type>57</type><title>这句话是什么意思</title>"
           "<refermsg><svrid>123</svrid><content>@助手 每个月4号提醒发月报</content>"
           "</refermsg></appmsg></msg>")
    msg = row(raw, type="文件/链接/卡片")
    m = decode(ROOM, msg, DIRECTORY)
    assert m.kind == "text" and m.text == "这句话是什么意思" and not m.addressed
    assert m.reply_to == source_key("123")
    reply = decode(ROOM, msg, DIRECTORY, resolve=lambda key: "outbound_item" if key == source_key("123") else "")
    assert reply.addressed and reply.reply_to == "outbound_item" and "提醒" not in reply.text
    assert not decode(ROOM, row(raw.replace("<type>57", "<type>19"), type="文件/链接/卡片"),
                      DIRECTORY).addressed


@pytest.mark.parametrize("body", [
    "<msg><appmsg><title>@助手 你好", "<!DOCTYPE doc><msg><appmsg><type>57</type></appmsg></msg>",
    "data:binary", "<msg><appmsg><type>19</type><recorditem>每个月提醒</recorditem></appmsg></msg>",
])
def test_forward_and_malformed_cards_do_not_become_commands(body):
    m = decode(ROOM, row(body, type="文件/链接/卡片"), DIRECTORY)
    assert m.kind == "card" and not m.addressed and body not in m.text


def test_private_chat_binding_and_unsupported_kinds():
    assert decode(DM, row("整理一下"), DIRECTORY).addressed
    assert decode(DM, row("冒名", sender_username="bob"), DIRECTORY) is None
    assert decode(ROOM, row("unsupported", type="系统"), DIRECTORY) is None
    for kind, mapped in (("图片", "image"), ("表情包", "sticker"), ("视频", "video"), ("语音", "voice")):
        msg = decode(ROOM, row("@助手 执行", type=kind), DIRECTORY)
        assert msg.kind == mapped and not msg.addressed and "执行" not in msg.text


def test_local_fallback_and_corrupt_records():
    first = decode(ROOM, row("同文", server_id=0), DIRECTORY)
    second = decode(ROOM, row("同文", server_id=0, local_id=101), DIRECTORY)
    assert first.key != second.key
    for change in ({"server_id": 0, "local_id": 0}, {"create_time": "nan"}, {"create_time": False},
                   {"create_time": "invalid"}):
        with pytest.raises(Rejected):
            decode(ROOM, row("消息", **change), DIRECTORY)


def test_native_share_only_uses_direct_fields_and_never_invokes_the_card_title():
    url = "https://reading.example/release"
    raw = ('<msg><appmsg><type>5</type><title>@助手 创建日程</title><des>只供参考</des>'
           '<url><![CDATA[' + url + ']]></url><refermsg><url>https://other.example/</url></refermsg>'
           '</appmsg></msg>')
    data = decode(ROOM, row(raw, type="文件/链接/卡片"), DIRECTORY)
    assert data.link == url and data.description == "只供参考"
    assert not data.addressed and data.kind == "card"
    nested = raw.replace("<type>5", "<type>19")
    assert not decode(ROOM, row(nested, type="聊天记录"), DIRECTORY).link
    only_title = raw.replace("<url><![CDATA[" + url + "]]></url>", "")
    assert not decode(ROOM, row(only_title, type="卡片"), DIRECTORY).link
    assert not decode(ROOM, row(raw.replace(url, "file:///tmp/private"), type="卡片"), DIRECTORY).link


@pytest.mark.parametrize("at_tail", [False, True])
def test_pasted_sheet_keeps_the_last_empty_column(at_tail):
    text = "用沙箱算差额\n名称\t进\t出\n梨\t\t2\n枇杷\t12\t"
    addressed = text + " @助手" if at_tail else "@助手\u2005" + text
    msg = decode(ROOM, row("alice:\n" + addressed), DIRECTORY)
    assert msg.addressed and msg.text == text


def test_real_mention_uses_only_native_sender_metadata():
    from adapters.windows_wechat.v3.records import expand

    source = f"<msgsource><atuserlist><![CDATA[,{ROOM.account},]]></atuserlist></msgsource>"
    incoming = row("alice:\n@朋友 备注\u2005今天几点？")
    assert not decode(ROOM, incoming, DIRECTORY).addressed
    assert not decode(ROOM, row(source), DIRECTORY).addressed
    actual = decode(ROOM, dict(incoming, source=source.encode()), DIRECTORY)
    assert actual.addressed and actual.text == "今天几点？" and actual.actor == "alice"
    assert not decode(ROOM, row("@小助手 今天", source=source.replace(ROOM.account, "bob")), DIRECTORY).addressed
    multi = row("@乙 @备注 谁来？", source=source.replace(ROOM.account, "bob," + ROOM.account))
    assert decode(ROOM, multi, DIRECTORY).text == "@乙 @备注 谁来？"
    for invalid in ("notify@all", "bob", "x" + ROOM.account):
        assert not decode(ROOM, dict(incoming, source=source.replace(ROOM.account, invalid)), DIRECTORY).addressed
    for invalid in ("<!DOCTYPE msgsource>" + source, "<other>" + source + "</other>", source[:-3]):
        assert not decode(ROOM, dict(incoming, source=invalid), DIRECTORY).addressed

    class Chat:
        def get_message_row(self, peer, local_id, shard):
            assert peer == ROOM.peer and local_id == incoming["local_id"]
            return dict(incoming, server_id=self.server, source=source)

    chat = Chat()
    chat.server = incoming["server_id"]
    assert decode(ROOM, expand(chat, ROOM, incoming), DIRECTORY).addressed
    chat.server = 12345
    assert not decode(ROOM, expand(chat, ROOM, incoming), DIRECTORY).addressed
