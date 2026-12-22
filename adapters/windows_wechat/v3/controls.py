"""Small, bounded UIA actions. Only use live controls owned by the bound WeChat window."""
from __future__ import annotations

import time
from collections import deque

from wechat_agent.v3.contracts import Rejected


def _walk(root, depth, limit=128):
    queue = deque([(root, 0)])
    while queue:
        node, level = queue.popleft()
        if limit <= 0:
            raise Rejected("ambiguous_target")
        limit -= 1
        yield node
        if level < depth and (node is root or not node.ClassName.startswith(
                ("mmui::ChatItem", "mmui::ChatText", "mmui::ChatBubble", "mmui::ChatListItem"))):
            queue.extend((child, level + 1) for child in node.GetChildren())


def _role(control):
    return f"{control.ClassName} {control.ControlTypeName}".casefold()


def _live(node, pid):
    return node.ProcessId == pid and node.IsEnabled and not node.IsOffscreen


def _picker(role, mention):
    if mention:
        return any(word in role for word in ("atmember", "atcontact", "atlist", "atpopup", "atperson",
                                              "atwindow", "atview", "chatat", "mention", "selectmember"))
    return "menu" in role and not any(k in role for k in ("item", "bar", "button"))


def _option(panel, pid, labels, mention):
    matches = []
    roles = ("item", "contactcell", "membercell") if mention else ("menuitem", "button", "menuaction")
    for node in _walk(panel, 5, 512):
        if node is panel or not _live(node, pid):
            continue
        role = _role(node)
        if panel.ClassName == "mmui::XTableView":
            if node.ClassName != "mmui::XTableCell" or node.ControlTypeName != "ListItemControl":
                continue
        elif panel.ClassName == "mmui::XMenu":
            if (node.ClassName != "mmui::XMenuView" or node.ControlTypeName != "MenuItemControl"
                    or not (getattr(node, "AutomationId", "") or "").startswith("XMenuItem")):
                continue
        elif not any(key in role for key in roles):
            continue
        if (node.Name or "").strip() in labels:
            matches.append(node)
    return matches


def _panel(node, pid, mention, closing):
    """The 4.x HWND belongs to the popover, not the inner list or the main UIA root."""
    if node.ClassName == "mmui::XPopover":
        if mention and (getattr(node, "AutomationId", "") or "").startswith("MentionPopov"):
            # An empty or still-loading picker can own the keyboard without exposing any rows.
            if closing:
                yield node
                return
            for group in node.GetChildren():
                if group.ClassName != "mmui::ChatMentionList" or not _live(group, pid):
                    continue
                for table in group.GetChildren():
                    if (_live(table, pid) and table.ClassName == "mmui::XTableView"
                            and (getattr(table, "AutomationId", "") or "").startswith("chat_mention")):
                        yield table
    elif _picker(_role(node), mention):
        yield node


class NativeControls:
    """Never press Enter to select a menu item. Unknown client layouts fall back to text."""

    def _panels(self, desktop, mention, *, closing=False):
        import uiautomation as auto
        import win32gui
        gui = desktop.gui
        owner = gui.main_hwnd
        panels = []
        for root in auto.GetRootControl().GetChildren():
            if root.ProcessId != gui.pid:
                continue
            parent = root.NativeWindowHandle
            # The main tree may contain thousands of messages. Inspect its immediate windows only.
            for node in root.GetChildren() if parent == owner else (root,):
                if not (node.ControlTypeName == "WindowControl" or node.ClassName in
                        ("mmui::XPopover", "mmui::XMenu") or _picker(_role(node), mention)):
                    continue
                hwnd = node.NativeWindowHandle or parent
                if (not hwnd or hwnd != owner and win32gui.GetWindow(hwnd, 4) != owner
                        or not _live(node, gui.pid)):
                    continue
                for panel in _panel(node, gui.pid, mention, closing):
                    panels.append((hwnd, panel))
        return panels

    def _select(self, desktop, *, mention, labels, trigger, guard, narrow=None, actor=None, missing="unavailable"):
        import win32gui
        pid, owner = desktop.gui.pid, desktop.gui.main_hwnd
        if self._panels(desktop, mention, closing=True) or not guard():
            return "unavailable"
        trigger()
        until = time.monotonic() + .7
        while True:
            panels = self._panels(desktop, mention)
            if len(panels) > 1:
                return "ambiguous"
            if panels:
                hwnd, panel = panels[0]
                if win32gui.GetForegroundWindow() not in (hwnd, owner):
                    return "unavailable"
                items = _option(panel, pid, labels, mention)
                if len(items) > 1:
                    return "ambiguous"
                if not items and narrow is not None and guard():
                    narrow()
                    narrow = None
                    time.sleep(.06)
                    continue
                if items:
                    item = items[0]
                    # Some builds expose a native account selector. A conflicting ID vetoes the label.
                    identity = getattr(item, "AutomationId", "") or ""
                    if actor and identity.startswith("wxid_") and identity != actor:
                        return "ambiguous"
                    box = item.BoundingRectangle
                    point = ((box.left + box.right) // 2, (box.top + box.bottom) // 2)
                    hit = win32gui.WindowFromPoint(point)
                    if (box.left >= box.right or box.top >= box.bottom
                            or not hit or win32gui.GetAncestor(hit, 2) != hwnd or not guard()
                            or not _live(item, pid) or (item.Name or "").strip() not in labels
                            or win32gui.GetForegroundWindow() not in (owner, hwnd)):
                        return "unavailable"
                    item.Click(waitTime=.08)
                    return "selected"
            if time.monotonic() >= until:
                return missing
            time.sleep(.05)

    def dismiss(self, desktop, *, mention):
        import win32con
        import win32gui
        for hwnd in dict.fromkeys(handle for handle, _ in self._panels(desktop, mention, closing=True)):
            if win32gui.GetForegroundWindow() in (hwnd, desktop.gui.main_hwnd):
                win32gui.PostMessage(hwnd, win32con.WM_KEYDOWN, win32con.VK_ESCAPE, 0)
                win32gui.PostMessage(hwnd, win32con.WM_KEYUP, win32con.VK_ESCAPE, 0)
                time.sleep(.06)
        if self._panels(desktop, mention, closing=True):
            raise Rejected("input_unavailable")

    def menu(self, desktop, bubble, labels, *, video_guard=None):
        import uiautomation as auto
        import win32gui
        ui = desktop.gui._get_uia()
        title = ui.current_chat()
        point = ui._row_content_point(bubble.node.BoundingRectangle)
        left, top, right, bottom = bubble.bounds
        if (not point or not _live(bubble.node, desktop.gui.pid)
                or not (left < point[0] < right and top < point[1] < bottom)):
            return "unavailable"

        def guard():
            return (bubble.current() and _live(bubble.node, desktop.gui.pid)
                    and ui.current_chat() == title and desktop._target(title) == "ready"
                    and (video_guard is None or video_guard()))

        def click(action):
            if (not desktop.ready() or not guard()
                    or win32gui.GetForegroundWindow() != desktop.gui.main_hwnd
                    or win32gui.GetAncestor(win32gui.WindowFromPoint(point), 2) != desktop.gui.main_hwnd):
                raise Rejected("target_changed")
            action(*point, waitTime=.06)

        opened = False

        def trigger():
            nonlocal opened
            click(auto.RightClick)
            opened = True

        result = None
        try:
            result = self._select(desktop, mention=False, labels=labels, trigger=trigger, guard=guard,
                                  missing="missing" if video_guard else "unavailable")
        finally:
            if opened and result != "selected":
                self.dismiss(desktop, mention=False)
        if result == "missing":
            # No download item. After Escape, recheck the exact bubble and hit window.
            click(auto.Click)
            return "opened"
        return result

    def mention(self, desktop, field, name, valid, actor):
        def trigger():
            if not desktop._focused() or not field.HasKeyboardFocus or not valid():
                raise Rejected("target_changed")
            field.SendKeys("{Shift}(2)", waitTime=.06)

        ui = desktop.gui._get_uia()
        before = ui._read_edit_value(field)

        def narrow():
            # Large lists virtualize entries. Never feed display names to the key interpreter.
            if (desktop._focused() and field.HasKeyboardFocus and isinstance(before, str)
                    and ui._read_edit_value(field) == before + "@"):
                ui._paste_into(field, name, clear=False)

        result = self._select(desktop, mention=True, labels={name}, trigger=trigger, guard=valid,
                              narrow=narrow, actor=actor)
        if result != "selected":
            self.dismiss(desktop, mention=True)
        return result

    def download(self, desktop, bubble):
        import win32gui
        labels = {"下载", "接收", "Download", "Receive"}
        choices = [n for n in _walk(bubble.node, 3) if n is not bubble.node and _live(n, desktop.gui.pid)
                   and "button" in _role(n) and n.Name in labels]
        if not choices:
            return self.menu(desktop, bubble, labels) == "selected"
        if len(choices) != 1 or not desktop.ready() or not bubble.current():
            return False
        button = choices[0]
        rect = button.BoundingRectangle
        x, y = (rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2
        left, top, right, bottom = bubble.bounds
        if (not (left < x < right and top < y < bottom) or button.Name not in labels
                or win32gui.GetAncestor(win32gui.WindowFromPoint((x, y)), 2) != desktop.gui.main_hwnd):
            return False
        button.Click(waitTime=.08)
        return True
