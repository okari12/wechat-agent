"""Prepare a model turn from the authorized actor, scoped media and enabled skills."""
from __future__ import annotations

from dataclasses import dataclass, replace

from wechat_agent.core import voice_delivery
from wechat_agent.core.hooks import observe
from wechat_agent.core.links import extract_urls
from wechat_agent.core.loop import LoopResult
from wechat_agent.core.skills import SkillCatalog
from wechat_agent.core.turn import TurnWork
from wechat_agent.features import lesson_tools
from wechat_agent.memory.context import PersonaSource
from wechat_agent.memory.hot_context import build_hot_memory_section
from wechat_agent.tools import share_policy
from wechat_agent.types import InboundEvent, OutboundItem


@dataclass(frozen=True)
class GeneratedReply:
    result: LoopResult
    voice: voice_delivery.VoicePlan
    lessons: tuple[str, ...]

    def duplicate(self, rt, scope, event, rendered: LoopResult) -> bool:
        if (scope.scope_type != "group" or self.voice.requested or not rendered.final_text
                or any(item.kind != "text" for item in rendered.outbound_items)):
            return False
        if rendered.final_text == share_policy.SKIP:
            read = next((t for t in reversed(rendered.tool_traces) if t.executed and t.tool_name == "read_url"), None)
            url = str(read.arguments.get("url") or "").strip() if read else ""
            return rt.link_jobs.repeated_notice(scope, event, url=url)
        return rendered.tool_calls_executed == 0 and rt._is_duplicate_outbound(scope.scope_id, rendered.final_text)


def model_event(work: TurnWork, source: InboundEvent, *, media, mentioned, reference,
                forwarded) -> InboundEvent:
    """Expose only the normalized user input and media resolved for this scope."""
    attachments = list(media)
    if reference and not any(item.local_path == reference.local_path for item in attachments):
        attachments.append(reference)
    attachments.extend(item for item in forwarded.images if item not in attachments)
    return InboundEvent(
        event_id=source.event_id, conversation_id=source.conversation_id, is_group=source.is_group,
        sender_id=source.sender_id, sender_name=source.sender_name, text=work.text,
        mentioned=mentioned, group_name=source.group_name, media=tuple(attachments),
        timestamp=source.timestamp, mentioned_user_ids=source.mentioned_user_ids,
        sender_aliases=source.sender_aliases,
    )


def _skipped_share(result=None):
    # Keep the inbound archive intact. Do not feed drafts or untrusted material back into chat history.
    messages = ({"role": "user", "content": "[分享链接]"}, {"role": "assistant", "content": share_policy.SKIP})
    items = (OutboundItem(kind="text", text=share_policy.SKIP),)
    if result is None:
        result = LoopResult(share_policy.SKIP, items, messages, 0, 0)
    else:
        result = replace(result, final_text=share_policy.SKIP, outbound_items=items, turn_messages=messages)
    return GeneratedReply(result, voice_delivery.VoicePlan(False, False, frozenset(), "", 0), ())


def generate_reply(
    work: TurnWork, event: InboundEvent, *, persona: PersonaSource, memory, history, hint,
    trigger, incoming_voice: bool, forwarded, single_sender: bool,
) -> GeneratedReply:
    rt, scope, actor = work.rt, work.scope, work.actor
    links = extract_urls(event.text) if rt.config.link_review_topics else ()
    if links and rt.link_jobs.excluded(scope.scope_id, event.text, links):
        return _skipped_share()
    allow_tools = trigger not in ("group_repeater", "ambient_bubble")
    active, skills = {}, SkillCatalog()
    if allow_tools:
        active = rt.registry.active_skill_sections(scope=scope, actor=actor, db=rt.db)
        skills = SkillCatalog.read(rt.config.skills_dir, rt.config.optional_skills)
    sections = list(active.values())
    hot = build_hot_memory_section(rt.db, scope.scope_id, actor.user_id, event.text)
    if hot is not None:
        sections.append(hot)
    voice = voice_delivery.plan(
        rt.speech, scope, actor, event.text, incoming_voice, skills.mounted(event.text, tuple(active)),
        permitted=allow_tools and not forwarded.incomplete and single_sender,
    )
    schemas = rt.registry.llm_tool_schemas(
        scope=scope, actor=actor, db=rt.db, mounted_tools=voice.mounted,
    ) if allow_tools else ()
    lessons = rt.lesson_store.select_active_for_turn(
        scope_id=scope.scope_id, allowed_tool_names=set(lesson_tools(schemas)),
    )
    context = rt.context_builder.build_context(
        scope=scope, actor=actor, event=event, persona_name=persona.name, persona_source=persona,
        memory=memory, history=history, active_lessons=lessons, extra_sections=tuple(sections),
        skill_catalog=skills.render(), allow_skip=False, planner_hint=hint,
    )
    guidance = ""
    if links and allow_tools:
        guidance = "\n涉及链接正文时先用 read_url 核实。不要复述或另找途径展开已跳过的分享。"
    if trigger in ("group_repeater", "ambient_bubble"):
        guidance += (
            "\n当前群里没人 @ 你，你是顺嘴插一句的普通群友：只发 1 句平实自然的简短接话（尽量不超过 35 字），"
            "绝不写长文或说教，绝不强行押韵、套娃改字、编谐音烂梗或把群里两条不相关的话题硬缝合成一句话，"
            "也不要用客服式反问去追问细节，让这句话别人不接也能自然落地。"
        )
    observe("progress", rt.progress, event.event_id, "生成回复")
    result = rt.agent_loop.run(
        scope=scope, actor=actor, memory=memory, instructions=context.system_instructions + voice.hint + forwarded.guidance + guidance,
        voice_input=voice.incoming, messages=context.messages, persisted_user_message=context.persisted_user_message,
        event_id=event.event_id, trace_sink=rt._trace_sink, allow_tools=allow_tools,
        initial_schemas=schemas, mounted_tools=voice.mounted, skills=skills,
    )
    rt._record_connection(False)
    if links and (result.final_text == share_policy.SKIP or rt.link_jobs.excluded(scope.scope_id, result.final_text)):
        return _skipped_share(result)
    return GeneratedReply(voice_delivery.explicit_fallback(result, voice, schemas), voice, context.rendered_lesson_refs)
