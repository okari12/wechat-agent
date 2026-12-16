"""Shared templates must remain reusable across per-group personas."""
import ast
from pathlib import Path

from wechat_agent.memory.context import load_persona_meta


def test_no_packaged_character_lines_in_shared_runtime():
    root = Path(__file__).resolve().parents[1]
    names = {alias for role in ("klee", "keqing")
             for alias in load_persona_meta(root / "personas", role)[0]}
    sources = [p for folder in ("wechat_agent", "adapters", "scripts")
               for p in (root / folder).rglob("*.py") if p.name != "eval_group_chat.py"]
    hits = []
    for path in sources:
        tree = ast.parse(path.read_text(encoding="utf-8-sig"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and any(n in node.value for n in names):
                hits.append(f"{path.relative_to(root)}:{node.lineno}")
    for path in (root / "scripts/console").glob("*"):
        if path.suffix in (".js", ".html") and any(n in path.read_text("utf8") for n in names):
            hits.append(str(path.relative_to(root)))
    assert not hits, hits
