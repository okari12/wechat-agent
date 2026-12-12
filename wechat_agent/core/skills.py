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
        raw_triggers = meta.get("triggers")
        if isinstance(raw_triggers, list):
            triggers = tuple(str(t).strip() for t in raw_triggers if str(t).strip())
        elif isinstance(raw_triggers, str) and raw_triggers.strip():
            triggers = (raw_triggers.strip(),)
        else:
            triggers = ()
        if not name or not body:
            continue
        specs[name] = SkillSpec(
            name=name,
            description=desc or f"技能 {name}",
            triggers=triggers,
            body=body,
            path=p,
        )
    return specs


def render_skill_catalog(skills_dir: Path, *, max_items: int = 12) -> str:
    """Render a compact one-line-per-skill index for `system_instructions`."""
    specs = load_skills(skills_dir)
    if not specs:
        return ""
    lines = ["【可用技能库 Skills（需要详细玩法/流程时先调用 read_skill 加载说明书）】"]
    for spec in list(specs.values())[:max_items]:
        lines.append(f"- {spec.name}: {spec.description}")
    return "\n".join(lines)
