"""Runtime voice choices. A change never overwrites a host-managed D binding."""
from __future__ import annotations

import base64
import io
import json
import re
import time
from uuid import uuid4
import wave

import httpx

from wechat_agent.core.voice_bindings import bound_voice
from wechat_agent.core.voice_profile import load_profile, SYSTEM_VOICES
from wechat_agent.providers.dashscope_voice import DashScopeVoice, VoiceError, normalize_wav
from wechat_agent.providers.tls import client_verify

from .policies import check_version, version
from .roles import _installed
from .server import PublicError

_KEY = "settings:voice_catalog"


def _catalog(c):
    row = c.execute("SELECT value FROM kv_state WHERE key=?", (_KEY,)).fetchone()
    return json.loads(row[0]) if row else {"library": {}, "choices": {}}


def _persist(c, catalog):
    c.execute("INSERT OR REPLACE INTO kv_state(key,value,updated_at) VALUES(?,?,?)",
              (_KEY, json.dumps(catalog, sort_keys=True), time.time()))


def _resolve(catalog, selected):
    if selected == "original":
        return ""
    if isinstance(selected, str) and selected in SYSTEM_VOICES:
        return selected
    if isinstance(selected, str) and selected in catalog["library"]:
        return catalog["library"][selected]["voice"]
    raise PublicError("请先登记此音色")


def _apply(cfg, catalog, key):
    choice = catalog["choices"].get(key)
    profile = dict(cfg.voice_profiles.get(key, {}))
    if choice:
        profile.update(online_voice=_resolve(catalog, choice["selected"]), online_rate=choice["rate"])
    else:
        profile.pop("online_voice", None)
        profile.pop("online_rate", None)
    # Each synthesis reads one complete profile, including in-flight simulations.
    cfg.voice_profiles[key] = profile


def restore(rt):
    with rt.db.read() as c:
        catalog = _catalog(c)
        for key in catalog["choices"]:
            _apply(rt.config, catalog, key)


def _view(cfg, catalog, key):
    profile = load_profile(cfg, key)
    choice = catalog["choices"].get(key)
    labels = {k:v["label"] for k,v in catalog["library"].items()}
    return version(dict(persona=key, library=labels, bound=bool(bound_voice(cfg, key)),
                        locked=profile.locked, rate=profile.rate, overridden=bool(choice),
                        selected=choice["selected"] if choice else "original",
                        system=profile.voice if profile.voice in SYSTEM_VOICES else ""))


def _cloud(rt, *, voice=None, sample=None):
    try:
        with httpx.Client(timeout=60, trust_env=False, verify=client_verify(trust_env=False)) as client:
            api = DashScopeVoice(client, rt.config.dashscope_api_key)
            if sample is not None:
                return api.enroll(sample)
            if api.voice_status(voice) != "OK":
                raise PublicError("音色尚未就绪，请稍后再试")
    except (VoiceError, httpx.HTTPError, KeyError) as exc:
        raise PublicError("百炼未确认此音色，请检查当前账号和语音服务") from exc
    return voice


def _input(args):
    if args.get("authorized") is not True:
        raise PublicError("请确认样本授权")
    try:
        raw = base64.b64decode(args.get("sample", ""), validate=True)
        if not 0 < len(raw) <= 8 * 1024 * 1024:
            raise ValueError()
        wav = normalize_wav(raw)
        with wave.open(io.BytesIO(wav), "rb") as src:
            if src.getsampwidth() != 2 or src.getnchannels() != 1 or src.getframerate() <= 0:
                raise ValueError()
            if not 0 < src.getnframes() / src.getframerate() <= 30:
                raise ValueError()
        return wav
    except (TypeError, ValueError, VoiceError, wave.Error, EOFError) as exc:
        raise PublicError("请使用 30 秒以内、8 MiB 以内的单声道 16 位 WAV") from exc


def _add(rt, action, args):
    label = args.get("name")
    if not isinstance(label, str) or not 1 <= len(label.strip()) <= 60:
        raise PublicError("请填写音色名称")
    if action == "register":
        voice = args.get("id")
        if not isinstance(voice, str) or not re.fullmatch("[a-zA-Z0-9_-]{1,256}", voice):
            raise PublicError("请填写正确的音色编号")
        _cloud(rt, voice=voice)
    else:
        voice = _cloud(rt, sample=_input(args))
    if not isinstance(voice, str) or not re.fullmatch("[a-zA-Z0-9_-]{1,256}", voice):
        raise PublicError("音色注册未完成")
    with rt.db.transaction() as c:
        catalog = _catalog(c)
        for key, item in catalog["library"].items():
            if item["voice"] == voice:
                return dict(key=key)
        key = uuid4().hex
        catalog["library"][key] = dict(voice=voice, label=label.strip())
        _persist(c, catalog)
        return dict(key=key)


def dispatch(rt, action, args):
    if action in ("register", "enroll"):
        return _add(rt, action, args)
    key = args.get("persona")
    if key not in _installed(rt.config):
        raise PublicError("未知人设")
    with rt.db.read() as c:
        catalog = _catalog(c)
        view = _view(rt.config, catalog, key)
    if args.keys() == {"persona"}:
        return view
    check_version(view, args)
    reset = args.keys() == {"persona", "revision", "reset"} and args["reset"] is True
    if not reset:
        rate = args.get("rate")
        if (args.keys() != {"persona", "selected", "rate", "revision"}
                or type(rate) not in (float, int) or not 0.5 <= rate <= 2):
            raise PublicError("请选择音色，语速范围为 0.5 至 2")
        voice = _resolve(catalog, args["selected"])
        if voice and voice not in SYSTEM_VOICES:
            _cloud(rt, voice=voice)
    # The provider probe runs outside the write transaction. Recheck the revision.
    with rt.db.read() as c:
        if c.in_transaction:
            raise PublicError("请单独保存音色")
        with rt.db.transaction():
            catalog = _catalog(c)
            check_version(_view(rt.config, catalog, key), args)
            if reset:
                catalog["choices"].pop(key, None)
            else:
                catalog["choices"][key] = dict(selected=args["selected"], rate=rate)
            _persist(c, catalog)
        _apply(rt.config, catalog, key)
        return _view(rt.config, catalog, key)
