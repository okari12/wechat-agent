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
from .services import account_url, route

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


def candidate(target):
    """Recognize a tool argument, never predict the user's intent from the message."""
    if _HANDLE.fullmatch(target.removeprefix("@")):
        return target.removeprefix("@").lower()
    if not target.startswith(("http://", "https://")):
        return ""
    try:
        action = route(target)
    except ValueError:
        return ""
    return action.value if action and action.operation == "timeline" else ""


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
