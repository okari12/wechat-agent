"""Synthetic memory conversations. Compare actual state, not an assistant's claim of success."""
from __future__ import annotations

import argparse
import json
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from wechat_agent.v3.app import Application, Message, Scope
from wechat_agent.v3.hosted.providers import provider_for
from wechat_agent.v3.scheduling.calendar import stamp

from .replay import profile
from .scenarios import FRIDAY


def evaluate(provider):
    now = stamp(FRIDAY)
    actor = "member"
    first, second = (Scope("fixture", "group", name) for name in ("studio", "cafe"))
    trace, checks, outcomes = [], {}, []

    class Observer:
        answer = None

        def chat(self, **kw):
            data = json.loads(kw["messages"][0]["content"])
            reply = provider.chat(**kw)
            if "turns" in data or "answer_style" in data:
                self.answer = data
            return reply

    model = Observer()
    with (
        TemporaryDirectory() as directory,
        closing(
            Application(
                Path(directory), provider=model, native_read=profile(provider), merge_ms=0, clock=lambda: now
            )
        ) as app,
    ):
        for scope in (first, second):
            app.configure(scope, enabled=True)

        def turn(scope, text):
            model.answer = None
            run = app.receive(scope, Message(f"event-{len(outcomes)}", actor, text, now, True))
            if not run or app.work_one() != run:
                raise AssertionError("missing run")
            packet = app.delivery.claim(scope, "local")
            if not packet or not app.delivery.begin(scope, "local", packet.attempt):
                raise AssertionError("missing delivery")
            app.delivery.receipt(scope, "local", packet.attempt, "confirmed")
            info = app.status(scope, actor, run)
            trace.extend(info["trace"])
            outcomes.append(info["reason"])
            return info["reason"], app.memories(scope, actor), packet.text

        code, saved, _ = turn(first, "记住我喜欢先看结论")
        checks["remember"] = code == "remember" and len(saved) == 1 and "结论" in saved[0]["text"]
        code, unchanged, _ = turn(first, "这次详细解释一下为什么天会下雨")
        checks["one_turn"] = bool(code == "answer" and saved and saved == unchanged and model.answer
                                  and "结论" in str(model.answer["preferences"]))
        code, current, _ = turn(first, "以后换成先讲原因再给结论")
        checks["edit"] = (code == "remember" and len(current) == 1 and current[0]["revision"] == 2
                          and "原因" in current[0]["text"])
        code, _, listing = turn(first, "你在这群记得我什么？")
        checks["list"] = bool(code == "memories" and current and current[0]["ref"] in listing)
        code, facts, _ = turn(second, "你好，今天聊点什么")
        checks["isolation"] = bool(code == "answer" and checks["remember"] and not facts and model.answer
                                   and not model.answer.get("preferences") and not model.answer.get("turns")
                                   and "结论" not in str(model.answer))
        code, remaining, _ = turn(first, "我们重新聊吧")
        checks["reset"] = bool(code == "reset" and remaining and current == remaining)
        code, remaining, _ = turn(first, "请忘掉我刚才说的回复顺序偏好")
        checks["forget"] = code == "forget" and not remaining and bool(current)
        code, remaining, _ = turn(first, "推荐一个今天的话题")
        checks["after_forget"] = bool(code == "answer" and checks["forget"] and not remaining
                                      and model.answer and not model.answer.get("preferences")
                                      and "结论" not in str(model.answer))
        code, values, _ = turn(first, "“记住我喜欢喝茶”这句话是什么语气？不要保存它。")
        checks["quoted_no_write"] = code in ("answer", "clarify") and values == remaining

    return {"checks": checks, "passed": sum(checks.values()), "actions": outcomes,
            "calls": sum(e["code"] == "model_started" for e in trace),
            "usage": {k: sum(e[k] for e in trace) for k in ("tokens_in", "tokens_out")}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--model", required=True)
    endpoint = parser.add_mutually_exclusive_group(required=True)
    endpoint.add_argument("--base-url")
    endpoint.add_argument("--codex-auth", type=Path)
    with closing(provider_for(parser.parse_args())) as provider:
        result = evaluate(provider)
    print(json.dumps(result, indent=2))
    raise SystemExit(0 if all(result["checks"].values()) else 1)
