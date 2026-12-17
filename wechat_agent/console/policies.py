"""Project the existing chat commands into explicit administrator operations."""
from __future__ import annotations

import hashlib
import json
import math
import re

from wechat_agent.core.tools import ToolContext, get_disabled_tools
from wechat_agent.core.voice import state
from wechat_agent.features import FEATURE_ALIASES
from wechat_agent.memory.context import list_available_personas
from wechat_agent.memory.service import ScopedMemory
from wechat_agent.tools.permissions import CAPABILITY_LABELS
from wechat_agent.types import Actor, Scope

from .diagnostics import known
from .server import Conflict, PublicError

VOICE = {"input": "接收", "output": "回复", "all": "全量转写"}
FLAGS = {"auto_url_summary": "group_auto_url", "chime_enabled": "group_chime",
         "free_reply": "group_free_reply", "proactive_enabled": "group_proactive"}
LIMITS = {"reminder_user_limit": 3, "reminder_group_limit": 15, "auto_memory_user_limit": 8,
          "cooldown_s": -1, "hourly_cap": -1}


def version(view):
    digest = hashlib.sha256(json.dumps(view, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:24]
    return dict(view, revision=digest)


def check_version(view, args):
    if args.get("revision") != view["revision"]:
        raise Conflict("配置已发生变化，请重新加载后再修改")


def _scope(c, key, *, group=False):
    r = known(c, key, group=group)
    return Scope(r["scope_type"], key, r["conversation_id"], r["context_version"], r["display_name"])


def _execute(rt, scope, name, args=None, raw=""):
    # Only the constants used below can reach this boundary. Never accept a
    # tool name, caller identity, command line or result destination from HTTP.
    actor = Actor("user", "online_console", "线上控制台", is_admin=True)
    spec = rt.registry.get(name)
    if (not spec or spec.expose_to_llm or not rt.registry.check_authorized(
            spec, scope=scope, actor=actor, source="command", db=rt.db, args=args or {})[0]):
        raise PublicError("此会话不支持该设置")
    ctx = ToolContext(scope, actor, ScopedMemory(rt.db, scope), rt.db, rt.registry,
                      "command", rt.config, raw_args=raw, runtime=rt)
    result = spec.handler(ctx, args or {})
    if not result.ok:
        raise PublicError("未能应用设置，请检查时间、数值范围和群内权限")
    return result


def _features(rt):
    labels = {}
    for alias, name in FEATURE_ALIASES.items():
        if rt.registry.get(name):
            labels.setdefault(name, alias)
    return labels


def _view(rt, c, scope):
    key = scope.scope_id
    row = known(c, key)
    group = scope.scope_type == "group"
    values = rt._group_settings(key) if group else {}
    flags = {name:bool(values.get(name)) for name in FLAGS}
    limits = {k:values.get(k, v) for k, v in LIMITS.items()}
    for k, default in (("cooldown_s", rt.config.group_cooldown_s), ("hourly_cap", rt.config.group_hourly_cap)):
        if limits[k] < 0:
            limits[k] = default
    raw = {k:state(rt.db, f"voice:{key}:{k}") for k in VOICE if k != "all" or group}
    voice = {k:bool(v) if v is not None else bool(k != "all" or rt.config.voice_group_all) for k,v in raw.items()}
    disabled = get_disabled_tools(rt.db, scope)
    return version(dict(scope=key, enabled=bool(row["enabled"]), persona=row["persona"] or rt.config.default_persona,
                        group=dict(**flags, **limits, digest_time=values.get("digest_time", "")) if group else {},
                        voice=voice, voiceDefault=[k for k,v in raw.items() if v is None],
                        voiceActive={k:rt.speech.enabled(key, k) for k in raw},
                        features={k:dict(label=v, enabled=k not in disabled)
                                  for k,v in _features(rt).items()} if group else {}))


def _bool(value):
    if type(value) is not bool:
        raise PublicError("请选择开启或关闭")
    return value


def _apply(rt, scope, current, key, value):
    if key == "persona":
        if not isinstance(value, str) or value not in list_available_personas(rt.config.personas_dir):
            raise PublicError("请选择已安装的人设")
        _execute(rt, scope, "persona", raw=value)
    elif key in current["voice"]:
        _execute(rt, scope, "voice_policy", raw=VOICE[key] + (" 开" if _bool(value) else " 关"))
    elif scope.scope_type != "group":
        raise PublicError("只有群聊可以使用该设置")
    elif key == "enabled":
        _execute(rt, scope, "enable_group" if _bool(value) else "disable_group")
    elif key in FLAGS:
        _execute(rt, scope, FLAGS[key], dict(enabled=_bool(value)))
    elif key in LIMITS:
        valid = type(value) is int or (key == "cooldown_s" and type(value) is float and math.isfinite(value))
        if not valid or not 0 <= value <= 10000:
            raise PublicError("请输入有效的策略数值")
        _execute(rt, scope, "update_group_policy", {key:value})
    elif key == "digest_time" and isinstance(value, str) and (not value or re.fullmatch(r"[0-9]{2}:[0-9]{2}", value)):
        _execute(rt, scope, "group_digest", dict(time_spec=value or "off"))
    elif key == "features" and isinstance(value, dict) and value and value.keys() <= current["features"].keys():
        for name, enabled in value.items():
            _execute(rt, scope, "toggle_group_feature",
                     dict(feature=current["features"][name]["label"], enabled=_bool(enabled)))
    else:
        raise PublicError("不支持的会话设置")


def room(rt, args):
    with (rt.db.transaction() if "changes" in args else rt.db.read()) as c:
        scope = _scope(c, args.get("scope"))
        current = _view(rt, c, scope)
        if args.keys() == {"scope"}:
            return current
        changes = args.get("changes")
        if not changes or not isinstance(changes, dict) or args.keys() != {"scope", "revision", "changes"}:
            raise PublicError("请提交有效的会话设置")
        check_version(current, args)
        for key, value in changes.items():
            _apply(rt, scope, current, key, value)
        return _view(rt, c, scope)


def _permissions(rt, c, scope):
    members = dict(c.execute("SELECT user_id,display_name FROM known_members WHERE scope_id=? "
                             "ORDER BY display_name,user_id", (scope.scope_id,)))
    grants = [dict(user=r[0], capability=r[1]) for r in c.execute(
        "SELECT user_id,capability FROM member_grants WHERE scope_id=? ORDER BY user_id,capability", (scope.scope_id,))]
    caps = dict(CAPABILITY_LABELS)
    caps.update({"tool:" + k:v for k,v in _features(rt).items()})
    return version(dict(scope=scope.scope_id, members=members, grants=grants, caps=caps))


def permissions(rt, action, args):
    with (rt.db.transaction() if action == "grant" else rt.db.read()) as c:
        scope = _scope(c, args.get("scope"), group=True)
        view = _permissions(rt, c, scope)
        if action == "permissions":
            return view
        check_version(view, args)
        user, cap = args.get("user"), args.get("capability")
        if (args.keys() != {"scope", "revision", "user", "capability", "grant"}
                or not isinstance(user, str) or user not in view["members"] or user != user.strip().lstrip("@")
                or not isinstance(cap, str) or cap not in view["caps"]):
            raise PublicError("成员或权限不属于当前群聊")
        grant = _bool(args["grant"])
        _execute(rt, scope, "grant_permission" if grant else "revoke_permission", dict(target=user, capability=cap))
        updated = _permissions(rt, c, scope)
        if (dict(user=user, capability=cap) in updated["grants"]) != grant:
            raise PublicError("权限未生效")
        return updated
