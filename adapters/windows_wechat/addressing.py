"""Best-effort native WeChat 4.x quote-reply and @mention UIA helper for V2 Windows adapter.

Only invoked when an outbound text command explicitly carries `addressing` metadata.
Every UIA miss (offscreen bubble, missing popover, ambiguous menu) cleans up with Escape
and gracefully falls back to normal direct text delivery — never blocking or failing chat.
"""

from __future__ import annotations

import re
import time
from collections import deque
from typing import Any
from xml.etree import ElementTree

from delivery import submit_group_text

_TEXT_CLASSES = ("mmui::ChatTextItemView", "mmui::ChatBubbleItemView")
_QUOTE_LABELS = frozenset({"引用", "Quote", "Reply"})


def _walk(root: Any, depth: int, limit: int = 256):
    queue = deque([(root, 0)])
    while queue and limit > 0:
        node, level = queue.popleft()
        limit -= 1
        yield node
        if level < depth and (
            node is root
            or not (getattr(node, "ClassName", "") or "").startswith(
                ("mmui::ChatItem", "mmui::ChatText", "mmui::ChatBubble", "mmui::ChatListItem")
            )
        ):
            try:
                children = node.GetChildren()
            except Exception:
                children = ()
            queue.extend((child, level + 1) for child in children)


def _live(node: Any, pid: int) -> bool:
    try:
        return node.ProcessId == pid and bool(node.IsEnabled) and not bool(node.IsOffscreen)
    except Exception:
        return False


def _find_panels(gui: Any, *, mention: bool, closing: bool = False) -> list[tuple[int, Any]]:
    import uiautomation as auto
    import win32gui

    owner = gui.main_hwnd
    pid = gui.pid
    panels: list[tuple[int, Any]] = []
    try:
        roots = auto.GetRootControl().GetChildren()
    except Exception:
        return []
    for root in roots:
        if getattr(root, "ProcessId", None) != pid:
            continue
        parent = getattr(root, "NativeWindowHandle", 0) or 0
        nodes = root.GetChildren() if parent == owner else (root,)
        for node in nodes:
            cls = getattr(node, "ClassName", "") or ""
            ctype = getattr(node, "ControlTypeName", "") or ""
            role = f"{cls} {ctype}".casefold()
            is_popover = cls in ("mmui::XPopover", "mmui::XMenu") or ctype == "WindowControl"
            is_picker = (
                any(w in role for w in ("atmember", "atcontact", "atlist", "atpopup", "mention"))
                if mention
                else ("menu" in role and not any(k in role for k in ("item", "bar", "button")))
            )
            if not (is_popover or is_picker):
                continue
            hwnd = getattr(node, "NativeWindowHandle", 0) or parent
            if not hwnd or (hwnd != owner and win32gui.GetWindow(hwnd, 4) != owner) or not _live(node, pid):
                continue
            if cls == "mmui::XPopover":
                if mention and (getattr(node, "AutomationId", "") or "").startswith("MentionPopov"):
                    if closing:
                        panels.append((hwnd, node))
                        continue
                    for group in node.GetChildren():
                        if getattr(group, "ClassName", "") != "mmui::ChatMentionList" or not _live(group, pid):
                            continue
                        for table in group.GetChildren():
                            if (
                                _live(table, pid)
                                and getattr(table, "ClassName", "") == "mmui::XTableView"
                                and (getattr(table, "AutomationId", "") or "").startswith("chat_mention")
                            ):
                                panels.append((hwnd, table))
            elif (mention and is_picker) or (not mention and (cls == "mmui::XMenu" or is_picker)):
                panels.append((hwnd, node))
    return panels


def _dismiss_panels(gui: Any, *, mention: bool) -> None:
    try:
        import win32con
        import win32gui

        for hwnd in dict.fromkeys(h for h, _ in _find_panels(gui, mention=mention, closing=True)):
            if win32gui.GetForegroundWindow() in (hwnd, gui.main_hwnd):
                win32gui.PostMessage(hwnd, win32con.WM_KEYDOWN, win32con.VK_ESCAPE, 0)
                win32gui.PostMessage(hwnd, win32con.WM_KEYUP, win32con.VK_ESCAPE, 0)
                time.sleep(0.05)
    except Exception:
        pass


def _find_options(panel: Any, pid: int, labels: set[str], *, mention: bool) -> list[Any]:
    matches: list[Any] = []
    panel_cls = getattr(panel, "ClassName", "") or ""
    for node in _walk(panel, 5, 400):
        if node is panel or not _live(node, pid):
            continue
        cls = getattr(node, "ClassName", "") or ""
        ctype = getattr(node, "ControlTypeName", "") or ""
        if panel_cls == "mmui::XTableView":
            if cls != "mmui::XTableCell" or ctype != "ListItemControl":
                continue
        elif panel_cls == "mmui::XMenu":
            if (
                cls != "mmui::XMenuView"
                or ctype != "MenuItemControl"
                or not (getattr(node, "AutomationId", "") or "").startswith("XMenuItem")
            ):
                continue
        else:
            role = f"{cls} {ctype}".casefold()
            wanted = ("item", "contactcell", "membercell") if mention else ("menuitem", "button", "menuaction")
            if not any(k in role for k in wanted):
                continue
        name = (getattr(node, "Name", "") or "").strip()
        if name in labels:
            matches.append(node)
    return matches


def _norm(text: str) -> str:
    return " ".join(str(text or "").replace("\r\n", "\n").split())


def apply_quote(uia: Any, gui: Any, quote_info: dict[str, Any], active: Any, allowed: Any) -> bool:
    """Right-click a visible matching bubble and click WeChat's native Quote menu item."""
    target_text = _norm(quote_info.get("text") or "")
    if not target_text or not active() or not allowed():
        return False
    try:
        import uiautomation as auto
        import win32gui

        panel = uia._message_list()
        if panel is None:
            return False
        pbox = panel.BoundingRectangle
        target_node = None
        for child in reversed(panel.GetChildren()):
            if not _live(child, gui.pid):
                continue
            cls = getattr(child, "ClassName", "") or ""
            if cls not in _TEXT_CLASSES:
                continue
            name = _norm(getattr(child, "Name", "") or "")
            if not name:
                continue
            if name == target_text or (len(target_text) >= 6 and target_text in name):
                box = child.BoundingRectangle
                if pbox.left <= box.left < box.right <= pbox.right and pbox.top <= box.top < box.bottom <= pbox.bottom:
                    target_node = child
                    break
        if target_node is None:
            return False
        point = uia._row_content_point(target_node.BoundingRectangle)
        if not point:
            return False
        if (
            not active()
            or not allowed()
            or win32gui.GetAncestor(win32gui.WindowFromPoint(point), 2) != gui.main_hwnd
        ):
            return False

        auto.RightClick(*point, waitTime=0.06)
        until = time.monotonic() + 0.7
        while time.monotonic() < until:
            if not allowed():
                break
            panels = _find_panels(gui, mention=False)
            if len(panels) == 1:
                _, menu = panels[0]
                items = _find_options(menu, gui.pid, set(_QUOTE_LABELS), mention=False)
                if len(items) == 1:
                    items[0].Click(waitTime=0.08)
                    return True
            time.sleep(0.05)
        _dismiss_panels(gui, mention=False)
        return False
    except Exception:
        _dismiss_panels(gui, mention=False)
        return False


def apply_mentions(
    uia: Any,
    gui: Any,
    field: Any,
    mentions: list[dict[str, Any]],
    active: Any,
    allowed: Any,
) -> tuple[list[str], list[str]]:
    """Trigger WeChat 4.x native @mention popover for each member, falling back cleanly."""
    native_done: list[str] = []
    fallback_names: list[str] = []
    for target in mentions[:3]:
        name = str((target or {}).get("name") or "").strip()
        if not name:
            continue
        selected = False
        before = uia._read_edit_value(field)
        try:
            if not active() or not allowed() or not field.HasKeyboardFocus:
                fallback_names.append(name)
                continue
            field.SendKeys("{Shift}(2)", waitTime=0.06)
            narrowed = False
            until = time.monotonic() + 0.7
            while time.monotonic() < until:
                if not active() or not allowed():
                    break
                panels = _find_panels(gui, mention=True)
                if len(panels) == 1:
                    _, table = panels[0]
                    items = _find_options(table, gui.pid, {name}, mention=True)
                    if len(items) == 1:
                        items[0].Click(waitTime=0.08)
                        selected = True
                        break
                    if not items and not narrowed:
                        narrowed = True
                        cur = uia._read_edit_value(field)
                        if isinstance(before, str) and cur == before + "@":
                            uia._paste_into(field, name, clear=False)
                            time.sleep(0.08)
                            continue
                time.sleep(0.05)
        except Exception:
            selected = False

        if selected:
            native_done.append(name)
        else:
            _dismiss_panels(gui, mention=True)
            # Clear stray "@name" or "@" we just typed if selection failed.
            try:
                cur = uia._read_edit_value(field)
                if isinstance(before, str) and isinstance(cur, str) and cur.startswith(before) and len(cur) > len(before):
                    field.SendKeys("{Back}" * (len(cur) - len(before)), waitTime=0.03)
            except Exception:
                pass
            fallback_names.append(name)
    return native_done, fallback_names


def strip_redundant_mentions(text: str, native_names: list[str]) -> str:
    """Remove leading plain-text @name prefixes already inserted via native WeChat @ picker."""
    body = text.lstrip()
    for name in native_names:
        if not name:
            continue
        pattern = re.compile(r"^[@＠]" + re.escape(name) + r"(?:[\s\u2005]+|$)")
        body = pattern.sub("", body, count=1).lstrip()
    return body or text


def verify_addressed_content(raw_content: str, expected_body: str) -> bool:
    """Match sent WeChat DB row against expected text for native quote (type 57 XML) or @mention."""
    expected_norm = _norm(expected_body)
    if not expected_norm:
        return False
    text = str(raw_content or "").strip()
    if "<appmsg" in text:
        try:
            root = ElementTree.fromstring(text[text.index("<"):])
            app = root if root.tag == "appmsg" else root.find("appmsg")
            if app is not None and (app.findtext("title") or "").strip():
                text = (app.findtext("title") or "").strip()
        except Exception:
            pass
    actual_norm = _norm(text)
    if actual_norm == expected_norm or actual_norm.endswith(expected_norm):
        return True
    stripped = re.sub(r"^(?:[@＠]\S+[\s\u2005]+)+", "", actual_norm).strip()
    return stripped == expected_norm


def submit_addressed_group_text(
    uia: Any,
    gui: Any,
    text: str,
    addressing: dict[str, Any],
    title_matches: Any,
    active: Any,
    allowed: Any,
    *,
    gate: Any = lambda: None,
) -> tuple[str, str]:
    """Send group text with best-effort native quote and @mention. Returns (stage, body_for_verify)."""
    quote_info = addressing.get("quote") if isinstance(addressing.get("quote"), dict) else None
    mentions = addressing.get("mentions") if isinstance(addressing.get("mentions"), list) else []

    if quote_info:
        apply_quote(uia, gui, quote_info, active, allowed)

    if not mentions:
        stage = submit_group_text(uia, text, title_matches, active, allowed, gate=gate)
        return stage, text

    try:
        if not uia or not allowed() or not uia.ensure_window(wake=False):
            return "text_input_missing", text
        if not title_matches(uia.current_chat() or ""):
            return "text_input_changed", text
        field = uia._chat_input()
        if field is None or not field.IsEnabled or field.IsOffscreen:
            return "text_input_missing", text
        if not field.HasKeyboardFocus:
            field.SetFocus()
            time.sleep(0.05)
        if not active() or not field.HasKeyboardFocus:
            return "text_input_focus", text
        prior = (uia._read_edit_value(field) or "").strip()
        if prior:
            return "text_input_draft", text

        native_done, fallback_names = apply_mentions(uia, gui, field, mentions, active, allowed)
        body = strip_redundant_mentions(text, native_done)
        if fallback_names:
            prefix = " ".join(f"@{n}" for n in fallback_names if f"@{n}" not in body and f"＠{n}" not in body)
            if prefix:
                body = f"{prefix} {body}".strip()

        if not native_done:
            stage = submit_group_text(uia, body, title_matches, active, allowed, gate=gate)
            return stage, body

        if not active() or not allowed() or not title_matches(uia.current_chat() or ""):
            return "text_input_changed", body
        uia._paste_into(field, body, clear=False)
        time.sleep(0.05)
        gate()
        if not active() or not allowed() or not title_matches(uia.current_chat() or ""):
            return "text_input_changed", body
        field.SendKeys("{Enter}", waitTime=0.05)
        return "submitted", body
    except Exception:
        return "group_msg_unverified", text
