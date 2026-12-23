"""Stable feature names shared by persisted policy, menu, commands and tool calls."""
from __future__ import annotations

import json

LEGACY_TOOLS = {
    "save_self_preference": "memory",
    "list_memories": "memory",
    "remember_member": "memory",
    "remember_group": "memory",
    "add_reminder": "reminder",
    "list_reminders": "reminder",
    "delete_reminder": "reminder",
    "url_summary": "read_url",
    "summarize_recent_share": "read_url",
    "list_stickers": "send_sticker",
}

FEATURE_ALIASES: dict[str, str] = {
    "词云": "group_wordcloud",
    "group_wordcloud": "group_wordcloud",
    "总结": "group_summary",
    "群报": "group_summary",
    "group_report": "group_summary",
    "group_summary": "group_summary",
    "榜单": "group_stats",
    "group_stats": "group_stats",
    "画像": "member_profile",
    "member_profile": "member_profile",
    "金句": "random_quote",
    "录金句": "save_quote",
    "save_quote": "save_quote",
    "运势": "daily_fortune",
    "daily_fortune": "daily_fortune",
    "海龟汤": "turtle_soup",
    "turtle_soup": "turtle_soup",
    "摘要": "read_url",
    "网页摘要": "read_url",
    "read_url": "read_url",
    "url_summary": "read_url",
    "搜索": "web_search",
    "联网搜索": "web_search",
    "web_search": "web_search",
    "搜图": "search_images",
    "找图": "search_images",
    "search_images": "search_images",
    "发图": "send_images",
    "send_images": "send_images",
    "浏览器": "browser",
    "browser": "browser",
    "引用": "reply_target",
    "reply_target": "reply_target",
    "自动记忆": "memory",
    "记忆": "memory",
    "memory": "memory",
    "save_self_preference": "memory",
    "提醒": "reminder",
    "reminder": "reminder",
    "add_reminder": "reminder",
    "表情包": "send_sticker",
    "send_sticker": "send_sticker",
}

FEATURE_ALIASES.update(LEGACY_TOOLS)
FEATURE_ALIASES["remember"] = "memory"

# Grant checks on the individual command, membership and ownership still apply.
_MANAGEMENT = {"list_memories", "forget", "list_reminders", "delete_reminder", "list_stickers"}
_READ_ONLY = {
    "reminder": (("list", "delete"), "本群已关闭新增提醒。仅可查看和按权限取消已有提醒。"),
    "memory": (("list",), "本群已关闭写入记忆。仅可查看当前会话可见的记忆。"),
}


def canonical(name):
    return FEATURE_ALIASES.get(name, name)


def disabled_features(raw):
    try:
        values = json.loads(raw or "[]")
        if isinstance(values, list) and all(isinstance(v, str) for v in values):
            return {canonical(name) for name in values}
    except (ValueError, TypeError):
        pass
    # A damaged preferences row must not silently re-enable controlled tools.
    return set(FEATURE_ALIASES.values())


def blocked(name, actor, disabled, args=None):
    feature = canonical(name)
    if name in _MANAGEMENT or feature not in disabled or actor.has_capability("tool:" + feature):
        return False
    if name in _READ_ONLY:
        actions, _ = _READ_ONLY[name]
        return args is not None and str(args.get("action") or "list").strip().lower() not in actions
    return True


def schema_for(spec, actor, disabled):
    parameters = spec.parameters_schema or {"type": "object", "properties": {}, "additionalProperties": False}
    description = spec.description or spec.help_desc or spec.name
    name = spec.name
    if name in _READ_ONLY and blocked(name, actor, disabled, {"action": "write"}):
        actions, description = _READ_ONLY[name]
        fields = parameters["properties"]
        keep = ("target",) if name == "memory" else ("reminder_id",)
        restricted = {key: fields[key] for key in keep if key in fields}
        restricted["action"] = dict(fields["action"], enum=list(actions))
        parameters = dict(parameters, properties=restricted)
    return {"type": "function", "function": {"name": name, "description": description, "parameters": parameters}}


def lesson_tools(schemas):
    """Tool-level lessons may suggest writes, so suppress them on restricted verbs."""
    for schema in schemas:
        fn = schema["function"]
        if fn["name"] in _READ_ONLY:
            actions = fn["parameters"]["properties"]["action"]["enum"]
            if set(actions) <= set(_READ_ONLY[fn["name"]][0]):
                continue
        yield fn["name"]
