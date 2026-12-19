"""Single static ToolRegistry driving slash commands, RBAC, /help, and LLM read-only tools.

Design invariants:
1. One `ToolSpec` defines aliases, allowed scope types, admin requirement, help text,
   whether the LLM may call it (`expose_to_llm`), and its handler.
2. LLM tool schemas NEVER include `scope_id`, `is_admin`, or reply target — those are
   injected strictly through `ToolContext(scope, actor, memory, db)`.
3. Authorization is enforced in ONE place (`check_authorized`) for BOTH slash commands
   and LLM tool calls; an admin speaking in a group does NOT authorize the LLM to invoke
   admin-only tools unless explicitly allowed.
"""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, replace
from typing import Any, Callable, Literal

from wechat_agent.config import AgentConfig
from wechat_agent.core.skills import SkillCatalog
from wechat_agent.features import blocked, disabled_features, schema_for
from wechat_agent.observability import timed
from wechat_agent.memory.context import ContextSection
from wechat_agent.memory.service import ScopedMemory
from wechat_agent.providers.base import LLMProvider
from wechat_agent.storage.db import Database
from wechat_agent.types import Actor, OutboundItem, Scope, ScopeType, ToolResult

CommandLifecycle = Literal["side_channel", "agent_turn"]


@dataclass
class ToolContext:
    scope: Scope
    actor: Actor
    memory: ScopedMemory
    db: Database
    registry: "ToolRegistry"
    source: Literal["command", "llm"]
    config: AgentConfig | None = None
    provider: LLMProvider | None = None
    event_id: str = ""
    raw_args: str = ""
    # Absolute `time.monotonic()` turn deadline (0 = unset) so expensive tools can bound work.
    deadline_monotonic: float = 0.0
    # Optional SessionRuntime injection for admin control-plane handlers that must reuse
    # the canonical runtime diagnosis/status paths instead of duplicating them.
    runtime: Any | None = None
    # LLM tool-call id (for precise per-command history reconciliation).
    tool_call_id: str = ""
    # When the runtime owns delivery, reserve media only in the enqueue transaction.
    pending_media: tuple[OutboundItem, ...] | None = None
    skills: SkillCatalog | None = None
    peer_allowed: Callable[[str], bool] | None = None


ToolHandler = Callable[[ToolContext, dict[str, Any]], ToolResult]
ArgParser = Callable[[str], dict[str, Any]]


@dataclass(frozen=True)
class ToolSpec:
    name: str
    handler: ToolHandler
    commands: tuple[str, ...] = ()
    scopes: tuple[ScopeType, ...] = ("dm", "group")
    # `admin_only=True`: requires super-admin (`actor.is_admin`), NEVER delegatable.
    admin_only: bool = False
    # `required_capability`: if set (and `admin_only=False`), allowed for super-admin OR
    # a group member explicitly granted this capability in the current scope.
    required_capability: str = ""
    # Whether this tool can be called natively by the LLM when the actor is authorized.
    expose_to_llm: bool = False
    # Skill-mounted tool: omitted from base LLM schema unless explicitly mounted by an active skill.
    skill_scoped: bool = False
    # Explicitly permit LLM invocation even for `admin_only` tools (ONLY when `actor.is_admin=True`).
    allow_llm_for_admin: bool = False
    expensive: bool = False
    lifecycle: CommandLifecycle = "side_channel"
    help_group: str = "常用"
    help_usage: str = ""
    help_desc: str = ""
    description: str = ""
    parameters_schema: dict[str, Any] | None = None
    arg_parser: ArgParser | None = None
    # Optional, read-only continuity for a stateful skill in the current conversation.
    active_context: Callable[[Database, str], ContextSection | None] | None = None
    # Manual commands restricted to the admin unless this room opted in.
    group_opt_in: bool = False


def member_access(db: Database | None, scope: Scope, actor: Actor, permission: str) -> bool:
    if db is None or scope.scope_type != "group" or actor.kind != "user" or not actor.user_id:
        return False
    with db.read() as conn:
        return conn.execute(
            "SELECT 1 FROM group_member_access a JOIN scopes s USING(scope_id) "
            "WHERE a.scope_id=? AND a.permission=? AND s.scope_type='group' "
            "AND s.conversation_id=? AND s.enabled=1",
            (scope.scope_id, permission, scope.conversation_id),
        ).fetchone() is not None


def get_disabled_tools(db: Database | None, scope: Scope) -> set[str]:
    if db is None or scope.scope_type != "group":
        return set()
    with db.read() as conn:
        row = conn.execute(
            "SELECT disabled_tools_json FROM group_settings WHERE scope_id = ?",
            (scope.scope_id,),
        ).fetchone()
    return disabled_features(row[0]) if row else set()


# These tools only mutate scoped SQLite data. Hold the write lock through
# reauthorization and mutation, never across a provider, download or subprocess.
_ATOMIC_TOOLS = frozenset({
    "add_reminder", "delete_reminder", "reminder", "memory", "save_self_preference", "remember",
    "remember_group", "remember_member", "forget", "save_quote", "delete_quote", "toggle_group_feature", "persona",
})


def fresh_actor(db, scope, actor, *, require_scope):
    """A standalone loop may have a caller-supplied Scope with no persisted session."""
    if scope.scope_type != "group":
        return actor
    with db.read() as conn:
        rows = conn.execute(
            "SELECT g.capability,s.enabled,s.conversation_id FROM scopes s LEFT JOIN member_grants g "
            "ON s.scope_id=g.scope_id AND g.user_id=? "
            "WHERE s.scope_id=?",
            (actor.user_id, scope.scope_id),
        ).fetchall()
    if not rows:
        return None if require_scope else actor
    if not rows[0]["enabled"] or rows[0]["conversation_id"] != scope.conversation_id:
        return None
    if actor.kind != "user" or actor.is_admin:
        return actor
    return replace(actor, capabilities=frozenset(r[0] for r in rows if r[0]))


class ToolRegistry:
    """Static registry for all deterministic commands and LLM-callable tools."""

    def __init__(self) -> None:
        self._by_name: dict[str, ToolSpec] = {}
        self._by_cmd: dict[str, ToolSpec] = {}
        self._order: list[ToolSpec] = []

    def register(self, spec: ToolSpec) -> None:
        if spec.name in self._by_name:
            raise ValueError(f"Duplicate tool name: {spec.name}")
        for cmd in spec.commands:
            key = cmd.strip().lower()
            if key in self._by_cmd:
                raise ValueError(f"Duplicate command alias: {cmd}")
            self._by_cmd[key] = spec
        self._by_name[spec.name] = spec
        self._order.append(spec)

    def get(self, name: str) -> ToolSpec | None:
        return self._by_name.get(name)

    def all_specs(self) -> tuple[ToolSpec, ...]:
        return tuple(self._order)

    def match_command(self, text: str) -> tuple[ToolSpec, str] | None:
        """Match a leading `/command` token and return `(spec, raw_args)`."""
        s = text.strip()
        if not s.startswith("/"):
            return None
        parts = s.split(None, 1)
        head = parts[0].lower()
        rest = parts[1].strip() if len(parts) > 1 else ""
        spec = self._by_cmd.get(head)
        if spec is None:
            return None
        return spec, rest

    def check_authorized(
        self,
        spec: ToolSpec,
        *,
        scope: Scope,
        actor: Actor,
        source: Literal["command", "llm"],
        db: Database | None = None,
        mounted_tools: frozenset[str] = frozenset(),
        args: dict[str, Any] | None = None,
        disabled: set[str] | None = None,
    ) -> tuple[bool, str]:
        if scope.scope_type not in spec.scopes:
            return False, "该功能不支持在当前会话类型中使用。"

        # Check per-group disabled feature toggles (unless super-admin or explicitly granted `tool:<name>`)
        if scope.scope_type == "group" and not actor.is_admin:
            if disabled is None:
                disabled = get_disabled_tools(db, scope)
            if blocked(spec.name, actor, disabled, args):
                return False, "本群已关闭该功能。"

        if spec.admin_only:
            if not actor.is_admin:
                return False, "该功能仅超级管理员可用。"
            if source == "llm" and not (spec.expose_to_llm and spec.allow_llm_for_admin):
                return False, f"管理员功能 {spec.name} 不允许模型自主调用，请使用显式指令。"
            return True, ""

        if spec.group_opt_in:
            if source != "command":
                return False, "请使用显式指令。"
            if not actor.is_admin and not member_access(db, scope, actor, spec.name):
                return False, "本群未开放该功能，仅超级管理员可用。" if scope.scope_type == "group" else "该功能仅超级管理员可用。"

        if spec.required_capability and not actor.has_capability(spec.required_capability):
            return False, f"该功能需要「{spec.required_capability}」权限或管理员身份。"

        if source == "llm":
            if not spec.expose_to_llm:
                return False, f"工具 {spec.name} 未对模型开放自主调用。"
            if spec.skill_scoped and spec.name not in mounted_tools:
                return False, f"技能工具 {spec.name} 当前未激活。"

        return True, ""

    @contextmanager
    def execution(self, spec, *, scope, actor, source, db, args, mounted_tools=frozenset(), require_scope=True):
        """An initial list is a display snapshot. Refresh at the side-effect boundary."""
        with db.transaction() if spec.name in _ATOMIC_TOOLS else nullcontext():
            current = fresh_actor(db, scope, actor, require_scope=require_scope)
            if current is None:
                yield None, "本群已停用。"
                return
            ok, reason = self.check_authorized(spec, scope=scope, actor=current, source=source,
                                               db=db, args=args, mounted_tools=mounted_tools)
            yield current if ok else None, reason

    def active_skill_sections(
        self, *, scope: Scope, actor: Actor, db: Database,
    ) -> dict[str, ContextSection]:
        sections: dict[str, ContextSection] = {}
        for spec in self._order:
            if not spec.skill_scoped or spec.active_context is None:
                continue
            allowed, _ = self.check_authorized(
                spec, scope=scope, actor=actor, source="llm", db=db, mounted_tools=frozenset({spec.name}),
            )
            if allowed:
                section = spec.active_context(db, scope.scope_id)
                if section is not None:
                    sections[spec.name] = section
        return sections

    @timed("policy")
    def llm_tool_schemas(
        self,
        *,
        scope: Scope,
        actor: Actor,
        db: Database | None = None,
        mounted_tools: frozenset[str] = frozenset(),
    ) -> list[dict[str, Any]]:
        """Return OpenAI-format tool definitions visible to the LLM for this `(scope, actor)`."""
        schemas: list[dict[str, Any]] = []
        disabled = get_disabled_tools(db, scope) if not actor.is_admin else set()
        for spec in self._order:
            if not spec.expose_to_llm:
                continue
            ok, _ = self.check_authorized(
                spec,
                scope=scope,
                actor=actor,
                source="llm",
                db=db,
                mounted_tools=mounted_tools,
                disabled=disabled,
            )
            if ok:
                schemas.append(schema_for(spec, actor, disabled))
        return schemas

    def render_help(
        self,
        *,
        scope: Scope,
        actor: Actor,
        db: Database | None = None,
    ) -> str:
        """Render clean Chinese role- and scope-filtered `/help` text."""
        grouped: dict[str, list[str]] = {}
        disabled = get_disabled_tools(db, scope) if not actor.is_admin else set()
        for spec in self._order:
            if not spec.commands:
                continue
            ok, _ = self.check_authorized(spec, scope=scope, actor=actor, source="command", db=db,
                                          disabled=disabled)
            if not ok:
                continue
            usage = spec.help_usage or spec.commands[0]
            desc = spec.help_desc or spec.description
            line = f"• {usage}" + (f" — {desc}" if desc else "")
            grouped.setdefault(spec.help_group, []).append(line)

        if not grouped:
            return "当前会话暂无可用命令。"

        if actor.is_admin:
            role_label = "超级管理员"
        elif actor.capabilities:
            role_label = "已授权群友"
        else:
            role_label = "群友"
        scene_label = "私聊" if scope.scope_type == "dm" else "群聊"
        tip = "💡 可直接说出需求，下面的快捷指令也可以单独使用。"
        blocks = [f"📖 功能菜单（{scene_label} · {role_label}）\n{tip}"]
        for group_name, lines in grouped.items():
            blocks.append(f"\n【{group_name}】\n" + "\n".join(lines))
        return "\n".join(blocks)
