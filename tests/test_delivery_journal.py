import json
from unittest.mock import Mock

import pytest


def test_unconfirmed_receipts_outlive_history_eviction_and_restart(tmp_path):
    from adapters.windows_wechat.delivery import DeliveryJournal
    path = tmp_path / "journal.json"
    path.write_text(json.dumps(["old"]), "utf8")
    journal = DeliveryJournal(path, limit=2)
    assert journal.contains("old") and not journal.pending_receipts()
    journal.remember("a", {"attemptId": "attempt", "instanceId": "sender"})
    for cid in ("b", "c", "d"):
        journal.remember(cid)
        journal.mark_acknowledged(cid)
    journal = DeliveryJournal(path, limit=2)
    assert journal.pending_receipts() == ["a"]
    assert journal.contains("a") and not journal.contains("b")
    assert journal.receipt("a") == {"commandId": "a", "ok": True, "attemptId": "attempt", "instanceId": "sender"}
    journal.mark_acknowledged("a")
    assert not DeliveryJournal(path, limit=2).pending_receipts()


def test_load_v2_keeps_pending_not_in_history(tmp_path):
    from adapters.windows_wechat.delivery import DeliveryJournal
    path = tmp_path / "journal.json"
    path.write_text(json.dumps({"delivered": ["b", "c"], "pendingReceipts": ["a"]}), "utf8")
    journal = DeliveryJournal(path, limit=1)
    assert journal.contains("a") and journal.receipt("a") == {"commandId": "a", "ok": True}


def test_dedupe_precedes_begin_and_permission_is_required(tmp_path):
    from adapters.windows_wechat.delivery import DeliveryJournal, begin_delivery
    journal = DeliveryJournal(tmp_path / "journal.json")
    request = Mock(return_value={"ok": False})
    cmd = {"id": "a", "attemptId": "attempt", "requiresBegin": True}
    assert not begin_delivery(cmd, journal, "sender", request)
    request.assert_called_once_with("POST", "/wechat/agent/begin",
                                    {"commandId": "a", "attemptId": "attempt", "instanceId": "sender"}, timeout=10)
    request.return_value = {"ok": True}
    assert begin_delivery(cmd, journal, "sender", request)
    journal.remember("a")
    journal.mark_acknowledged("a")
    request.reset_mock()
    assert not begin_delivery(cmd, journal, "sender", request)
    assert journal.pending_receipts() == ["a"]
    assert begin_delivery({"id": "legacy"}, journal, "sender", request)
    request.assert_not_called()


@pytest.mark.parametrize("status,error,fallback", [
    ("success", "merged", False), ("error", "forward_send_failed:timeout", False),
    ("error", "merge_forward_exc:unknown", False), ("error", "staging_open_failed:staging", True),
    ("error", "forward_target_not_found:target", True), ("error", "unknown", False),
])
def test_only_proven_pre_submit_failure_allows_forward_fallback(status, error, fallback):
    from adapters.windows_wechat.delivery import allow_direct_fallback
    assert allow_direct_fallback({"status": status, "message": error}) is fallback


def test_account_state_and_legacy_rollback_reconcile_only_delivered_ids(tmp_path):
    from adapters.windows_wechat.delivery import DeliveryJournal
    legacy = tmp_path / "old" / "delivered_commands.json"
    base = tmp_path / "stable"
    DeliveryJournal(legacy).remember("a")
    current = DeliveryJournal.for_account(base, "alice", legacy)
    assert current.path.parent.parent == base and "alice" not in str(current.path.relative_to(base))
    assert current.pending_receipts() == ["a"]
    current.mark_acknowledged("a")
    current.remember("b")
    rollback = DeliveryJournal(legacy)
    assert rollback.contains("a") and rollback.pending_receipts() == ["b"]
    rollback.remember("c")
    upgraded = DeliveryJournal.for_account(base, "alice", legacy)
    assert set(upgraded.pending_receipts()) == {"b", "c"}
    with pytest.raises(ValueError):
        DeliveryJournal.for_account(base, "bob", legacy)
    assert DeliveryJournal(legacy).contains("b")


def test_corrupted_journal_cannot_be_overwritten(tmp_path):
    from adapters.windows_wechat.delivery import DeliveryJournal
    original = tmp_path / "old.json"
    original.write_text("{", "utf8")
    with pytest.raises(ValueError):
        DeliveryJournal.for_account(tmp_path / "stable", "alice", original)
    assert original.read_text("utf8") == "{"


def test_ambiguous_login_does_not_claim_logout():
    from adapters.windows_wechat.delivery import login_state
    assert login_state({"mmui::MainWindow"}) == "online"
    assert login_state({"mmui::LoginWindow"}) == "offline"
    assert login_state({"mmui::MainWindow", "mmui::LoginWindow"}) == "unknown"
    assert login_state({"Qt51514QWindowIcon"}) == "unknown"


@pytest.mark.parametrize("handles,enabled,expected", [
    ([11], False, "blocked"), ([11], True, "enabled"),
    ([], True, "unknown"), ([11,12], False, "unknown"), ([0], False, "unknown"),
])
def test_main_window_readiness_never_inspects_messages(handles, enabled, expected):
    from types import SimpleNamespace
    from adapters.windows_wechat.delivery import window_facts
    windows = [SimpleNamespace(ClassName="mmui::MainWindow", NativeWindowHandle=h) for h in handles]
    windows.append(SimpleNamespace(ClassName="mmui::XDialog"))
    login, window = window_facts(windows, lambda handle:enabled)
    assert login == ("online" if handles else "unknown")
    assert window == expected


def test_disappearing_window_and_missing_drive_do_not_imply_logout_or_full_disk(monkeypatch):
    from types import SimpleNamespace
    from adapters.windows_wechat import delivery
    def gone(*args):
        raise OSError("private driver detail")
    main = SimpleNamespace(ClassName="mmui::MainWindow", NativeWindowHandle=11)
    assert delivery.window_facts([main], gone) == ("online", "unknown")
    monkeypatch.setenv("SystemRoot", "example")
    assert delivery.system_free_mib(gone) is None
    assert delivery.system_free_mib(lambda p: SimpleNamespace(free=2045 * 1024**2 + 7)) == 2045
    assert delivery.system_free_mib(lambda p: SimpleNamespace(free=0)) == 0
    monkeypatch.delenv("SystemRoot")
    assert delivery.system_free_mib(lambda p: SimpleNamespace(free=1024**2)) is None


def test_modal_that_opens_after_the_poll_stops_direct_text_before_driver_retry():
    from unittest.mock import Mock
    from adapters.windows_wechat.delivery import submit_direct_text
    gui = Mock(main_hwnd=22)
    check = Mock(return_value=False)
    response = submit_direct_text(gui, "hello", "chat", check)
    assert response == {"status":"error", "message":"text_window_blocked"}
    check.assert_called_once_with(22)
    gui.send_msg.assert_not_called()
    assert submit_direct_text(gui, "hello", "chat", lambda hwnd:True) == gui.send_msg.return_value
    gui.send_msg.assert_called_once_with("hello", "chat", verify=True)
