"""In-memory synthetic WeChat rows, editor and window. Never imports the native SDK."""
from pathlib import Path

from wechat_agent.v3.contracts import Scope

ROOM = Scope("our-account", "group", "sample@chatroom")
DM = Scope(ROOM.account, "dm", "alice")


def row(text, **kw):
    data = {"sender_username": "alice", "type": "文本", "create_time": 1797580800,
                "local_id": 100, "server_id": "890", "sort_seq": 1234, "content": text}
    return {**data, **kw}


class Chat:
    def __init__(self):
        self.account = ROOM.account
        self.name = "测试小组"
        self.rows = []
        self.members = [{"username": ROOM.account, "room_nick": "助手"},
                        {"username": "alice", "nick_name": "甲"}]
        self.additional = []

    def get_self_info(self):
        return {"username": self.account, "nick_name": "小助手"}

    def get_groups(self):
        return [{"username": ROOM.peer, "name": self.name, "members": self.members}] + self.additional

    def get_messages(self, peer, limit):
        assert peer == ROOM.peer
        return sorted(self.rows, key=lambda r: r["sort_seq"], reverse=True)[:limit]


class Window:
    main_hwnd = 17
    IsEnabled = HasKeyboardFocus = True
    IsOffscreen = False

    def __init__(self, chat):
        self.chat = chat
        self.active = True
        self.count = 0
        self.edit = ""
        self.name = chat.name + "（2）"
        self.on_sent = lambda r: chat.rows.append(r)
        self.image_result = {"status": "success"}
        self.file = None
        self.png = b""

    def _get_uia(self):
        return self

    def current_chat(self):
        return self.name

    def ensure_window(self, wake):
        assert wake is False
        return True

    def _chat_input(self):
        return self

    def _read_edit_value(self, field):
        return self.edit

    def _paste_into(self, field, text, clear):
        assert field is self and not clear
        self.edit = text

    def SendKeys(self, keys, waitTime):
        assert keys == "{Enter}"
        self.count += 1
        self.on_sent(row(self.edit.replace("\n", "\r\n"), sender_username=ROOM.account))
        self.edit = ""

    def send_image(self, path, who, verify):
        assert who is None and verify is False
        self.file = Path(path)
        self.png = self.file.read_bytes()
        self.count += 1
        self.on_sent(row("", type="图片", sender_username=ROOM.account))
        return self.image_result
