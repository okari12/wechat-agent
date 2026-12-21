"""Conservatively carry old feature denials into coarser V3 skill switches."""

import json

from wechat_agent.features import canonical

from ..contracts import Rejected, encode
from ..host.actions import Registry
from ..policy import features, quota
from ..policy.budget import Budget
from ..scheduling import policy as schedule_policy

SWITCHES = {
    "reminder": ("schedules",),
    "send_sticker": ("stickers",),
    "memory": ("memory", "group_notes"),
    "daily_fortune": ("fortune",),
    "web_search": ("search",),
    "read_url": ("shares", "share_media"),
    "inspect_media": ("vision", "image_history", "voice_input"),
    "search_history": ("archive", "group_insights"),
    "group_wordcloud": ("archive",),
    "group_summary": ("group_insights",),
    "group_stats": ("archive",),
    "member_profile": ("archive",),
    "save_quote": ("quotes",),
    "random_quote": ("quotes",),
    "turtle_soup": (),
}


def transfer(t):
    row = t.source.execute("SELECT * FROM group_settings WHERE scope_id=?", (t.old,)).fetchone()
    if not row and t.scope.kind == "dm":
        return True
    if row and (row["conversation_id"] != t.scope.peer or t.scope.kind != "group"):
        raise Rejected("invalid_binding")
    limits = {
        "per_member": row["reminder_user_limit"] if row else 3,
        "per_scope": row["reminder_group_limit"] if row else 15,
        "min_interval": 15,
    }
    try:
        budget = Budget()
        cfg = quota.limits(t.db, t.s, budget)
        cfg["personal_facts"] = row["auto_memory_user_limit"] if row else 8
        quota.configure(t.db, t.s, budget, **cfg)
        schedule_policy.configure(t.db, t.s, **limits)
        if not row:
            return True
        raw = json.loads(row["disabled_tools_json"])
        if type(raw) is not list or not all(isinstance(k, str) and canonical(k) in SWITCHES for k in raw):
            raise Rejected("invalid_settings")
        disabled = {name for k in raw for name in SWITCHES[canonical(k)]}
    except (ValueError, RecursionError):
        t.note("group_settings", t.old, row, outcome="held:invalid_settings")
        return False
    catalog = Registry().handlers
    for name in sorted(disabled):
        features.configure(t.db, t.s, catalog, name, False)
    t.note("group_settings", t.old, row, t.s)
    if row["digest_time"]:
        # V2 only recorded the group, not the responsible member or the authority to republish.
        t.note("group_digest", t.old, row, encode([row["digest_time"], row["digest_last_date"]]), "held:missing_owner")
    if any(row[key] for key in ("chime_enabled", "auto_url_summary", "free_reply", "proactive_enabled")):
        t.note("automation_settings", t.old, row, outcome="held:requires_opt_in")
    return True
