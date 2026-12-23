"""Route a group probe through the planner and account for its single decision."""
from __future__ import annotations

import time
from dataclasses import dataclass

from wechat_agent.core.outcome import ProcessOutcome
from wechat_agent.core.planner import PlannerDecision, PlannerTrigger
from wechat_agent.core.preprocess import fold_ambient_messages_for_view
from wechat_agent.core.turn import TurnWork
from wechat_agent.features import disabled_features
from wechat_agent.memory.context import format_member_roster
from wechat_agent.tools.stickers import (
    STICKER_ANTI_REPEAT_WINDOW_S,
    has_persona_stickers,
    resolve_sticker_selection,
    sticker_item,
)

_SWITCH = {"group_repeater": "chime_enabled", "ambient_bubble": "proactive_enabled", "free_reply": "free_reply"}


def revoked(rt, scope_id: str, trigger: PlannerTrigger | None, *, sticker=False) -> str:
    key = _SWITCH.get(trigger)
    if key:
        settings = rt._group_settings(scope_id)
        if not settings.get(key):
            return "proactive_disabled"
        # An unsolicited sticker is the group's action, even when the last speaker is an admin.
        if sticker and "send_sticker" in disabled_features(settings.get("disabled_tools_json")):
            return "sticker_disabled"
    return ""


@dataclass(frozen=True)
class Plan:
    hint: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    outcome: ProcessOutcome | None = None


def _stop(work, reason, decision: PlannerDecision | None = None, *, limited=False):
    work.skip(reason, limited=limited)
    work.rt.heartflow.finish_turn(work.scope.scope_id, replied=False)
    return Plan(outcome=ProcessOutcome(
        accepted=True, ambient_only=not limited, rate_limited=limited, reason=reason,
        input_tokens=decision.input_tokens if decision else 0,
        output_tokens=decision.output_tokens if decision else 0,
    ))


def _publish_sticker(work, event, trigger, persona, selection, decision):
    rt, scope = work.rt, work.scope
    item = sticker_item(selection, scope.scope_id, event.event_id)
    summary = selection.caption or "、".join(selection.emotion_tags) or selection.path.stem
    with rt.db.transaction() as conn:
        if not work.may_publish(conn):
            return Plan(outcome=ProcessOutcome(accepted=False, ambient_only=True, reason="group_disabled_while_queued"))
        reason = revoked(rt, scope.scope_id, trigger, sticker=True)
        if reason:
            return _stop(work, reason, decision)
        ids = rt._enqueue_outbound_in_tx(conn, conversation_id=scope.conversation_id, items=(item,))
        rt._record_bot_silver_in_tx(
            conn, scope=scope, event_id=event.event_id, persona=persona.name, text="",
            outbound_ids=ids, outbound_items=(item,), account_id=event.account_id, media_summary=summary,
        )
        work.publish(conn, ids, trigger)
    return Plan(outcome=ProcessOutcome(
        accepted=True, outbound_ids=tuple(ids), reason="sticker_only",
        input_tokens=decision.input_tokens, output_tokens=decision.output_tokens,
    ))


def plan_reply(
    work: TurnWork, event, *, trigger: PlannerTrigger, memory, history, persona,
    batch_size, batch_span_s, consume, alert,
) -> Plan:
    rt, scope, actor = work.rt, work.scope, work.actor
    if not rt.heartflow.can_probe(scope.scope_id, trigger, actor.user_id):
        return _stop(work, "proactive_cooldown")
    if reason := revoked(rt, scope.scope_id, trigger):
        return _stop(work, reason)
    facts = None
    if rt.heartflow.mode == "soft":
        facts = rt.heartflow.snapshot(scope.scope_id, batch_size=batch_size, batch_span_s=batch_span_s,
                                      sender_id=actor.user_id)
    persona_has_stickers = has_persona_stickers(rt.db, rt.config.stickers_dir, persona.name)
    allow_sticker = persona_has_stickers and not revoked(rt, scope.scope_id, trigger, sticker=True)
    strict_order = trigger != "queued_followup"
    recent = history.load_recent_ambient(
        exclude_event_id=event.event_id,
        before_time=((event.source_time or event.timestamp or None) if strict_order else None),
        strict_before=strict_order,
        limit=40,
    )
    decision = rt.reply_planner.decide(
        scope_id=scope.scope_id, group_name=scope.display_name or scope.conversation_id,
        bot_names=tuple(n for n in (rt._self_nick, *persona.aliases) if n and n.strip()),
        member_roster=format_member_roster(memory), ambient_lines=fold_ambient_messages_for_view(recent, max_output=25),
        speaker_name=actor.display_name, message_text=work.text, trigger=trigger,
        timeout_s=min(15.0, float(rt.config.turn_timeout_s)), facts=facts, allow_sticker=allow_sticker,
    )
    if decision.action == "skip":
        rt._record_connection(decision.connection_failed, event.conversation_id if alert else "")
        reason = "planner_connection_failed" if decision.connection_failed else "planner_skip"
        return _stop(work, reason, decision)

    sticker = decision.action == "sticker_only" and trigger in ("group_repeater", "ambient_bubble")
    if reason := revoked(rt, scope.scope_id, trigger, sticker=sticker):
        return _stop(work, reason, decision)
    selection = None
    if sticker and persona_has_stickers:
        selection = resolve_sticker_selection(
            db=rt.db, stickers_root=rt.config.stickers_dir, persona=persona.name, scope_id=scope.scope_id,
            query=decision.mood or decision.hint or work.text, now=time.time(), window_s=STICKER_ANTI_REPEAT_WINDOW_S,
        )
        if selection is None:
            return _stop(work, "sticker_only_no_match", decision)
    if consume:
        allowed, reason = rt._check_group_rate_limit(scope.scope_id, actor, consume=True)
        if not allowed:
            return _stop(work, reason, decision, limited=True)
    if selection is not None:
        return _publish_sticker(work, event, trigger, persona, selection, decision)
    # Avoid forwarding a planner hint derived from other members to an elevated actor.
    raw_hint = decision.hint or (decision.mood if decision.action == "sticker_only" else "")
    hint = "" if actor.is_admin or actor.capabilities else raw_hint
    return Plan(hint, decision.input_tokens, decision.output_tokens)
