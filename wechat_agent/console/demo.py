"""Shared isolated single-turn simulation and speech preview. Never starts a listener."""
import base64
from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import uuid

import httpx

from wechat_agent.billing import YUAN
from wechat_agent.core.voice_bindings import binding_dir
from wechat_agent.core.voice_profile import load_profile
from wechat_agent.providers.dashscope_voice import DashScopeVoice, VoiceError
from wechat_agent.providers.tls import client_verify
from wechat_agent.storage.db import Database
from wechat_agent.types import InboundEvent

LINES = {
    "neutral": ("日常", "今天的云朵，好像一只小兔子。"),
    "happy": ("开心", "好耶！我们一起去看彩虹吧！"),
    "sad": ("委屈", "唔……我还以为，你把我忘了呢。"),
    "surprised": ("惊讶", "诶？这颗星星，真的会唱歌吗？"),
}


def preview(cfg, billing, persona, emotion):
    _, text = LINES[emotion]
    profile = load_profile(cfg, persona)
    with httpx.Client(timeout=40, trust_env=False, verify=client_verify(trust_env=False)) as client:
        service = DashScopeVoice(client, cfg.dashscope_api_key)
        service.billing = billing
        with billing.scope("preview", persona, uuid.uuid4().hex):
            try:
                wav = profile.render(service, text, emotion)
            except VoiceError as exc:
                if profile.locked:
                    raise ValueError("复刻音色试听失败，请检查音色绑定和百炼服务。未切换到系统音色。") from exc
                raise
        return dict(wav=base64.b64encode(wav).decode(), text=text, voice=service.used_voice,
                    dropped=service.style_dropped)


def simulate(base, billing, attrs, directory, *, prompt=None):
    from wechat_agent.gateway.http_server import build_runtime
    persona = attrs["persona"]
    text = attrs["text"].strip()
    group = attrs.get("group") is True
    with TemporaryDirectory(dir=directory, prefix="simulation-") as tmp:
        cfg = replace(base, data_dir=Path(tmp), default_persona=persona, trace_enabled=False,
                      voice_bindings_dir=binding_dir(base), voice_chances=None, auto_url_async=False,
                      admin_user_id="simulation" if attrs.get("admin") is True else "", burst_quiet_s=0)
        if prompt:
            home = Path(tmp) / "persona_prompts"
            home.mkdir()
            scene = "group" if group else "dm"
            (home / f"{persona}.{scene}.txt").write_text(prompt, encoding="utf-8")
        with closing(Database(cfg.db_path)) as db:
            rt = build_runtime(cfg, db)
            # Only metering uses the real DB. Commands, memory, scheduling and outbound
            # delivery live in the temporary database until this request finishes.
            rt.billing.db = billing.db
            rt.billing.limits = billing.limits
            rt.billing.notify = None
            rt.billing.default = persona
            eid = uuid.uuid4().hex
            try:
                cid = "simulation@chatroom" if group else "simulation"
                if group:
                    rt.set_group_enabled(cid, True, display_name="模拟群")
                result = rt.handle_event(InboundEvent(eid, cid, group, "simulation", "体验者", text, mentioned=group))
                packets = [rt.poll_next_outbound(0) for _ in result.outbound_ids]
                wav = ""
                for packet in packets:
                    if packet and packet["kind"] == "voice":
                        path = cfg.media_dir / json.loads(packet["mediaFile"])[0]
                        wav = base64.b64encode(path.read_bytes()).decode()
                with billing.db.read() as c:
                    cost = c.execute("SELECT coalesce(sum(nano),0) FROM api_usage WHERE event_id=?", (eid,)).fetchone()[0]
                return dict(text=result.reply_text or result.reason or "本轮未回复", wav=wav, cost=cost/YUAN,
                            items=[dict(kind=p["kind"], text=p["text"]) for p in packets if p],
                            voice=load_profile(cfg, persona).voice if wav else "")
            finally:
                rt.drain()
                if rt.planner_provider is not rt.provider:
                    rt.planner_provider.close()
                rt.provider.close()
