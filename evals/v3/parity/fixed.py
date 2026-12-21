"""One clock and one provider script for two independently imported application versions."""

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from io import BytesIO

CN = timezone(timedelta(hours=8))
ANCHOR = datetime(2026, 12, 18, 21, tzinfo=CN)
NOW = int(ANCHOR.timestamp()) * 1000
ALLOW = {"action": "allow", "category": "safe", "reason": "clear", "source": "unknown"}
TITLE = "应用更新"
ARTICLE = "新版提供批量导出功能，支持按日期分组和选择导出目录。对路径有空格的文件提供兼容支持。"
HTML = ("<title>" + TITLE + "</title><article>" + ARTICLE + "</article>").encode()
STYLE = "说话简洁。"
SUMMARY = {"topics": [{"title": "校对", "body": "群里在汇报校对进度。", "refs": [1]}], "quotes": []}
MEDIA = "刚才那张图片是什么颜色？"
PREFIX = "fixture-"
DATA = re.compile(r"data:image/[^;]+;base64,[a-zA-Z0-9+/=]+")


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls.fromtimestamp(NOW / 1000, tz)


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


@dataclass(frozen=True)
class Case:
    kind: str
    number: int

    @property
    def id(self):
        return f"{self.kind}-{self.number:03d}"

    @property
    def room(self):
        return PREFIX + self.id + "@chatroom"

    @property
    def url(self):
        return "https://reading.example/post/" + str(self.number)

    @property
    def day(self):
        return 1 + (self.number + 3) % 28

    @property
    def due(self):
        day = self.day
        when = ANCHOR.replace(day=day, hour=9)
        if when <= ANCHOR:
            when = when.replace(year=2027, month=1)
        return int(when.timestamp()) * 1000

    @property
    def hour(self):
        return 14 + self.number % 6

    @property
    def prompt(self):
        return {
            "chat": f"帮我把这句话改得客气点，{self.hour}点前校对。",
            "tools": f"每个月{self.day}号提醒发月报",
            "links": "请读一下 " + self.url,
            "media": MEDIA,
            "reports": "生成今日群报长图",
        }[self.kind]

    @property
    def reply(self):
        return {
            "chat": f"麻烦你在{self.hour}点前核对一下，谢谢。",
            "tools": f"已设置每月{self.day}号上午9点提醒发月报。",
            "links": "新版提供批量导出功能。",
            "media": "图片是红色的。",
            "reports": "今日群报已生成。",
        }[self.kind]

    @property
    def history(self):
        return [
            (
                f"p-{self.id}-{i}",
                "bob" if i % 2 else "carol",
                "乙" if i % 2 else "丙",
                f"校对进度第{self.number + 1}批第{i + 1}份",
                NOW - (18 - i) * 3300000,
            )
            for i in range(18)
        ]


def photo():
    from PIL import Image

    out = BytesIO()
    with Image.new("RGB", (96, 96), "red") as picture:
        picture.save(out, "PNG")
    return out.getvalue()


class Provider:
    supports_vision = True

    def start(self, case):
        self.case = case
        self.calls = self.inputs = self.outputs = self.images = 0
        self.saw_page = self.saw_history = self.reviewed = False
        self.unexpected = False

    def chat(self, *, instructions, messages, tools=(), **kw):
        payload = encode((instructions, messages, tools))
        stripped, images = DATA.subn("[image]", payload)
        self.inputs += len(stripped)
        self.images += images
        self.calls += 1
        self.saw_page |= "按日期分组" in stripped
        self.saw_history |= "校对进度第" in stripped
        result, output = self.response(self.case, self.calls)
        self.outputs += len(output)
        return result


def failure(case, provider, parts, confirmed, checks):
    if not parts or not confirmed:
        return "not_confirmed"
    if provider.unexpected:
        return "unexpected_call"
    if case.kind == "tools" and not checks.get("job"):
        return "missing_job"
    if case.kind == "links" and not (provider.saw_page and checks.get("fetch") and checks.get("policy_ok", provider.reviewed)):
        return "missing_page_or_review"
    if case.kind == "reports":
        if not provider.saw_history or sum(kind == "image" and valid for kind, _, valid in parts) != 1:
            return "missing_report"
    elif case.kind == "media" and provider.images != 1:
        return "missing_picture"
    elif case.kind != "tools" and case.reply not in "\n".join(text for _, text, _ in parts):
        return "missing_reply"
    if not checks.get("tools_ok", True) or not all(ok for _, _, ok in parts):
        return "tool_or_delivery_error"
    return ""
