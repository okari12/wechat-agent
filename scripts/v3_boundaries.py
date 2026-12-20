"""Check dependency direction and flag large Python implementations for review."""

from __future__ import annotations

import ast
import re
from importlib.util import resolve_name
from pathlib import Path

PACKAGE = "wechat_agent.v3"
ROOT = Path(__file__).resolve().parents[1] / "wechat_agent" / "v3"
_CORE = {
    "contracts",
    "diagnostics",
    "diagnostic_codes",
    "execution",
    "interrupts",
    "quota",
    "runtime",
    "submission",
}
_SPECS = {
    "web_search",
    "web_fetch",
    "recall",
    "memory",
    "sandbox",
    "attach",
    "schedule",
    "group_report",
    "sticker",
    "voice",
    "create_image",
    "render_card",
    "chart",
}
_SHARED = {"workspace", "egress"}
_PRODUCERS = {"public_tools", "workbench", "recall_tool", "read_assets", "notices", "illustration"}
_TOOL_MODULES = _SHARED | {
    "catalog",
    "task_goals",
    "recall_tool",
    "scene",
    "reminder_time",
}
_COMMIT = re.compile(
    r"\b(?:insert(?: or \w+)? into|update|delete from|replace into)\s+(?:outbox|jobs|facts|commands)\b",
    re.IGNORECASE,
)
_INNER = {"view", "basket", "previews", "operations", "observed", "proposals"}


def imports(node, package):
    if isinstance(node, ast.Import):
        return [n.name for n in node.names]
    if not isinstance(node, ast.ImportFrom):
        return []
    base = resolve_name("." * node.level + (node.module or ""), package)
    return [base + "." + n.name for n in node.names]


def violations(relative, source):
    """A deliberately small direct-import check. Runtime tests cover transitive effects."""
    path = Path(relative)
    module = path.stem
    package = ".".join((PACKAGE, *path.parent.parts))
    core = module in {"read_loop", "submission"} or "execution" in path.parts
    tool = (
        module in _TOOL_MODULES
        or path.as_posix() in {"plugins/media.py", "plugins/reports.py"}
        or module.startswith(("read_", "public_"))
        or bool({"workbench", "notices", "illustration", "activity"} & set(path.parts))
    )
    tree = ast.parse(source, filename=str(path))
    for node in ast.walk(tree):
        for name in imports(node, package):
            if not name.startswith("wechat_agent."):
                continue
            top = name.removeprefix(PACKAGE + ".").split(".")[0]
            if core and top not in _CORE:
                yield node.lineno, f"执行内核不应依赖 {name}。在宿主组装工具或校验器。"
            elif top in _PRODUCERS and (
                module in _SHARED
                or (path.parts[0] == "workbench" and top != "workbench")
                or (module in {"read_assets", "recall_tool", "public_tools"} and top != module)
            ):
                yield node.lineno, f"工具应通过工作区交换材料，不能依赖 {name}。"
            elif tool and top == "delivery":
                yield node.lineno, "工具不能依赖微信投递模块，请提交候选材料。"
        if core and isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value in _SPECS:
            yield node.lineno, f"执行内核不能按 {node.value} 分派业务。"
        if (
            module in {"catalog", "task_goals", "read_context", "read_loop"}
            and isinstance(node, ast.Attribute)
            and node.attr in {"comparison", "bind_sources"}
        ):
            yield node.lineno, "宿主不能在工具之间直接传递内部状态。"
        if module == "runner" and isinstance(node, ast.Attribute) and node.attr in _INNER:
            yield node.lineno, f"Runner 应用提交计划，不能读取循环内部的 {node.attr}。"
        if tool and isinstance(node, ast.Call):
            name = getattr(node.func, "attr", getattr(node.func, "id", None))
            if name in {"commit", "enqueue", "present", "change"}:
                yield node.lineno, "工具禁止直接提交业务写入或投递。"
        if (
            tool
            and isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and _COMMIT.search(node.value)
        ):
            yield node.lineno, "工具不能直接修改已提交的业务数据。"


def audit(root=ROOT):
    for source in sorted(root.rglob("*.py")):
        rel = source.relative_to(root)
        for line, message in violations(rel, source.read_text(encoding="utf-8")):
            yield f"{rel}:{line} {message}"


def review(root=ROOT, threshold=400):
    """Only a review signal. Exclude schema literals and module documentation."""
    for source in sorted(root.rglob("*.py")):
        text = source.read_text(encoding="utf-8")
        counted = {
            n
            for n, line in enumerate(text.splitlines(), 1)
            if line.strip() and not line.strip().startswith("#")
        }
        for node in ast.walk(ast.parse(text)):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and node.end_lineno > node.lineno
            ):
                counted.difference_update(range(node.lineno + 1, node.end_lineno + 1))
        if len(counted) > threshold:
            yield f"{source.relative_to(root)} 有 {len(counted)} 行实现，评审时请检查职责能否分开。"


if __name__ == "__main__":
    problems = list(audit())
    for message in review():
        print("::warning::" + message)
    for problem in problems:
        print(problem)
    raise SystemExit(int(bool(problems)))
