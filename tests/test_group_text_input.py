"""The real driver can find a group but repeatedly read an empty editor."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from adapters.windows_wechat.delivery import submit_group_text

TEXT = "一条消息\n第二行"


def controls():
    editor = Mock()
    editor.IsEnabled, editor.IsOffscreen = True, False
    editor.HasKeyboardFocus = True
    value = SimpleNamespace(text="")
    ui = Mock()
    ui._chat_input.return_value = editor
    ui.current_chat.return_value = "test group"
    ui._read_edit_value.side_effect = lambda field:value.text
    editor.GetValuePattern.return_value.SetValue.side_effect = lambda text:setattr(value,"text",text)
    return ui, editor, value


def submit(ui, *, active=lambda:True, allowed=lambda:True):
    return submit_group_text(ui, TEXT, lambda title:title=="test group", active, allowed, settle=lambda:None)


def test_empty_clipboard_readback_uses_verified_value_once():
    ui, editor, value = controls()
    assert submit(ui) == "submitted"
    ui._paste_into.assert_called_once_with(editor,TEXT,clear=False)
    editor.GetValuePattern.return_value.SetValue.assert_called_once_with(TEXT)
    editor.SendKeys.assert_called_once_with("{Enter}",waitTime=0.05)
    assert value.text == TEXT
    ui.send_text.assert_not_called()


def test_normal_input_needs_no_value_write():
    ui, editor, value = controls()
    ui._paste_into.side_effect = lambda *a,**kw:setattr(value,"text",TEXT.replace("\n","\r\n"))
    assert submit(ui) == "submitted"
    editor.GetValuePattern.assert_not_called()
    editor.SendKeys.assert_called_once()


@pytest.mark.parametrize("case",["empty","wrong","lost","draft","moved","stopped","disabled","focus","hidden","unknown"])
def test_no_enter_on_bad_input_or_lost_confirmation(case):
    ui, editor, value = controls()
    if case=="empty":
        editor.GetValuePattern.return_value.SetValue.side_effect = None
    if case=="wrong":
        ui._paste_into.side_effect = lambda *a,**kw:setattr(value,"text","other")
    if case=="lost":
        ui._paste_into.side_effect = lambda *a,**kw:setattr(ui.current_chat,"return_value","not the group")
    if case=="draft":
        value.text = "owner draft"
    if case=="disabled":
        editor.IsEnabled=False
    if case=="hidden":
        editor.IsOffscreen=True
    if case=="focus":
        editor.HasKeyboardFocus=False
    if case=="unknown":
        value.text=None
    code=submit(ui,active=lambda:case!="moved",allowed=lambda:case!="stopped")
    assert code in {"text_input_missing","text_input_focus","text_input_draft","text_input_changed","text_input_empty"}
    if case in ("wrong","lost","draft","moved","stopped","disabled","focus","hidden","unknown"):
        editor.GetValuePattern.assert_not_called()
    if case=="draft":
        ui._paste_into.assert_not_called()
        assert value.text=="owner draft"
    editor.SendKeys.assert_not_called()


def test_possible_submit_never_reenters_the_driver():
    ui,editor,value=controls()
    editor.SendKeys.side_effect=OSError("window closed")
    assert submit(ui)=="group_msg_unverified"
    editor.SendKeys.assert_called_once()
    ui._paste_into.assert_called_once()


def test_bot_own_aborted_draft_does_not_self_lock_next_send():
    import adapters.windows_wechat.delivery as drv

    drv._OWN_UNSENT_DRAFTS.clear()
    ui, editor, value = controls()
    first = "第一条没按回车就失焦的消息"
    second = "下一条正常回复"

    def paste_and_lose_focus(field, txt, clear=False):
        value.text = txt
        ui.current_chat.return_value = "other window"

    ui._paste_into.side_effect = paste_and_lose_focus
    code1 = submit_group_text(ui, first, lambda t: t == "test group", lambda: True, lambda: True, settle=lambda: None)
    assert code1 == "text_input_changed"
    assert first in drv._OWN_UNSENT_DRAFTS
    editor.SendKeys.assert_not_called()

    # Window comes back to test group, still holding the bot's own leftover draft `first`.
    ui.current_chat.return_value = "test group"
    ui._paste_into.side_effect = lambda field, txt, clear=False: setattr(value, "text", txt if clear else value.text + txt)
    code2 = submit_group_text(ui, second, lambda t: t == "test group", lambda: True, lambda: True, settle=lambda: None)
    assert code2 == "submitted"
    assert value.text == second
    assert first not in drv._OWN_UNSENT_DRAFTS
    editor.SendKeys.assert_called_once_with("{Enter}", waitTime=0.05)
