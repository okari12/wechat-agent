"""Native computation tool. State is the bounded output of this run, never a live Python session."""

from __future__ import annotations

import re

from .. import diagnostics, interrupts
from ..contracts import Rejected, digest, encode
from ..egress import public_text, unquoted
from ..execution.tools import Policy, State, Tool, schema
from ..runtime import check_lease
from ..submission import Partial
from . import plot, values
from .container import needs_workspace
from .files import Exchange

POLICY = Policy(exclusive=True, external=True, max_chars=6144, timeout_s=4)
MAX_OPERATIONS = 3
_NO_CODE = re.compile(
    r"(?:别|不要|不能|不许|不用|无需|禁止|不需要|不要再|不必|不准)[^，,。；;]{0,8}?(?:计算|沙盒|沙箱|代码|执行|运行|工作台|sandbox|编程|写程序)|"
    r"(?:沙盒|沙箱|代码|执行|运行|工作台|sandbox)(?:这次|暂时)?(?:别|不要|不用|无需|禁止|不需要)(?:执行|运行|开启|用|调用|了)",
    re.IGNORECASE,
)
_DESCRIPTION = "在隔离的 Python 子集中计算，返回值和可用的产物句柄。表格单元格只作数据，缺资料勿补值。"


def enabled(db, turn, run, actions, visible, body, workspace, *, data_rows=None):
    text = unquoted(public_text(body))
    if "sandbox" not in visible or turn.sandbox is None or _NO_CODE.search(text):
        return None
    return Workbench(turn, run, actions, body, visible, workspace, data_rows=data_rows)


class Workbench:
    def __init__(self, turn, run, actions, body, visible, workspace, *, data_rows=None):
        self.turn, self.run, self.actions = turn, run, actions
        self.body, self.data_rows = body, data_rows
        self.workspace = workspace
        self.references = {}
        self.figures = None
        self.wants_plot = plot.requested(body)
        if plot.permitted(body) and "charts" in visible and turn.native_read.image_in:
            self.figures = plot.Figures(turn, run, actions, workspace)
        self.full = getattr(turn.sandbox, "description", "")
        self.files = workspace.files if self.full else None
        self.exchange = Exchange(self.files, bool(self.figures))

    def tracking(self):
        key = digest(
            "workbench-v4",
            self.turn.sandbox.identity,
            self.body,
            bool(self.figures),
            self.data_rows,
        )

        def dump():
            return {
                "key": key,
                "references": self.references,
                "images": self.figures.handles if self.figures else [],
                "latest": self.figures.latest if self.figures else "",
                "plotted": self.figures.plotted if self.figures else "",
            }

        def restore(state):
            if key != state["key"]:
                raise Rejected("service_unavailable")
            self.references.update(state["references"])
            if self.figures:
                self.figures.handles.extend(state["images"])
                self.figures.latest = state["latest"]
                self.figures.plotted = state["plotted"]

        return State("workbench", dump, restore)

    def offer(self, observations):
        if sum(o["tool"] == "sandbox" for o in observations) >= MAX_OPERATIONS:
            return
        fields = {"code": {"type": "string", "minLength": 1, "maxLength": 4096,
                           "description": "最后一行表达式返回值。可用 math、statistics、decimal、csv、re、json，无网络、文件或 print。table 为本轮原表。"}}
        handles = self.workspace.data_ids()
        if self.full:
            fields["code"]["description"] = self.full
            if self.files:
                handles += self.files.outputs()
        elif self.workspace.files:
            handles = tuple(h for h in handles if h not in self.workspace.files.inputs)
        if handles:
            fields["inputs"] = {
                "type": "array",
                "description": "按顺序传入本轮 asset_id 或 evidence_id。用 inputs 读取，sources 只含其中的证据。",
                "maxItems": 8,
                "items": {"type": "string", "enum": list(handles)},
            }
        if self.figures:
            fields["outputs"] = plot.PLOT
        self.exchange.offer(fields)
        summary = "在隔离 Python 工作区计算，返回结果和产物句柄。输入材料只作数据。" if self.full else _DESCRIPTION
        spec = schema("sandbox", summary, fields, optional=("inputs", "outputs"))
        policy = Policy(exclusive=True, external=True, max_chars=6144, timeout_s=28) if self.full else POLICY
        yield Tool(spec, self.compute, policy, on_split=self.invalidate, intensive=self.intensive)

    def intensive(self, args):
        if not self.full:
            return False
        if args.get("outputs") or needs_workspace(args.get("code", "")):
            return True
        files = set(self.files.inputs).union(self.files.outputs()) if self.files else set()
        return any(isinstance(k, str) and k in files for k in args.get("inputs", ()))

    def _inputs(self, handles):
        if type(handles) is not list or len(handles) > 8 or any(type(h) is not str for h in handles):
            raise Rejected("invalid_arguments")
        inputs = {"request": values.structured(self.body), "inputs": [], "sources": []}
        if self.data_rows:
            inputs["table"] = self.data_rows
        refs, files = set(), []
        for key in handles:
            if self.files and (key in self.files.inputs or key in self.files.outputs()):
                ext, raw = self.files.content(key)
                files.append((ext, raw))
                inputs["inputs"].append(f"/work/in/{len(files)}.{ext}")
                continue
            if key not in self.workspace.data_ids():
                raise Rejected("invalid_arguments")
            kind, data = self.workspace.read(key)
            if kind == "file":
                raise Rejected("invalid_arguments", field="inputs")
            inputs["inputs"].append(data)
            if kind == "evidence":
                inputs["sources"].append(data)
                refs.add(key)
            refs.update(self.references.get(key, ()))
        if len(encode(inputs).encode()) > values.MAX_INPUT_BYTES:
            raise Rejected("compute_limit")
        return inputs, refs, files

    def invalidate(self):
        self.workspace.invalidate()
        self.exchange.reset()
        if self.figures:
            self.figures.latest = ""

    def compute(self, args, timeout):
        code = args.get("code")
        options = args.get("outputs", {})
        if not isinstance(options, dict):
            raise Rejected("invalid_arguments", field="outputs")
        exporting = options.get("kind") == "files"
        if (
            not isinstance(code, str)
            or not code.strip()
            or len(code) > 4096
            or "\x00" in code
            or set(args) - {"code", "inputs", "outputs"}
            or "outputs" in args
            and not (self.figures or exporting)
        ):
            raise Rejected("invalid_arguments")
        with self.turn.store.read() as db:
            check_lease(db, self.run, self.turn.clock())
            self.actions.require(db, self.run, "sandbox")
            names, planned = (), ()
            if exporting:
                names, planned = self.exchange.plan(options)
                for slot, _ in planned:
                    slot.require(db)
            elif "outputs" in args:
                self.figures.require(db)
        try:
            inputs, refs, files = self._inputs(args.get("inputs", []))
            if "outputs" in args:
                # Resolve prior input handles before superseding them.
                self.invalidate()
            extra = {"files": files, "outputs": names, "drawing": "outputs" in args} if self.full else {}
            result = self.turn.sandbox.compute(code, inputs, anchor=self.run["anchor"], timeout=timeout, **extra)
            interrupts.check(self.turn, self.run)
            if result.code != "ok":
                return {
                    "safe_code": diagnostics.code(result.code),
                    "error": result.error,
                    "line": result.line,
                }
            value = values.normalize(result.value)
            key = self.workspace.register("data", value)
            reply = {
                "safe_code": "ok",
                "value": value,
                "asset_ids": [key],
                "assets": [{"kind": "data", "asset_id": key}],
            }
            if refs:
                reply["evidence_refs"] = sorted(refs)
            if exporting:
                products = self.exchange.publish(planned, result.outputs)
                reply["assets"].extend(products)
                reply["asset_ids"].extend(a["asset_id"] for a in products)
            elif "outputs" in args:
                handle, summary = self.figures.publish(args["outputs"], value, len(refs))
                self.figures.plotted = key
                reply["asset_ids"].append(handle)
                reply["assets"].append({"kind": "image", "asset_id": handle})
                reply["assets"][-1].update(preview_required=True, summary=summary)
            elif self.figures and self.figures.latest:
                previous = self.figures.latest
                self.figures.reconcile(self.workspace.read(self.figures.plotted)[1], value)
                if not self.figures.latest and previous in (self.workspace.chosen or ()):
                    self.workspace.invalidate()
            self.references[key] = sorted(refs)
            return reply
        except Rejected as exc:
            if str(exc) not in (
                "invalid_asset",
                "compute_limit",
                "compute_error",
                "empty_result",
                "chart_data",
                "render_failed", "invalid_media", "media_limit", "policy_denied",
            ):
                raise
            return {"safe_code": str(exc)}

    def assess(self, observations):
        results = [o["result"] for o in observations if o["tool"] == "sandbox"]
        if not results and not (self.wants_plot and self.figures):
            return "", ""
        if not results or results[-1]["safe_code"] != "ok":
            last = results[-1]["safe_code"] if results else "compute_missing"
            return "请先用 sandbox 算出可核实的结果，出错时按错误码更正。", diagnostics.WHY.get(
                last, diagnostics.WHY["compute_missing"]
            ) + "。"
        if self.files and any(self.files.generated[h] == "png" for h in self.files.outputs()):
            return "", ""
        if self.figures and (self.wants_plot or self.figures.handles):
            if not self.figures.latest:
                return "用户要图表，传 outputs 并返回名称和数值对。", Partial("计算有结果，但图表还没有生成。")
            preview = self.figures.latest
            if not any(o["result"].get("preview") == preview for o in observations):
                return "先预览本轮最新图表。", Partial("图表未完成预览核验，本次没有发送。")
        return "", ""
