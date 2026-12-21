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
_RETIRED = {"shares", "share_media", "reply_claims", "progress", "failures"}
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
    if path.parent == Path(".") and module in _RETIRED:
        yield 1, "已移除的分享、话术或自动通知旁路不能重新注册。"
    reading = module.startswith(("public_", "share_")) or path.parts[0] in {"sites", "mcp"}
    tree = ast.parse(source, filename=str(path))
    for node in ast.walk(tree):
        for name in imports(node, package):
            if not name.startswith("wechat_agent."):
                continue
            top = name.removeprefix(PACKAGE + ".").split(".")[0]
            if top in _RETIRED and name.startswith(PACKAGE + "."):
                yield node.lineno, "禁止依赖已移除的宿主旁路。"
            elif core and top not in _CORE:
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
        if reading and isinstance(node, ast.Call):
            target = getattr(node.func, "attr", getattr(node.func, "id", None))
            if target in {"infer", "chat", "review"}:
                yield node.lineno, "取证与媒体层不能独立调用模型做审核或摘要。"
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


# Slice 0 physical ranges. Count a named span including decorators and blank lines;
# add migrated responsibilities even when they move outside the original modules.
_ORCHESTRATION = {
    **dict.fromkeys(
        [
            "task_goals",
            "runner",
            "read_loop",
            "catalog",
            "read_context",
            "read_assets",
            "workspace",
            "egress",
        ],
        "*",
    ),
    "actions": "Registry.explain_missing",
    "contracts": "_fields parse",
    "conversation": "prompt",
    "delivery": "_resolve_route _prefix submit",
    "execution/task": "Batch",
    "external": "Routes.parallel_key Routes.query_key Routes.options Routes.offer",
    "hosted/contract": "hosted_requested requested_query",
    "job_tasks": "unmet",
    "knowledge/transaction": "spec _claim plan",
    "knowledge/view": "bind",
    "participation": "prompt",
    "plugins/media": "voice_requested voice_spec voice_proposal sticker_spec sticker_proposal",
    "plugins/reports": "publication spec output",
    "plugins/schedules": "spec",
    "public_passages": "bounds slice_reply local offer _read_group",
    "public_reply": "assess",
    "public_tools": " ".join(
        "PublicTools." + name
        for name in ["__init__", "_check", "hints", "run_one", "offer", "identify", "tracking", "initial"]
    ),
    "read_projection": "albums",
    "recall_tool": "_selection",
    "scene": "_token reply_targets project_targets",
    "sites/services": "Sources.web_access",
    "skills": "Skill",
    "submission": "Route",
    "workbench/tool": "enabled",
}
# Frozen admission labels, by declaration rather than unstable line number. A new
# pattern is always in regex_total; classify its use during the normal diff review.
_ADMISSION = {
    **dict.fromkeys(
        [
            "activity/view",
            "derived",
            "intake",
            "interrupts",
            "knowledge/purpose",
            "knowledge/signals",
            "plugins/reports",
            "plugins/schedules",
            "quotes",
            "read_assets",
            "revision",
            "schedule_receipts",
            "workbench/plot",
            "workbench/sheets",
            "workbench/tool",
        ],
        "*",
    ),
    "egress": "_PRIVATE _NO_EXPORT _NO_NETWORK _NO_SEARCH _INDIRECT _LOCAL_CLAUSE _OFFLINE indirect_order Site",
    "hosted/contract": "hosted_requested requested_query mandate",
    "illustration/mandate": "_PAID",
    "illustration/scene": "_OMIT",
    "notices/source": "Article.matches",
    "read_material": "_NO_IMAGE _PICTURE _RECORD",
    "sites/profiles": "requested",
    "sites/services": "Sources.plan Sources.web_access Sources.identify excludes_x",
}


def _definitions(tree, prefix=""):
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.ClassDef, ast.AsyncFunctionDef)):
            yield prefix + node.name, node
            if isinstance(node, ast.ClassDef):
                yield from _definitions(node, prefix + node.name + ".")
        elif isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            yield prefix + node.targets[0].id, node


def _ranges(declarations, names, size):
    if names == "*":
        return range(1, size + 1)
    lines = set()
    for key in names.split():
        node = declarations[key]
        first = min(x.lineno for x in [node, *getattr(node, "decorator_list", ())])
        lines.update(range(first, node.end_lineno + 1))
    return lines


def metrics(root=ROOT):
    """Report raw scope, legacy semantic admission sites and physical orchestration lines."""
    result = {"files": 0, "lines": 0, "regex_total": 0, "admission": 0, "orchestration": 0}
    for path in root.rglob("*.py"):
        key = path.relative_to(root).with_suffix("").as_posix()
        text = path.read_text(encoding="utf-8")
        tree, size = ast.parse(text), len(text.splitlines())
        declarations = dict(_definitions(tree))
        result["files"] += 1
        result["lines"] += size
        result["orchestration"] += len(_ranges(declarations, _ORCHESTRATION.get(key, ""), size))
        marked = _ranges(declarations, _ADMISSION.get(key, ""), size)
        for node in ast.walk(tree):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "re"
                and node.func.attr
                in {"compile", "search", "match", "fullmatch", "sub", "findall", "finditer", "split"}
            ):
                continue
            result["regex_total"] += 1
            # Mixed bodies: count request semantics, skip address syntax, durations and output formatting.
            if (
                node.lineno in marked
                or (key, node.func.attr) in {("burst", "match"), ("scene", "search")}
                or key == "read_material"
                and len(node.args) >= 2
                and isinstance(node.args[1], ast.Name)
                and node.args[1].id == "request"
            ):
                result["admission"] += 1
    return result


if __name__ == "__main__":
    import sys

    problems = list(audit())
    if "--metrics" in sys.argv:
        print(" ".join(f"{k}={v}" for k, v in metrics().items()), f"violations={len(problems)}")
    for message in review():
        print("::warning::" + message)
    for problem in problems:
        print(problem)
    raise SystemExit(int(bool(problems)))
