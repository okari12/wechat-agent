"""Check dependency direction and flag large Python implementations for review."""

from __future__ import annotations

import ast
import re
from graphlib import CycleError, TopologicalSorter
from importlib.util import resolve_name
from pathlib import Path

PACKAGE = "wechat_agent.v3"
ROOT = Path(__file__).resolve().parents[1] / "wechat_agent" / "v3"
_CORE = {
    "contracts", "execution", "activity.diagnostics", "activity.diagnostic_codes",
    "intake.interrupts", "policy.quota", "persistence.runtime",
}
_SPECS = {
    "web_search",
    "browser",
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
_SHARED = {"workspace.session", "workspace.draft", "policy.egress"}
_PRODUCERS = {"web.tools", "workbench", "recollection.recall", "workspace.selection", "notices", "illustration"}
_READING = {"web", "sites", "mcp"}
_TOOL_MODULES = _SHARED | _PRODUCERS | _READING | {
    "host.catalog", "host.task_goals", "context.scene", "context.material", "context.prompt",
    "context.projection", "scheduling.reminder_time", "plugins.media", "plugins.reports",
    "activity", "documents",
}
_COMMIT = re.compile(
    r"\b(?:insert(?: or \w+)? into|update|delete from|replace into)\s+(?:outbox|jobs|facts|commands)\b",
    re.IGNORECASE,
)
_RETIRED = {"shares", "share_media", "reply_claims", "progress", "failures"}
_INNER = {"view", "basket", "previews", "operations", "observed", "proposals"}


def _module(path):
    return ".".join((path.parent if path.stem == "__init__" else path.with_suffix("")).parts)


def _owner(name, boundaries):
    return next((area for area in boundaries if name == area or name.startswith(area + ".")), None)


def _imports(node, package):
    if isinstance(node, ast.Import):
        for item in node.names:
            yield item.name, item.name
    elif isinstance(node, ast.ImportFrom):
        base = resolve_name("." * node.level + (node.module or ""), package)
        for item in node.names:
            yield base, base + "." + item.name


def violations(relative, source, *, graph=None):
    """Check lazy imports too. Only immediate imports participate in startup cycles."""
    path = Path(relative)
    package = ".".join((PACKAGE, *path.parent.parts))
    module = _module(path)
    core = path.parts[0] == "execution"
    producer = _owner(module, _PRODUCERS)
    tool = _owner(module, _TOOL_MODULES)
    reading = _owner(module, _READING)
    if _RETIRED.intersection(module.split(".")):
        yield 1, "已移除的分享、话术或自动通知旁路不能重新注册。"
    tree = ast.parse(source, filename=str(path))
    eager = set(tree.body)
    for node in ast.walk(tree):
        for base, name in _imports(node, package):
            internal = name.startswith(PACKAGE + ".")
            target = name.removeprefix(PACKAGE + ".")
            if internal and graph is not None:
                imported = target if target in graph or base == PACKAGE else base.removeprefix(PACKAGE + ".")
                if imported not in graph:
                    yield node.lineno, f"找不到模块 {imported}。"
                elif node in eager and imported != module:
                    graph[module].add(imported)
            if internal and _RETIRED.intersection(target.split(".")):
                yield node.lineno, "禁止依赖已移除的宿主旁路。"
            elif core and name.startswith(("wechat_agent.", "adapters.")) and not _owner(target, _CORE):
                yield node.lineno, f"执行内核不应依赖 {name}。在宿主组装工具或校验器。"
            elif internal and _owner(target, _PRODUCERS) and (
                module in _SHARED or producer and not _owner(target, {producer})
            ):
                yield node.lineno, f"工具应通过工作区交换材料，不能依赖 {name}。"
            elif tool and (_owner(target, {"delivery"}) or name.startswith("adapters.")):
                yield node.lineno, "工具不能依赖微信投递模块，请提交候选材料。"
        if core and isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value in _SPECS:
            yield node.lineno, f"执行内核不能按 {node.value} 分派业务。"
        if (
            module in {"host.catalog", "host.task_goals", "context.prompt", "execution.loop"}
            and isinstance(node, ast.Attribute)
            and node.attr in {"comparison", "bind_sources"}
        ):
            yield node.lineno, "宿主不能在工具之间直接传递内部状态。"
        if module == "runner" and isinstance(node, ast.Attribute) and node.attr in _INNER:
            yield node.lineno, f"Runner 应用提交计划，不能读取循环内部的 {node.attr}。"
        if isinstance(node, ast.Call):
            target = getattr(node.func, "attr", getattr(node.func, "id", None))
            if reading and target in {"infer", "chat", "review"}:
                yield node.lineno, "取证与媒体层不能独立调用模型做审核或摘要。"
            if tool and target in {"commit", "enqueue", "present", "change"}:
                yield node.lineno, "工具禁止直接提交业务写入或投递。"
        if (
            tool
            and isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and _COMMIT.search(node.value)
        ):
            yield node.lineno, "工具不能直接修改已提交的业务数据。"


def client_imports(source, modules):
    """Validate V3 targets in consumers without importing them or running embedded Python."""
    trees = [ast.parse(source)]
    for node in ast.walk(trees[0]):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and (
            "\n" in node.value and "import " in node.value and PACKAGE in node.value
        ):
            try:
                trees.append(ast.increment_lineno(ast.parse(node.value), node.lineno - 1))
            except SyntaxError:
                continue  # A string fragment, not a complete child program.
    for tree in trees:
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.level:
                continue
            for base, name in _imports(node, ""):
                if name.startswith(PACKAGE + "."):
                    key = (name if base == PACKAGE else base).removeprefix(PACKAGE + ".")
                    if key not in modules:
                        yield node.lineno, f"找不到模块 {key}。"


def clients(root, modules):
    repo = root.parents[1]
    for name in ("adapters/windows_wechat/v3", "evals/v3", "tests/v3", "scripts"):
        for path in sorted((repo / name).glob("v3_*.py" if name == "scripts" else "**/*.py")):
            text = path.read_text(encoding="utf-8")
            if PACKAGE in text:
                for line, message in client_imports(text, modules):
                    yield f"{path.relative_to(repo)}:{line} {message}"


def audit(root=ROOT):
    modules = {_module(p.relative_to(root)): p for p in sorted(root.rglob("*.py"))}
    graph = {name: set() for name in modules}
    if root == ROOT:
        yield from clients(root, modules)
    for path in modules.values():
        rel = path.relative_to(root)
        for line, message in violations(rel, path.read_text(encoding="utf-8"), graph=graph):
            yield f"{rel}:{line} {message}"
    try:
        TopologicalSorter(graph).prepare()
    except CycleError as error:
        yield "启动导入成环 " + " → ".join(reversed(error.args[1]))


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
            "host/task_goals",
            "runner",
            "execution/loop",
            "host/catalog",
            "context/prompt",
            "workspace/selection",
            "workspace/session",
            "policy/egress",
        ],
        "*",
    ),
    "workspace/assets": "_expire_handles",
    "host/actions": "Registry.explain_missing",
    "contracts": "_fields parse",
    "context/conversation": "prompt",
    "delivery/outbox": "_resolve_route _prefix submit",
    "execution/task": "Batch",
    "web/external": "Routes.parallel_key Routes.query_key Routes.options Routes.offer",
    "hosted/contract": "hosted_requested requested_query",
    "scheduling/job_tasks": "unmet",
    "knowledge/transaction": "spec _claim plan",
    "knowledge/view": "bind",
    "intake/participation": "prompt",
    "plugins/media": "voice_requested voice_spec voice_proposal sticker_spec sticker_proposal",
    "plugins/reports": "publication spec output",
    "plugins/schedules": "spec",
    "web/interactive": "offer",
    "web/passages": "bounds slice_reply local offer _read_group",
    "web/reply": "assess",
    "web/tools": " ".join(
        "PublicTools." + name
        for name in ["__init__", "_check", "hints", "run_one", "offer", "identify", "tracking", "initial"]
    ),
    "context/projection": "albums",
    "recollection/recall": "_selection",
    "context/scene": "_token reply_targets project_targets",
    "sites/services": "Sources.web_access",
    "host/skills": "Skill",
    "execution/submission": "Route",
    "workbench/tool": "enabled",
}
# Frozen admission labels, by declaration rather than unstable line number. A new
# pattern is always in regex_total; classify its use during the normal diff review.
_ADMISSION = {
    **dict.fromkeys(
        [
            "activity/view",
            "workspace/derived",
            "intake/events",
            "intake/interrupts",
            "knowledge/purpose",
            "knowledge/signals",
            "plugins/reports",
            "plugins/schedules",
            "knowledge/quotes",
            "workspace/selection",
            "intake/revision",
            "scheduling/receipts",
            "workbench/plot",
            "workbench/sheets",
            "workbench/tool",
        ],
        "*",
    ),
    "policy/egress": "_PRIVATE _NO_EXPORT _NO_NETWORK _NO_SEARCH _INDIRECT _LOCAL_CLAUSE _OFFLINE indirect_order Site",
    "hosted/contract": "hosted_requested requested_query mandate",
    "illustration/mandate": "_PAID",
    "illustration/scene": "_OMIT",
    "notices/source": "Article.matches",
    "context/material": "_NO_IMAGE _PICTURE _RECORD",
    "sites/profiles": "candidate",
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
    result = {"root_files": 0, "files": 0, "lines": 0, "regex_total": 0, "admission": 0, "orchestration": 0}
    for path in root.rglob("*.py"):
        key = path.relative_to(root).with_suffix("").as_posix()
        text = path.read_text(encoding="utf-8")
        tree, size = ast.parse(text), len(text.splitlines())
        declarations = dict(_definitions(tree))
        result["files"] += 1
        result["root_files"] += int(path.parent == root)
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
                or (key, node.func.attr) in {("intake/burst", "match"), ("context/scene", "search")}
                or key == "context/material"
                and len(node.args) >= 2
                and isinstance(node.args[1], ast.Name)
                and node.args[1].id == "request"
            ):
                result["admission"] += 1
    return result


def check(root=ROOT):
    result = metrics(root)
    problems = list(audit(root))
    paths = {p.relative_to(root).with_suffix("").as_posix() for p in root.rglob("*.py")}
    for key in sorted((_ORCHESTRATION.keys() | _ADMISSION.keys()) - paths):
        problems.append(f"统计范围缺少模块 {key}，请同步迁移计数声明。")
    for key, limit in (("root_files", 10), ("admission", 82), ("orchestration", 2104)):
        if result[key] > limit:
            problems.append(f"{key}={result[key]} 超过上限 {limit}。")
    print(" ".join(f"{k}={v}" for k, v in result.items()), f"violations={len(problems)}")
    for message in review(root):
        print("::warning::" + message)
    for problem in problems:
        print(problem)
    return int(bool(problems))


if __name__ == "__main__":
    raise SystemExit(check())
