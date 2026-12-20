"""Typed requests for a small, local illustration vocabulary, independent of image transport."""

from __future__ import annotations

import re
from dataclasses import dataclass, fields

from ..contracts import Rejected
from ..derived import deliverable
from ..egress import indirect_order, redact
from ..excerpts import clean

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
        values = {"animal": ANIMALS, "scene": SCENES, "pose": POSES, "palette": PALETTES, "motif": MOTIFS}
        return {**{k: {"type": "string", "enum": list(items)} for k, items in values.items()},
                **{k: {"type": "string", "maxLength": 22} for k in ("top", "bottom")}}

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
