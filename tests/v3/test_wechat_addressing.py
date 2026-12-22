"""Run the actual gateway, journal, resolver and UIA driver over a synthetic WeChat tree."""
from __future__ import annotations

import json
import sys
from types import SimpleNamespace

import pytest

from adapters.windows_wechat.v3 import messages, records
from adapters.windows_wechat.v3.controls import NativeControls
from adapters.windows_wechat.v3.desktop import Desktop
from evals.v3.desktop_fixture import ROOM, Chat, Window, row
from wechat_agent.v3.contracts import Message, Rejected
from wechat_agent.v3.delivery import addressing
from wechat_agent.v3.delivery.device import Device, Payload

from .http_support import running_gateway
from .native_support import tools


def node(role, name="", *, children=(), top=20, bottom=55, hwnd=17, click=None):
    box = SimpleNamespace(top=top, bottom=bottom, left=10, right=500, height=lambda: bottom - top)
    return SimpleNamespace(ClassName="mmui::" + role, Name=name, IsEnabled=True, IsOffscreen=False,
                           ControlTypeName=role, ProcessId=300, NativeWindowHandle=hwnd,
                           GetChildren=lambda: list(children), BoundingRectangle=box, Click=click)


class PopupClock:
    """Only advance synthetic picker/menu polling. Worker and receipt timeouts use real clocks."""
    now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class Editor(Window):
    pid = 300

    def __init__(self, monkeypatch):
        super().__init__(Chat())
        monkeypatch.setattr("adapters.windows_wechat.v3.controls.time", PopupClock())
        self.chat.rows = [row("只在本群可见的原文")]
        self.visible = [node("ChatTextItemView", self.chat.rows[0]["content"])]
        self.actions = []
        self.popup = None
        self.quoted = ""
        self.at = []
        self.fault = ""
        root = SimpleNamespace(GetChildren=lambda: [self.popup] if self.popup else [])
        monkeypatch.setitem(sys.modules, "uiautomation",
                            SimpleNamespace(GetRootControl=lambda: root, RightClick=self.right))
        monkeypatch.setitem(sys.modules, "win32gui", SimpleNamespace(
            GetWindow=lambda *_: 17, GetForegroundWindow=lambda: 17, GetAncestor=lambda h, _: h,
            WindowFromPoint=lambda _: 18 if self.popup else 17, PostMessage=self.dismiss))
        monkeypatch.setitem(sys.modules, "win32con", SimpleNamespace(WM_KEYDOWN=1, WM_KEYUP=2, VK_ESCAPE=27))
        self.desktop = Desktop(self.chat, self, ROOM, self.chat.name, active=lambda h: self.active,
                               gate=lambda: self.actions.append("gate"), settle=lambda: None,
                               controls=NativeControls(), timeout=0)

    def dismiss(self, *_):
        self.popup = None

    def _message_list(self):
        return node("MessageList", children=self.visible, top=0, bottom=400)

    def _row_content_point(self, rect):
        return 80, rect.top + 10

    def right(self, *args, **kwargs):
        self.actions.append("right")
        def choose(**_):
            self.actions.append("quote")
            self.quoted = "999" if self.fault == "wrong_quote" else "890"
            self.dismiss()
        label = "复制" if self.fault == "no_menu" else "引用"
        self.popup = node("Menu", hwnd=18, children=[node("MenuItem", label, click=choose)])

    def _paste_into(self, field, text, clear):
        assert not clear
        if self.popup:
            assert self.fault in ("filtered", "filter_empty") and text == "甲"
            if self.fault == "filtered":
                self.popup.GetChildren = lambda: self.filtered
        self.edit += text

    def SendKeys(self, keys, waitTime):
        self.actions.append(keys)
        if keys == "{Shift}(2)":
            self.edit += "@"
            if self.fault == "no_picker":
                return
            def option(user):
                name = user["nick_name"]

                def choose(**_):
                    self.dismiss()
                    if self.fault != "selection":
                        if self.fault == "filtered":
                            self.edit = self.edit.removesuffix(name)
                        self.edit += name + "\u2005"
                        if self.fault != "flattened":
                            self.at.append(user["username"])

                return node("ListItemControl", name, click=choose)

            choices = [option(user) for user in self.chat.members if "nick_name" in user]
            if self.fault == "duplicate":
                choices *= 2
            if self.fault in ("filtered", "filter_empty"):
                self.filtered = choices
                choices = []
            self.popup = node("AtMemberWindow", hwnd=18, children=choices)
        elif keys == "{Back}":
            assert self.edit.endswith("@")
            self.edit = self.edit[:-1]
        else:
            assert keys == "{Enter}" and not self.popup
            self.count += 1
            ids = ",".join(self.at) if self.fault != "wrong_at" else "bob"
            meta = f"<msgsource><atuserlist><![CDATA[{ids}]]></atuserlist></msgsource>"
            body = self.edit
            if self.quoted:
                body = (f"<msg><appmsg><type>57</type><title>{body}</title>"
                        f"<refermsg><svrid>{self.quoted}</svrid></refermsg></appmsg></msg>")
            sent = row(body, type="引用" if self.quoted else "文本", sender_username=ROOM.account,
                       msgsource=meta, local_id=101, server_id="891", sort_seq=1235)
            self.chat.get_message_row = lambda *_a, **_kw: sent
            self.chat.rows.append(dict(sent, content="[引用]" if self.quoted else body, msgsource=""))
            self.edit = ""


def person(ident="alice", name="甲", token="a"):
    return {"handle": token * 20, "name": name, "identity": addressing.member_id(ROOM.key, ident)}


def packet(*, mention=True, quote=True):
    member = person()
    plan = {"scope": ROOM.key, "mentions": [member] if mention else []}
    if quote:
        plan["reply"] = {"handle": "d" * 20, "sender": member["identity"],
                             "source": addressing.source_id(ROOM.key, messages.source_key("890"))}
        if not mention:
            plan["fallback"] = member
    return Payload(ROOM, "item", "收到", b"", address=plan)


def stage(trial):
    trial.app.configure(ROOM, enabled=True)
    trial.app.grant(ROOM, "alice", {"history.read", "chat.mention"})
    chosen = {}

    def choose():
        data = json.loads(trial.model.calls[-1]["messages"][0]["content"])
        assert "reply_targets" not in data and set(data["trigger"]) == {"msg", "uid"}
        chosen.update(reply_to=data["trigger"]["msg"], mention_user_ids=[data["trigger"]["uid"]])
        return tools(("a", "attach", chosen))
    trial.model.replies = [choose, "收到"]
    trial.app.receive(ROOM, Message(messages.source_key("890"), "alice", "只在本群可见的原文", trial.now[0], True, author="甲"))
    assert trial.app.work_one()
    assert chosen
    return chosen


@pytest.mark.parametrize("fault", ["", "offscreen", "duplicate", "restart"])
def test_end_to_end_confirmed_and_replay_without_resend(trial, tmp_path, monkeypatch, fault):
    chosen = stage(trial)
    editor = Editor(monkeypatch)
    editor.fault = fault
    if fault == "offscreen":
        editor.visible.clear()
    desktop = editor.desktop
    with running_gateway(trial.app, scope=ROOM) as client:
        def send(payload):
            assert payload.text == "收到" and payload.address
            wire = str(payload.address)
            assert "原文" not in wire and "alice" not in wire and "wx:" not in wire
            return desktop.submit(payload)

        with Device(tmp_path / "wx", client, ROOM, "desk") as device:
            if fault == "restart":
                def lost(*args):
                    raise OSError("ack lost")
                device._ack = lost
                with pytest.raises(OSError, match="ack lost"):
                    device.poll(desktop.ready, send, formats=("addressing",))
            else:
                assert device.poll(desktop.ready, send, formats=("addressing",)) == "confirmed"
        with Device(tmp_path / "wx", client, ROOM, "desk") as device:
            assert device.poll(desktop.ready, send, formats=("addressing",)) is None
            assert device.resolve(messages.source_key("891"))
    assert editor.count == 1
    with trial.app.store.read() as db:
        sent = db.execute("SELECT * FROM outbox WHERE s=?", (ROOM.key,)).fetchone()
        actual = json.loads(sent["actual"])
        proof = json.loads(sent["receipt"])["address"]
        assert sent["state"] == "confirmed"
        requested = json.loads(sent["requested"])
        run = db.execute("SELECT * FROM runs WHERE id=?", (sent["run"],)).fetchone()
        expected = [addressing.scene._token(run, "member", "alice")]
        anchor = addressing.scene._token(run, "message", messages.source_key("890"))
        assert requested["reply_to"] == anchor != chosen["reply_to"]
        assert requested["mention_user_ids"] == expected != chosen["mention_user_ids"]
        assert actual["reply_to"] == ("none" if fault == "offscreen" else anchor)
        assert actual["mention_user_ids"] == ([] if fault == "duplicate" else expected)
        assert proof["quote"] == ("offscreen" if fault == "offscreen" else "quoted")
        assert sent["text"] == ("@甲 收到" if fault == "duplicate" else "@甲\u2005收到")
        assert sent["fallback_reason"] == {"duplicate": "mention_ambiguous",
                                            "offscreen": "reply_offscreen"}.get(fault, "")


@pytest.mark.parametrize(("fault", "expected"), [
    ("no_picker", "plain_picker"), ("selection", "plain_picker"), ("duplicate", "plain_ambiguous"),
    ("same_name", "plain_ambiguous"), ("renamed", "missing"), ("removed", "missing"),
    ("no_menu", "entity"), ("offscreen", "entity"), ("two_rows", "entity"), ("bad_sender", "entity"),
])
def test_quote_fallback_only_mentions_known_member_once(monkeypatch, fault, expected):
    ui = Editor(monkeypatch)
    ui.fault = fault
    if fault == "same_name":
        ui.chat.members.append({"username": "bob", "nick_name": "甲"})
    if fault == "renamed":
        ui.chat.members[1]["nick_name"] = "乙"
    if fault == "removed":
        ui.chat.members.pop()
    if fault == "two_rows":
        ui.visible *= 2
    elif fault == "bad_sender":
        ui.chat.rows[0]["sender_username"] = "bob"
    elif fault != "no_menu":
        ui.visible.clear()
    result = ui.desktop.submit(packet(mention=False))
    assert result.address["members"] == {"a" * 20: expected}
    assert result.address["quote"] != "quoted" and ui.count == 1
    assert ui.at == (["alice"] if expected == "entity" else [])
    if expected == "plain_ambiguous" and fault == "same_name":
        assert "{Shift}(2)" not in ui.actions
    if fault != "no_menu":
        assert "right" not in ui.actions


@pytest.mark.parametrize("fault", ["wrong_at", "wrong_quote"])
def test_mismatched_native_receipt_is_unknown_never_retry(monkeypatch, fault):
    ui = Editor(monkeypatch)
    ui.fault = fault
    assert ui.desktop.submit(packet()) is None and ui.count == 1


@pytest.mark.parametrize("fault", ["cross", "four", "all", "free_text", "duplicate", "fallback", "draft"])
def test_invalid_address_never_touches_input(monkeypatch, fault):
    ui = Editor(monkeypatch)
    p = packet()
    if fault == "cross":
        p.address["scope"] = "other"
    if fault == "all":
        p.address["mentions"][0]["name"] = "所有人"
    if fault == "four":
        p.address["mentions"].extend([person(c, c, c) for c in "bce"])
    if fault == "free_text":
        p.address["reply"]["body"] = "原文"
    if fault == "duplicate":
        p.address["mentions"] *= 2
    if fault == "fallback":
        p.address["fallback"] = person("wrong", "乙", "b")
    if fault == "draft":
        ui.edit = "用户草稿"
    assert ui.desktop.submit(p) is None and not ui.actions


def test_native_source_identity_required_for_scoped_metadata():
    entry = row("alice:\n@朋友 备注\u2005查下定时任务", source="")
    meta = "prefix<msgsource><atuserlist><![CDATA[our&#45;account,our-account]]></atuserlist></msgsource>"
    chat = Chat()
    chat.get_message_row = lambda *_a, **_kw: dict(entry, msgsource=meta.encode())
    names = messages.Directory({"alice": ("甲",)})
    msg = messages.decode(ROOM, records.expand(chat, ROOM, entry), names)
    assert msg.addressed and msg.text == "查下定时任务"
    assert not messages.decode(ROOM, row(meta), names).addressed
    assert not messages.decode(ROOM, dict(entry, source=meta.replace("our-account", "notify@all").replace(
        "our&#45;account", "notify@all")), names).addressed
    chat.get_message_row = lambda *_a, **_kw: dict(entry, sender_username="bob", msgsource=meta)
    assert not messages.decode(ROOM, records.expand(chat, ROOM, entry), names).addressed


def test_unsupported_device_receipt_cannot_claim_another_target():
    with pytest.raises(Rejected, match="invalid_receipt"):
        addressing.validate(packet().address, {"quote": "quoted", "members": {"bob": "entity"}})


def test_three_recipients_keep_order_and_mixed_modes(monkeypatch):
    ui = Editor(monkeypatch)
    ui.chat.members.extend([{"username": "bob", "nick_name": "乙"},
                            {"username": "carol", "nick_name": "丙"},
                            {"username": "other", "nick_name": "乙"}])
    p = packet(quote=False)
    p.address["mentions"].extend([person("bob", "乙", "b"), person("carol", "丙", "c")])
    proof = ui.desktop.submit(p).address
    assert proof == {"quote": "none", "members": {"a" * 20: "entity", "b" * 20: "plain_ambiguous", "c" * 20: "entity"}}
    assert ui.actions.count("{Enter}") == 1 and ui.at == ["alice", "carol"]
    assert ui.chat.rows[-1]["content"] == "@甲\u2005@乙 @丙\u2005收到"


def test_recycled_ui_node_is_not_a_quote(monkeypatch):
    ui = Editor(monkeypatch)
    right = ui.right

    def replaced(*args, **kwargs):
        right(*args, **kwargs)
        ui.visible[0].Name = "新消息"

    monkeypatch.setattr(sys.modules["uiautomation"], "RightClick", replaced)
    receipt = ui.desktop.submit(packet(mention=False))
    assert receipt.address["quote"] == "unavailable"
    assert "quote" not in ui.actions and ui.at == ["alice"] and ui.count == 1


def test_member_changes_while_picker_is_open(monkeypatch):
    ui = Editor(monkeypatch)
    send = ui.SendKeys
    def keys(value, waitTime):
        send(value, waitTime)
        if value == "{Shift}(2)":
            ui.chat.members[1]["username"] = "other"
    ui.SendKeys = keys
    confirmation = ui.desktop.submit(packet(quote=False))
    assert not ui.at
    assert confirmation and confirmation.address["members"]["a" * 20] == "missing"
    assert ui.chat.rows[-1]["content"] == "收到"


@pytest.mark.parametrize("fault", ["exclude", "window", "grant"])
def test_authority_fenced_after_native_claim(trial, fault):
    stage(trial)
    delivery = trial.app.delivery
    p = delivery.claim(ROOM, "desk", native_address=True)
    assert p.address
    if fault == "exclude":
        trial.app.exclude(ROOM, messages.source_key("890"))
    elif fault == "window":
        for i in range(30):
            trial.app.receive(ROOM, Message(f"later{i}", "bob", "后来发的", trial.now[0]))
    else:
        trial.app.grant(ROOM, "alice", set())
    assert not delivery.begin(ROOM, "desk", p.attempt)
    with trial.app.store.read() as db:
        assert db.execute("SELECT state FROM outbox WHERE id=?", (p.item,)).fetchone()[0] == "cancelled"


def test_unbound_or_wrong_proof_cannot_create_confirmed_history(trial):
    stage(trial)
    delivery = trial.app.delivery
    p = delivery.claim(ROOM, "desk", native_address=True)
    assert delivery.begin(ROOM, "desk", p.attempt)
    proof = {"quote": "quoted", "members": {p.address["mentions"][0]["handle"]: "entity"}}
    for link, detail in [(None, proof), (p.item, None), (p.item, dict(proof, members={"bad": "entity"})),
                         (p.item, dict(proof, quote="other")), (p.item, dict(proof, unsafe="raw"))]:
        with pytest.raises(Rejected, match="invalid_receipt"):
            delivery.receipt(ROOM, "desk", p.attempt, "confirmed", reply_item=link, address=detail)
    assert delivery.receipt(ROOM, "desk", p.attempt, "confirmed", reply_item=p.item, address=proof) == "confirmed"
    with trial.app.store.read() as db:
        assert not db.execute("SELECT 1 FROM address_attempts").fetchall()
        assert not db.execute("SELECT 1 FROM trace WHERE code IN ('reply_unsupported','mention_unsupported')").fetchall()


@pytest.mark.parametrize(("fault", "expected"), [
    ("filtered", "entity"), ("filter_empty", "plain_picker"), ("flattened", "plain_unverified"),
])
def test_large_picker_search_and_flattened_entity_are_reported_honestly(monkeypatch, fault, expected):
    ui = Editor(monkeypatch)
    ui.fault = fault
    result = ui.desktop.submit(packet(quote=False))
    assert result.address == {"quote": "none", "members": {"a" * 20: expected}}
    assert ui.count == 1 and ui.chat.rows[-1]["content"].replace("\u2005", " ") == "@甲 收到"


@pytest.mark.parametrize("fault", ["local_alias", "native_id"])
def test_private_alias_and_conflicting_automation_id_only_veto_selection(monkeypatch, fault):
    from adapters.windows_wechat.v3.inbound import directory
    ui = Editor(monkeypatch)
    if fault == "local_alias":
        ui.chat.members.append({"username": "bob", "nick_name": "乙", "remark": "甲"})
        standard = directory(ui.chat, ROOM, ui.chat.get_self_info())
        assert standard.aliases["bob"] == ("乙",)
    else:
        send = ui.SendKeys

        def keys(value, waitTime):
            send(value, waitTime)
            if value == "{Shift}(2)":
                ui.popup.GetChildren()[0].AutomationId = "wxid_other"

        ui.SendKeys = keys
    receipt = ui.desktop.submit(packet(quote=False))
    assert not ui.at and receipt.address["members"]["a" * 20] == "plain_ambiguous"
    assert ui.chat.rows[-1]["content"] == "@甲 收到"
    assert "wxid_other" not in str(receipt)


def test_readable_other_speaker_cannot_be_pinged_by_automatic_fallback(trial, monkeypatch):
    trial.app.configure(ROOM, enabled=True)
    trial.app.grant(ROOM, "alice", {"history.read"})
    trial.app.receive(ROOM, Message(messages.source_key("882"), "bob", "前一条", trial.now[0] - 1, author="乙"))

    def choose():
        row, = json.loads(trial.model.calls[-1]["messages"][0]["content"])["nearby"]
        assert "uid" not in row
        return tools(("route", "attach", {"reply_to": row["msg"]}))

    trial.model.replies = [choose, "收到"]
    trial.app.receive(ROOM, Message(messages.source_key("890"), "alice", "请引用上一条回复", trial.now[0], True, author="甲"))
    assert trial.app.work_one()
    packet = trial.app.delivery.claim(ROOM, "desk", native_address=True)
    assert set(packet.address) == {"scope", "reply", "mentions"} and not packet.address["mentions"]
    ui = Editor(monkeypatch)
    ui.chat.members.append({"username": "bob", "nick_name": "乙"})
    proof = ui.desktop.submit(Payload(ROOM, packet.item, packet.text, b"", address=packet.address))
    assert proof.address == {"quote": "offscreen", "members": {}}
    assert not ui.at and ui.chat.rows[-1]["content"] == "收到"
