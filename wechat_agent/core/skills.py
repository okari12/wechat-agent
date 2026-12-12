"""Zero-code Markdown Skill loader (`skills/*.md`).

Adding a new play/workflow requires only dropping a `.md` file with YAML frontmatter into
`skills/`. The Agent sees a compact catalog in `system_instructions` and loads the full SOP
on demand via `read_skill(name)`.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from wechat_agent.memory.context import parse_persona_frontmatter


@dataclass(frozen=True)
class SkillSpec:
    name: str
    description: str
    triggers: tuple[str, ...]
    body: str
    path: Path
    tools: tuple[str, ...] = ()


def _parse_str_tuple(raw: object) -> tuple[str, ...]:
    if isinstance(raw, list):
        return tuple(str(t).strip() for t in raw if str(t).strip())
    if isinstance(raw, str) and raw.strip():
        return (raw.strip(),)
    return ()


def load_skills(skills_dir: Path) -> dict[str, SkillSpec]:
    """Load all `.md` skills from `skills_dir` keyed by canonical skill name."""
    if not skills_dir.is_dir():
        return {}
    specs: dict[str, SkillSpec] = {}
    for p in sorted(skills_dir.glob("*.md")):
        try:
            raw = p.read_text(encoding="utf-8")
        except OSError:
            continue
        meta, body = parse_persona_frontmatter(raw)
        name = str(meta.get("name") or p.stem).strip()
        desc = str(meta.get("description") or "").strip()
        triggers = _parse_str_tuple(meta.get("triggers"))
        tools = _parse_str_tuple(meta.get("tools"))
        if not name or not body:
            continue
        specs[name] = SkillSpec(
            name=name,
            description=desc or f"技能 {name}",
            triggers=triggers,
            body=body,
            path=p,
            tools=tools,
        )
    return specs


def match_triggered_skills(skills_dir: Path, text: str) -> list[SkillSpec]:
    """Return skills whose declared `triggers` match `text` (case-insensitive substring)."""
    s = (text or "").strip().lower()
    if not s:
        return []
    matched: list[SkillSpec] = []
    for spec in load_skills(skills_dir).values():
        if any(t.lower() in s for t in spec.triggers if t):
            matched.append(spec)
    return matched


def collect_mounted_tools(
    skills_dir: Path,
    text: str,
    *,
    extra_tools: tuple[str, ...] = (),
) -> frozenset[str]:
    """Collect skill-scoped tool names activated by user text triggers or runtime state."""
    mounted: set[str] = {t.strip() for t in extra_tools if t and t.strip()}
    for spec in match_triggered_skills(skills_dir, text):
        mounted.update(spec.tools)
    return frozenset(mounted)


def render_skill_catalog(skills_dir: Path, *, max_items: int = 5) -> str:
    """Render a compact one-line-per-skill index (capped to prevent prompt bloat)."""
    specs = load_skills(skills_dir)
    if not specs:
        return ""
    lines = ["【可用技能（按需调用 read_skill 加载详细流程）】"]
    for spec in list(specs.values())[:max_items]:
        lines.append(f"- {spec.name}: {spec.description}")
    return "\n".join(lines)
