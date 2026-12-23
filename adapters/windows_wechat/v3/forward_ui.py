"""Bounded filehelper selection. Neither a click nor the forwarding dialog is a receipt."""
from __future__ import annotations

from contextlib import suppress
import logging
import re

from wechat_agent.v3.contracts import Rejected

from . import composer, locate
from .controls import _live


def _require(value, step=""):
    if not value:
        if step:
            logging.getLogger(__name__).warning("forward_ui_fail %s", step)
        raise Rejected("staging_selection")


def _in_staging(transfer, toolbar=None):
    current = transfer.ui.current_chat()
    if current:
        return transfer._target(current) == "ready"
    return bool(toolbar and _live(toolbar, transfer.gui.pid))


def _hit(transfer, x, y, toolbar=None):
    import win32gui

    _require(transfer.desktop._focused() and _in_staging(transfer, toolbar), "hit_focus")
    hit = win32gui.WindowFromPoint((x, y))
    _require(hit and win32gui.GetAncestor(hit, 2) == transfer.gui.main_hwnd, f"hit_hwnd={hit}")


def _click(transfer, node, point=None, toolbar=None):
    _require(_live(node, transfer.gui.pid), "click_live")
    left, top, right, bottom = locate.bounds(node)
    x, y = point or ((left + right) // 2, (top + bottom) // 2)
    _require(left < x < right and top < y < bottom, f"click_bounds={(left, top, right, bottom)}")
    _hit(transfer, x, y, toolbar=toolbar)
    transfer.ui._click_at(x, y)
    transfer.desktop.settle()


def _visible(transfer):
    ui = transfer.ui
    panel = ui._message_list(ui._win)
    _require(panel and _live(panel, transfer.gui.pid), "visible_panel")
    left, top, right, bottom = locate.bounds(panel)
    rows = []
    for node in panel.GetChildren():
        role = node.ClassName
        if not role.startswith("mmui::Chat") or role in ("mmui::ChatItemView", "mmui::ChatSystemInfoItemView"):
            continue
        _, y, _, end = locate.bounds(node)
        if end <= top or y >= bottom:
            continue
        _require(_live(node, transfer.gui.pid) and end - y >= 32, f"visible_row={role}")
        if y >= top - 5 and y + 32 <= bottom:
            rows.append(node)
    _require(rows, "visible_empty")
    return (left, top, right, bottom), sorted(rows, key=lambda r: locate.bounds(r)[1], reverse=True)


_BUBBLE_ROLES = ("mmui::ChatBubbleItemView", "mmui::ChatBubbleReferItemView")
_MULTI_VIDEO = re.compile(r"(?:^|[\s:：])(?:视频|video|\[(?:视频|video)\])(?:\s*\d{1,3}:[0-5]\d(?::[0-5]\d)?)?$", re.IGNORECASE)
_MULTI_IMAGE = re.compile(r"(?:^|[\s:：])(?:图片|\[图片\])(?:\s.*)?$")


def _matches(node, kind, caption):
    role, label = node.ClassName, (node.Name or "").strip()
    if kind == "text":
        if role not in (locate.TEXT, *_BUBBLE_ROLES):
            return False
        want = composer._normalize(caption.strip())
        norm = composer._normalize(label)
        return bool(want) and (norm == want or want in norm and len(norm) <= len(want) + 48)
    if kind == "image":
        return role == "mmui::ChatImageItemView" or role in _BUBBLE_ROLES and bool(_MULTI_IMAGE.search(label))
    return kind == "video" and (locate.is_video(node) or role in _BUBBLE_ROLES and bool(_MULTI_VIDEO.search(label)))


def _checked(transfer, node, viewport, toolbar=None):
    from PIL import ImageGrab

    left, top, _, end = locate.bounds(node)
    x, y = left + 22, top + 26
    _hit(transfer, x, y, toolbar=toolbar)
    # Only inspect the checkbox strip, never the picture or the avatar.
    box = (left + 4, max(viewport[1], top) + 2, left + 48, min(viewport[3] - 2, end, top + 68))
    with ImageGrab.grab(bbox=box, all_screens=True) as shot:
        pixels = shot.convert("RGB")
        data = pixels.get_flattened_data() if hasattr(pixels, "get_flattened_data") else pixels.getdata()
        return sum(g > 140 and g - r > 35 and g - b > 35 for r, g, b in data) >= 12


def _select(transfer, toolbar=None):
    """Start at the checked latest message. Every scroll must overlap the checked suffix."""
    order, caption = transfer.payload.order[::-1], transfer.payload.text
    count = 1
    ui = transfer.ui
    for _ in range(48):
        _require(transfer.tail(), "select_tail")
        viewport, rows = _visible(transfer)
        flags = [_checked(transfer, node, viewport, toolbar=toolbar) for node in rows]
        overlap = sum(flags)
        _require(0 < overlap <= count and all(flags[:overlap]), f"select_overlap={flags} count={count}")
        start = count - overlap
        for index, row in enumerate(rows):
            position = start + index
            if position >= len(order):
                break
            _require(_matches(row, order[position], caption),
                     f"select_match pos={position} want={order[position]} got={row.ClassName}:{(row.Name or '')[:24]!r}")
            if index < overlap:
                continue
            _require(transfer.tail(), "select_tail_click")
            left, top, _, _ = locate.bounds(row)
            click_y = min(viewport[3] - 12, max(viewport[1] + 12, top + 26))
            _click(transfer, row, (left + 22, click_y), toolbar=toolbar)
            if not _checked(transfer, row, viewport, toolbar=toolbar):
                alt_y = min(viewport[3] - 12, top + 42)
                if abs(alt_y - click_y) >= 8:
                    _click(transfer, row, (left + 22, alt_y), toolbar=toolbar)
            _require(_checked(transfer, row, viewport, toolbar=toolbar), f"select_unchecked pos={position}")
            count += 1
            if count == len(order):
                return
        x, y, right, bottom = viewport
        point = ((x + right) // 2, (y + bottom) // 2)
        _hit(transfer, *point, toolbar=toolbar)
        ui._set_cursor(*point)
        ui._mouse_wheel(120)
        transfer.desktop.settle()
    raise Rejected("staging_scroll")


def _picker(transfer, handle, window):
    import win32gui

    _require(handle and window and _live(window, transfer.gui.pid), "picker_live")
    _require(win32gui.GetForegroundWindow() == handle and window.NativeWindowHandle == handle, "picker_focus")
    current = transfer.ui.current_chat()
    _require(not current or transfer._target(current) == "ready", "picker_staging")


def merge(transfer):
    from wechatauto import uia_driver
    from wechatauto.forward import FWD_TITLE, ForwardOps

    ui, desktop = transfer.ui, transfer.desktop
    ops = ForwardOps(uia=ui, db=transfer.chat)
    _require(transfer.ready() and transfer.tail() and len(transfer.ids) == len(transfer.payload.order), "merge_ready")
    ui.scroll_message_list_to_bottom()
    desktop.settle()
    _, rows = _visible(transfer)
    latest = rows[0]
    _require(_matches(latest, transfer.payload.order[-1], transfer.payload.text),
             f"merge_latest want={transfer.payload.order[-1]} got={latest.ClassName}:{(latest.Name or '')[:24]!r}")
    bubble = locate.Bubble(latest, transfer.ids[-1], locate.bounds(latest), latest.ClassName, latest.Name)
    _require(transfer.tail(), "merge_tail")
    opened = None
    toolbar = None
    try:
        _require(desktop.controls.menu(transfer, bubble, {"多选"}) == "selected", "merge_menu")
        desktop.settle()
        toolbar = uia_driver._find_by(ui._win, lambda n: n.ClassName == "mmui::MultiSelectToolBar", max_depth=22)
        _require(toolbar and _live(toolbar, transfer.gui.pid), "merge_toolbar")
        _select(transfer, toolbar=toolbar)
        button = uia_driver._find_by(toolbar, lambda n: (n.Name or "").strip() == "合并转发", max_depth=8)
        if button is None:
            button = uia_driver._find_by(ui._win, lambda n: (n.Name or "").strip() == "合并转发", max_depth=22)
        _require(button and transfer.tail(), "merge_button")
        _click(transfer, button, toolbar=toolbar)
        hwnd, window = ops._wait_window(FWD_TITLE)
        if hwnd and window:
            opened = hwnd, window
        _picker(transfer, hwnd, window)
        choice = ops.select_one(desktop.title)
        _require(choice.get("ok") and all(choice.get(k) in (None, "", desktop.scope.peer)
                                          for k in ("username", "room_id", "chat_id")), f"picker_choice={choice}")
        from .desktop import _matches as _title_matches

        _require(choice.get("name") in (None, "") or _title_matches(choice.get("name", ""), desktop.title),
                 f"picker_name={choice.get('name')!r}")
        before = transfer.before_forward()
        _picker(transfer, hwnd, window)
        transfer.target_sent = True
        _require(ops.send(expect=1).get("ok"), "picker_send")
        return before
    finally:
        if opened:
            with suppress(Exception):
                ops.close_dialog()
                desktop.settle()
        with suppress(Exception):
            cancel = uia_driver._find_by(
                toolbar or ui._win,
                lambda n: n.ClassName == "mmui::XButton" and n.Name in ("取消多选", "取消", "关闭"),
                max_depth=22,
            )
            if cancel and _live(cancel, transfer.gui.pid):
                _click(transfer, cancel, toolbar=toolbar)
            elif toolbar and _live(toolbar, transfer.gui.pid) and transfer.desktop._focused():
                import uiautomation as auto

                auto.SendKeys("{Esc}")
                desktop.settle()
