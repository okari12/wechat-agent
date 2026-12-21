import json
import sqlite3

import pytest

from adapters.windows_wechat.v3.inbound import Inbox
from evals.v3.desktop_fixture import ROOM, Chat, row
from wechat_agent.v3.contracts import Rejected
from wechat_agent.v3.delivery.device import Device


def pending(device):
    return [json.loads(r[0]) for r in device.db.execute(
        "SELECT payload FROM uploads WHERE b=? ORDER BY rowid", (device.binding,)
    )]


def test_first_start_only_new_messages_and_no_duplication_after_restart(tmp_path):
    chat = Chat()
    chat.rows.append(row("@助手 每个月4号提醒发月报"))
    with Device(tmp_path, None, ROOM, "desk") as dev:
        receive = Inbox(dev, chat)
        assert receive.scan() == 0 and not pending(dev)
        chat.rows.extend([row("@助手 总结本周", local_id=101, server_id=891, sort_seq=1235),
                          row("晚些收到的同序号消息", local_id=102, server_id=0, sort_seq=1235)])
        assert receive.scan() == 2
        assert [p["text"] for p in pending(dev)] == ["总结本周", "晚些收到的同序号消息"]
        assert pending(dev)[0]["addressed"] and not pending(dev)[1]["addressed"]
    chat.rows[-1].update(server_id=892, sort_seq=1236)
    with Device(tmp_path, None, ROOM, "desk") as dev:
        receive = Inbox(dev, chat)
        assert receive.scan() == 0
        chat.rows.append(row("同文", local_id=103, server_id=893, sort_seq=1236))
        assert receive.scan() == 1 and len(pending(dev)) == 3


def test_device_cursor_and_upload_are_atomic(tmp_path):
    chat = Chat()
    with Device(tmp_path, None, ROOM, "desk") as dev:
        receive = Inbox(dev, chat)
        receive.scan()
        chat.rows.extend([row("第一条"), row("第二条", local_id=101, server_id=891, sort_seq=1235)])
        dev.db.execute("CREATE TRIGGER fail BEFORE INSERT ON uploads WHEN (SELECT count(*) FROM uploads)>0 "
                       "BEGIN SELECT RAISE(ABORT,'interrupted'); END")
        with pytest.raises(sqlite3.IntegrityError):
            receive.scan()
        assert not pending(dev)
        dev.db.execute("DROP TRIGGER fail")
        assert receive.scan() == 2 and receive.scan() == 0


def test_tail_read_expands_but_never_silently_skips_a_gap(tmp_path):
    chat = Chat()
    chat.rows = [row("初始")]
    with Device(tmp_path, None, ROOM, "desk") as dev:
        receive = Inbox(dev, chat, page=2, ceiling=4)
        receive.scan()
        for i in range(5):
            chat.rows.append(row("连续发言", local_id=200+i, server_id=900+i, sort_seq=2000+i))
        with pytest.raises(Rejected, match="history_gap"):
            receive.scan()
        assert not pending(dev)
        assert Inbox(dev, chat, page=2, ceiling=16).scan() == 5


def test_account_switch_before_or_during_fetch_cannot_stage(tmp_path):
    chat = Chat()
    with Device(tmp_path, None, ROOM, "desk") as dev:
        receive = Inbox(dev, chat)
        receive.scan()
        chat.rows.append(row("wrong account"))
        old = chat.get_messages

        def switched(peer, limit):
            chat.account = "other"
            return old(peer, limit)
        chat.get_messages = switched
        for _ in range(2):
            with pytest.raises(Rejected, match="wrong_account"):
                receive.scan()
            assert not pending(dev)


def test_bad_row_cannot_suppress_following_messages_or_create_actions(tmp_path):
    chat = Chat()
    with Device(tmp_path, None, ROOM, "desk") as dev:
        receive = Inbox(dev, chat)
        receive.scan()
        chat.rows = [row("@助手 错误", create_time="bad"),
                     row("@助手 你好", sort_seq=1240, server_id=1000, local_id=120)]
        assert receive.scan() == 1
        assert pending(dev)[0]["text"] == "你好"
        assert receive.rejected == 1
        assert receive.scan() == 0 and receive.rejected == 1


def test_regressed_tail_never_rewinds_or_skips_unseen_rows(tmp_path):
    chat = Chat()
    chat.rows = [row("开机")]
    with Device(tmp_path, None, ROOM, "desk") as dev:
        receive = Inbox(dev, chat)
        receive.scan()
        for rows in ([], [row("旧的", sort_seq=1)]):
            chat.rows = rows
            with pytest.raises(Rejected, match="history_regressed"):
                receive.scan()
        chat.rows = [row("新的", local_id=200, server_id=900, sort_seq=1250)]
        assert receive.scan() == 1 and pending(dev)[0]["text"] == "新的"


def test_initial_mark_includes_all_tied_rows_before_listening(tmp_path):
    chat = Chat()
    chat.rows = [row("@助手 旧任务", local_id=i, server_id=i) for i in range(1, 6)]
    with Device(tmp_path, None, ROOM, "desk") as dev:
        receive = Inbox(dev, chat, page=2, ceiling=16)
        assert receive.scan() == receive.scan() == 0 and not pending(dev)
        chat.rows.append(row("新的"))
        assert receive.scan() == 1 and pending(dev)[0]["text"] == "新的"


def test_invalid_order_and_unknown_type_do_not_poison_intake(tmp_path):
    chat = Chat()
    with Device(tmp_path, None, ROOM, "desk") as dev:
        receive = Inbox(dev, chat)
        receive.scan()
        chat.rows = [row("@助手 无序", sort_seq=0),
                     row("意外格式", type=[], local_id=101, server_id=891),
                     row("有效", local_id=102, server_id=892, sort_seq=1235)]
        assert receive.scan() == 1 and pending(dev)[0]["text"] == "有效"
        assert receive.rejected >= 1


@pytest.mark.parametrize("server", [890, 0])
def test_quote_of_a_bootstrap_row_keeps_the_native_key_for_preloaded_history(tmp_path, server):
    from adapters.windows_wechat.v3.messages import source_key

    chat = Chat()
    chat.rows.append(row("切换前的消息", server_id=server))
    with Device(tmp_path, None, ROOM, "desk") as dev:
        inbox = Inbox(dev, chat)
        assert inbox.scan() == 0
        chat.rows[0]["server_id"] = 890
        assert inbox.scan() == 0
        xml = "<appmsg><type>57</type><title>刚才那条呢</title><refermsg><svrid>890</svrid></refermsg></appmsg>"
        chat.rows.append(row(xml, type="引用", local_id=101, server_id=891, sort_seq=1235))
        assert inbox.scan() == 1
        assert pending(dev)[0]["reply_to"] == source_key("890")


def test_remarked_mention_metadata_travels_through_inbox_without_forwarding_raw_xml(tmp_path):
    chat = Chat()
    xml = f"<msgsource><atuserlist>{ROOM.account}</atuserlist></msgsource>"
    actual = row("@改过的备注\u2005在吗")
    chat.get_message_row = lambda peer, local_id, shard: dict(actual, msgsource=xml)
    with Device(tmp_path, None, ROOM, "desk") as dev:
        receive = Inbox(dev, chat)
        receive.scan()
        chat.rows += [actual, row(xml, local_id=101, server_id=891, sort_seq=1235)]
        assert receive.scan() == 2
        first, second = pending(dev)
        assert first["addressed"] and first["text"] == "在吗" and "msgsource" not in str(first)
        assert not second["addressed"]
