"""No real clipboard, user account or desktop interaction."""
import pytest

from adapters.windows_wechat.v3.desktop import Desktop
from adapters.windows_wechat.v3.messages import source_key
from evals.v3.desktop_fixture import DM, ROOM, Chat, Window, row
from wechat_agent.v3.contracts import Rejected
from wechat_agent.v3.delivery.device import Confirmation, Payload

TEXT = Payload(ROOM, "item", "小组小结\n一处改动", b"")
IMAGE = Payload(ROOM, "item", "", b"\x89PNG\r\n\x1a\nfixture")


@pytest.fixture
def desk():
    chat = Chat()
    window = Window(chat)
    desktop = Desktop(chat, window, ROOM, chat.name, active=lambda hwnd: hwnd == 17 and window.active,
                      gate=lambda: None, settle=lambda: None, timeout=0)
    return desktop, window, chat


@pytest.mark.parametrize("field, value, reason", [
    ("active", False, "unfocused"), ("edit", " ", "draft"), ("edit", None, "input_unavailable"),
    ("IsOffscreen", True, "input_unavailable"), ("IsEnabled", False, "input_unavailable"),
    ("name", "测试小组2", "wrong_window"), ("name", "测试小组(2)助手", "wrong_window"),
])
def test_unavailable_does_not_touch_drafts_or_send(desk, field, value, reason):
    desktop, window, _ = desk
    setattr(window, field, value)
    before = window.edit
    assert desktop.state() == reason and not desktop.ready()
    assert desktop.submit(TEXT) is None and desktop.submit(IMAGE) is None
    assert window.count == 0 and window.edit == before


def test_only_named_unique_group_bound_to_this_account(desk):
    desktop, window, chat = desk
    assert desktop.ready()
    window.name = chat.name + " (12)"
    assert desktop.ready()
    chat.additional = [{"username": "other", "name": chat.name}]
    assert desktop.state() == "ambiguous_title"
    chat.additional[0]["name"] = window.name
    assert not desktop.ready()
    chat.additional.clear()
    chat.name += "更名"
    assert desktop.state() == "wrong_target"
    chat.account = "logged-in-elsewhere"
    assert desktop.state() == "wrong_account"
    assert window.count == 0
    with pytest.raises(Rejected):
        Desktop(chat, window, DM, "name", active=lambda _: True, gate=lambda: None)


def test_only_confirm_with_new_own_matching_message_and_server_id(desk):
    desktop, window, chat = desk
    chat.rows = [row(TEXT.text, sort_seq=1, sender_username=ROOM.account, server_id=80)]
    assert desktop.submit(TEXT) == Confirmation(source_key("890"))
    assert window.count == 1


@pytest.mark.parametrize("change", [
    {"sender_username": "alice", "sender_id": 2}, {"type": "图片"}, {"content": "别的消息"},
    {"server_id": 0}, {"sort_seq": 1}, {"server_id": 80},
])
def test_rejects_ambiguous_missing_stale_or_mismatched_evidence(desk, change):
    desktop, window, chat = desk
    chat.rows = [row(TEXT.text, sort_seq=1, sender_username=ROOM.account, server_id=80)]
    window.on_sent = lambda r: chat.rows.append({**r, **change})
    assert desktop.submit(TEXT) is None and window.count == 1


@pytest.mark.parametrize("payload", [TEXT, IMAGE])
def test_multiple_own_messages_are_not_evidence(desk, payload):
    desktop, window, chat = desk
    window.on_sent = lambda r: chat.rows.extend([r, {**r, "server_id": 898, "sort_seq": 1255}])
    assert desktop.submit(payload) is None and window.count == 1


@pytest.mark.parametrize("payload", [TEXT, IMAGE])
def test_last_gate_rechecks_account_focus_and_target(desk, payload):
    desktop, window, chat = desk
    desktop.gate = lambda: setattr(chat, "account", "other")
    assert desktop.submit(payload) is None and window.count == 0


def test_ignores_unbound_payload_and_failed_read_before_submit(desk):
    desktop, window, chat = desk
    assert desktop.submit(Payload(DM, "i", "other", b"")) is None
    chat.get_messages = lambda *a, **kw: None
    assert desktop.submit(TEXT) is None
    assert window.count == 0


def test_image_temp_copy_removed_and_status_is_not_a_receipt(desk):
    desktop, window, chat = desk
    assert desktop.submit(IMAGE) == Confirmation(source_key("890"))
    assert not window.file.exists() and window.png == IMAGE.png
    chat.rows.clear()
    window.on_sent = lambda r: None
    assert desktop.submit(IMAGE) is None and not window.file.exists()
    window.on_sent = chat.rows.append
    window.image_result = {"status": "error"}
    assert desktop.submit(IMAGE) is None and not window.file.exists()
