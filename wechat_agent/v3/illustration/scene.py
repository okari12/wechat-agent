"""Typed requests for a small, local illustration vocabulary, independent of image transport."""

from __future__ import annotations

import re
from dataclasses import dataclass, fields

from ..context.excerpts import clean
from ..contracts import Rejected
from ..policy.egress import indirect_order, redact
from ..workspace.derived import deliverable

ANIMALS = ("panda", "rabbit", "dog", "bear", "cat", "fox")
POSES = ("sleeping", "cheering", "surprised", "concentrating", "smiling", "teary")
SCENES = ("cardboard_box", "laptop", "coffee", "cloud", "quilt", "meadow")
PALETTES = ("peach", "mint", "blueberry", "lemon", "rose")
MOTIFS = ("sparkles", "hearts", "loading", "rain", "notes", "none")

_OMIT = re.compile(
    r"(?:不要|别|不用|无需|禁止|去掉|不许|不放|不写|不需要|避开|移除|删掉|取消|不加|不带|不要用|原来|原先|不是)[^，,。！；\n]{0,10}$"
)
@dataclass(frozen=True)
class Scene:
    animal: str
    pose: str
    scene: str
    palette: str
    motif: str
    top: str = ""
    bottom: str = ""


def eligible(event):
    text = event["body"]
    return (not any(event.get(k) for k in ("binding", "reply_to", "parts", "record")) and
            0 < len(text) <= 640 and deliverable(text) and not indirect_order(text) and redact(text) == text)


def caption(text):
    if not isinstance(text, str) or len(text) > 22 or clean(text, None) != text or "[已隐藏]" in text:
        raise Rejected("illustration_text")
    if not re.fullmatch(r"[\u3400-\u9fff\u3000-\u303f\uFF01-\uFF5E ·…—a-zA-Z0-9,.!'?:+\-()%#/]*", text):
        raise Rejected("illustration_text")
    return text


class Brief:
    def __init__(self, text):
        self.text = text

    def spec(self):
        values = {"animal": (ANIMALS, "主角"), "scene": (SCENES, "场景"), "pose": (POSES, "动作与表情"),
                  "palette": (PALETTES, "配色"), "motif": (MOTIFS, "点缀")}
        return {**{k: {"type": "string", "enum": list(items), "description": note} for k, (items, note) in values.items()},
                **{k: {"type": "string", "maxLength": 22, "description": f"{pos}行指定原文，未指定填空字符串。"}
                   for k, pos in (("top", "上"), ("bottom", "下"))}}

    def validate(self, args):
        if set(args) != {f.name for f in fields(Scene)}:
            raise Rejected("invalid_arguments")
        for key, spec in self.spec().items():
            value = args[key]
            if not isinstance(value, str) or ("enum" in spec and value not in spec["enum"]):
                raise Rejected("invalid_arguments")
        scene = Scene(**args)
        labels = [caption(x) for x in (scene.top, scene.bottom) if x]
        for label in labels:
            index = self.text.find(label)
            if index < 0 or labels.count(label) > self.text.count(label) or _OMIT.search(self.text[:index]):
                raise Rejected("illustration_text")
        return scene
