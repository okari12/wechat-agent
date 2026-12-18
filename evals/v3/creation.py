"""Test one real planner with synthetic data, silent audio and simulated delivery."""
from __future__ import annotations

import argparse
from contextlib import closing
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import wave

from wechat_agent.v3.app import Application, Message, Scope
from wechat_agent.v3.calendar import stamp
from wechat_agent.v3.providers import provider_for
from .scenarios import FRIDAY


class Speech:
    def __init__(self):
        self.voices = []
        wav = BytesIO()
        with wave.open(wav, "wb") as out:
            out.setparams((1, 2, 24000, 0, "NONE", ""))
            out.writeframes(bytes(48000))
        self.clip = wav.getvalue()
        self.text = "每个月四号提醒我发月报"

    def transcribe(self, data):
        assert data == self.clip
        return self.text

    def synthesize(self, text, voice):
        self.voices.append(voice)
        return self.clip


def evaluate(provider):
    now, speaker = stamp(FRIDAY), "reader"
    scope = Scope("example", "group", "garden")
    outcomes, traces, checks, speech = [], [], {}, Speech()
    with TemporaryDirectory() as directory, closing(Application(
            Path(directory), provider=provider, speech_service=speech, clock=lambda: now, merge_ms=0)) as app:
        app.configure(scope, enabled=True)
        app.set_voice(scope, input_enabled=True, output_enabled=True)
        app.set_persona(scope, name="助手", style="简洁自然", voice="approved")
        app.grant(scope, speaker, {"history.read", "schedule.repeat", "charts.draw"})
        app.backfill(scope, [Message("note", "friend", "海报校对已经完成", now-1000)])

        def prove(name, text, condition, *, reply_to="", direct=False):
            rid = app.receive(scope, Message(name, speaker, text, now, True, reply_to=reply_to,
                                             kind="voice" if direct else "text"))
            for _ in range(2):
                if rows := app.voice.pending(scope):
                    app.voice.upload(scope, rows[0]["ticket"], speech.clip, sha256(speech.clip).hexdigest())
                assert app.work_one() == rid
                state = app.status(scope, speaker, rid)
                if state["reason"] != "waiting_voice":
                    break
            traces.extend(state["trace"])
            outcomes.append(state["reason"])
            packet = app.delivery.claim(scope, "simulator")
            checks[name] = bool(packet and condition(packet))
            if packet and app.delivery.begin(scope, "simulator", packet.attempt):
                app.delivery.receipt(scope, "simulator", packet.attempt, "confirmed")
            return rid

        prove("line", "画一张折线图，标题用净增人数。周一 -12 人，周二 0 人，周三 43 人。",
              lambda p: p.asset.startswith("v3-chart-") and "净增人数" in p.text and "-12" in p.text)
        prove("bars", "按我给的比例画条形图，东区 27.1%，西区 72.9%。",
              lambda p: p.asset.startswith("v3-chart-") and "27.1%" in p.text and "72.9%" in p.text)
        original = prove("summary", "文字总结一下今天本群的聊天", lambda p: p.kind == "text" and "校对" in p.text)
        copy = prove("report_image", "再把刚才这份总结绘制成长图", lambda p: p.asset.startswith("v3-report-"))
        summary = app.report(scope, original)
        checks["reuse"] = bool(summary and summary == app.report(scope, copy) and "净增人数" not in str(summary))
        prove("greet", "发条语音说声下午好", lambda p: p.kind == "voice" and speech.voices == ["approved"])
        app.receive(scope, Message("clip", speaker, "[语音]", now, kind="voice"))
        prove("transcribe", "麻烦打字告诉我这段录音在说什么",
              lambda p: speech.text in p.text and not app.jobs(scope, speaker), reply_to="clip")
        speech.text = "给郁金香浇水有什么注意事项？"
        prove("spoken", "[语音]", lambda p: p.kind == "voice" and "水" in p.text, direct=True)

    return {"checks": checks, "passed": sum(checks.values()), "actions": outcomes,
            "calls": sum(e["code"] == "model_started" for e in traces),
            "usage": {k: sum(e[k] for e in traces) for k in ("tokens_in", "tokens_out")}}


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
