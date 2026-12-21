"""Run one synthetic turn without model credentials, shell tools or network access."""

import base64
import hashlib
import json
import os
import subprocess
import sys
from dataclasses import fields
from unittest.mock import patch

from .fixed import DATA, Case, encode
from .worker import blocked, isolated


def _send(kind, value):
    print(encode({kind: value}), file=sys.__stdout__, flush=True)


def measure(session, case):
    from wechat_agent.types import LLMResponse, ToolCall

    checks = {"history": False, "page": False, "picture": False, "review": False}

    def chat(*, instructions, messages, tools=(), **ignored):
        payload, images = DATA.subn("[image]", encode((instructions, messages)))
        checks["history"] |= "校对进度第" in payload
        checks["page"] |= "按日期分组" in payload
        checks["picture"] |= images > 0
        _send("model", {"instructions": instructions, "messages": messages, "tools": tools})
        raw = json.loads(sys.stdin.readline())
        raw["tool_calls"] = tuple(ToolCall(**t) for t in raw.get("tool_calls", ()))
        # The archived build predates cached-token metering. Full accounting stays in the parent.
        answer = LLMResponse(**{f.name: raw[f.name] for f in fields(LLMResponse) if f.name in raw})
        if "action、category、reason、source" in instructions:
            from wechat_agent.core.share_review import InvalidDecision, ReviewDecision

            try:
                decision = ReviewDecision.parse(answer.content, topics="中国政治", visuals=())
                checks["review"] |= decision.action == "allow"
            except InvalidDecision:
                pass
        return answer

    session.model.chat = chat
    images = {}
    attachments = []

    def capture(data):
        digest = hashlib.sha256(data).hexdigest()
        images[digest] = base64.b64encode(data).decode("ascii")
        attachments.append(digest)

    request = session.prepare(case)
    parts = session.turn(request, capture=capture)
    verified, observed = session.check(case, parts)
    checks.update(observed)
    messages = []
    for kind, text, ok in parts:
        if ok and kind == "text":
            messages.append({"kind": kind, "text": text})
        elif ok and kind == "image":
            messages.append({"kind": kind, "sha256": attachments.pop(0)})
    return {"case_id": case.id, "confirmed": verified, "checks": checks, "messages": messages, "images": images}


def main(variant, source, folder, kind, number):
    with (
        patch.object(subprocess, "Popen", blocked),
        patch.object(os, "system", blocked),
        isolated(variant, source, folder) as session,
    ):
        result = measure(session, Case(kind, number))
    _send("result", result)
