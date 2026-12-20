"""Narrow, local corroboration of an explicitly requested public handle in a screenshot."""

from __future__ import annotations

import json
import os
import re
import subprocess
from base64 import b64decode
from dataclasses import dataclass
from pathlib import Path

from ..contracts import Rejected
from .services import account_url, excludes_x, route

_HANDLE = re.compile(r"[a-zA-Z0-9_]{1,15}")


@dataclass(frozen=True)
class LocalRecognizer:
    binary: Path

    def __post_init__(self):
        if not self.binary.is_absolute() or not self.binary.is_file() or not os.access(self.binary, os.X_OK):
            raise ValueError("invalid_recognizer")

    def __call__(self, png, *, timeout):
        try:
            # No provider keys, model output or user-controlled command line reaches this helper.
            data = subprocess.run(
                [str(self.binary)],
                input=png,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                cwd="/",
                env={"PATH": "/usr/bin:/bin"},
                timeout=timeout,
                check=True,
            )
            if len(data.stdout) <= 1024:
                return json.loads(data.stdout)
        except (ValueError, OSError, subprocess.SubprocessError, RecursionError):
            pass
        raise Rejected("service_unavailable")


def requested(text):
    text = text.casefold()
    if excludes_x(text) or re.search(
        r"禁止|别|不要|不用|不许|不必|无需|只看图|只识别|只读|仅看|举例|翻译|假如|如果|不查|不搜|不联网|do not|don't|never",
        text,
    ):
        return False
    if "截图" in text and "作者" in text and any(w in text for w in ("最近", "近作", "近期")):
        return True
    return (
        bool(re.search(r"(?<![a-z0-9_])(?:x|twitter|推特)(?![a-z0-9_])", text))
        and bool(re.search(r"图|截图|照片", text))
        and bool(re.search(r"账号|用户|主页|推主|账户|博主", text))
        and bool(re.search(r"最近|近期|最新|时间线|主页|帖子|推文|动态|近几条", text))
        and bool(re.search(r"查|搜|看看|看下|看一|读取|浏览|访问|打开|拉取|找|发了什么", text))
    )


def resolve(helper, images, timeout):
    if len(images) != 1:
        raise Rejected("ambiguous_account")
    if not helper:
        raise Rejected("service_unavailable")
    if timeout <= 0:
        raise Rejected("budget_exhausted")
    handles = helper(
        b64decode(images[0]["image_url"]["url"].split(",", 1)[1], validate=True), timeout=min(timeout, 5)
    )
    if (
        not isinstance(handles, list)
        or len(handles) != 1
        or not isinstance(handles[0], str)
        or not _HANDLE.fullmatch(handles[0])
    ):
        raise Rejected("ambiguous_account")
    handle = handles[0].lower()
    url = account_url(handle)
    if handle.startswith("wxid_") or not route(url):
        raise Rejected("ambiguous_account")
    return handle, url
