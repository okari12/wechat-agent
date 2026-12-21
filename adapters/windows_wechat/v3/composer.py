"""One checked editor, one Enter. Only native history can confirm a quote or mention."""
from __future__ import annotations

from dataclasses import dataclass

from wechat_agent.v3 import addressing
from wechat_agent.v3.contracts import Rejected

from . import locate, records
from .inbound import check_account, directory
from .messages import _card, at_ids


def _normalize(text):
    return text.replace("\r\n", "\n").replace("\r", "\n").rstrip("\n").replace("\u2005", " ")


@dataclass
class Expected:
    text: str
    source: str
    members: dict
    proof: dict

    def verify(self, row, account):
        body = records.content(row.get("content")).removeprefix(account + ":\n")
        if self.source:
            if row.get("type") not in ("引用", "文件/链接/卡片", "卡片"):
                return None
            _, body, source, *_ = _card(body)
            if source != self.source:
                return None
        elif row.get("type") != "文本":
            return None
        if _normalize(body) != _normalize(self.text):
            return None
        ids = at_ids(row, include_all=True)
        if self.members and ids is None:
            return None
        notified = set(ids or ())
        if not notified.issubset(self.members.values()):
            return None
        # The client can flatten an apparent entity into text. Never press Enter again.
        states = dict(self.proof["members"])
        for key, actor in self.members.items():
            if actor not in notified:
                states[key] = "plain_unverified"
        return {"quote": self.proof["quote"], "members": states}


def _person(desktop, target):
    scope = desktop.scope
    names = directory(desktop.chat, scope, check_account(desktop.chat, scope), picker=True)
    for actor, aliases in names.public_names.items():
        if actor in (scope.peer, scope.account, "notify@all"):
            continue
        if addressing.member_id(scope.key, actor) != target["identity"]:
            continue
        if not target["name"] or target["name"] not in aliases:
            break
        if target["name"] not in names.unique(actor):
            return "", "plain_ambiguous"
        return actor, ""
    return "", "missing"


def _quote(desktop, reply):
    if not reply:
        return "", "none"
    try:
        bubble, reason = locate.visible(desktop, reply["source"], sender=reply["sender"])
        if bubble is None:
            return "", reason
        result = desktop.controls.menu(desktop, bubble, {"引用", "Quote", "Reply"})
        if result == "selected":
            return bubble.source, "quoted"
        return "", "ambiguous" if result == "ambiguous" else "unavailable"
    except Exception:  # noqa: BLE001 - A missing UIA tree can still allow a plain reply.
        desktop.controls.dismiss(desktop, mention=False)
        return "", "unavailable"


class Editor:
    def __init__(self, desktop):
        self.desktop = desktop
        self.ui = desktop.gui._get_uia()
        self.field = self.ui._chat_input()
        self.text = ""
        if not desktop.ready():
            raise Rejected("target_changed")
        if not self.field.HasKeyboardFocus:
            self.field.SetFocus()
            desktop.settle()
        self.require("")

    def read(self):
        if self.desktop.state(check_draft=False) != "ready" or not self.field.HasKeyboardFocus:
            raise Rejected("target_changed")
        value = self.ui._read_edit_value(self.field)
        if not isinstance(value, str):
            raise Rejected("input_unavailable")
        return _normalize(value)

    def require(self, expected):
        if self.read() != _normalize(expected):
            raise Rejected("input_changed")

    def paste(self, text):
        self.require(self.text)
        self.ui._paste_into(self.field, text, clear=False)
        self.desktop.settle()
        self.text += text
        self.require(self.text)

    def mention(self, target, actor):
        def valid():
            return (self.desktop._target(self.ui.current_chat()) == "ready"
                    and _person(self.desktop, target) == (actor, ""))

        self.require(self.text)
        try:
            result = self.desktop.controls.mention(self.desktop, self.field, target["name"], valid, actor)
        except Exception:  # noqa: BLE001 - Never speculate about what was typed.
            self.desktop.controls.dismiss(self.desktop, mention=True)
            result = "unavailable"
        self.desktop.settle()
        draft = self.read()
        prefix = _normalize(self.text)
        literal = "@" + target["name"]
        if result == "selected" and draft == prefix + literal + " ":
            self.text += literal + "\u2005"
            return "entity"
        if draft == prefix + literal and valid():
            # A successful pick can lack a delimiter. A dismissed filter is already plain text.
            self.text += literal
            self.paste(" ")
            return "entity" if result == "selected" else "plain_filtered"
        if draft == prefix + "@":
            self.require(draft)
            self.field.SendKeys("{Backspace}", waitTime=.06)
        self.require(self.text)
        # A contact may leave or be renamed between opening and dismissing the picker.
        _, fallback = _person(self.desktop, target)
        return fallback or ("plain_ambiguous" if result == "ambiguous" else "plain_picker")


def submit(desktop, payload):
    plan = addressing.checked(desktop.scope, payload.address)
    if (not payload.text or len(payload.text) > 2000 or "\x00" in payload.text
            or payload.document or payload.png or payload.video or payload.wav):
        raise Rejected("invalid_packet")
    desktop.gate()
    if not desktop.ready():
        return None
    source, quote = _quote(desktop, plan.get("reply"))
    editor = Editor(desktop)
    states, entities = {}, {}
    targets = addressing.recipients(plan, quote)
    for target in targets:
        key = target["handle"]
        actor, mode = _person(desktop, target)
        if len(editor.text) + len(target["name"]) + 2 + len(payload.text) > 2000:
            mode = "limit"
        if not mode:
            mode = editor.mention(target, actor)
        if mode == "entity":
            entities[key] = actor
        elif mode == "plain_filtered":
            mode = "plain_picker"
        elif mode in addressing.PLAIN:
            editor.paste("@" + target["name"] + " ")
        states[key] = mode
    editor.paste(payload.text)
    before = desktop._before()
    for target in targets:
        key = target["handle"]
        if key in entities and _person(desktop, target) != (entities[key], ""):
            return None
    editor.require(editor.text)
    editor.field.SendKeys("{Enter}", waitTime=.05)
    expected = Expected(editor.text, source, entities, {"quote": quote, "members": states})
    return desktop._confirm(payload, before, expected=expected)
