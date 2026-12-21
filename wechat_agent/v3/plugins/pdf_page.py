"""Optional PDF rendering extension. Uses the same local bytes and output protocol as any producer."""
from __future__ import annotations

from importlib.util import find_spec
from pathlib import Path

from ..contracts import Rejected
from ..documents import formats
from ..execution.tools import Policy, Tool, schema


class Page:
    def __init__(self, files):
        self.files = files
        self.output = files.slot("page")

    def offer(self, observations):
        if not self.files.space.turn.native_read.image_in or not find_spec("pypdfium2"):
            return
        handles = [h for h, d in self.files.inputs.items() if d["meta"]["format"] == "pdf"]
        handles.extend(h for h in self.files.outputs() if self.files.generated[h] == "pdf")
        if not handles:
            return
        spec = schema("render_page", "把本轮已授权 PDF 的指定页导出为 PNG，返回待预览的图片句柄。", {
            "asset_id": {"type": "string", "enum": handles, "description": "当前 PDF 文件句柄。"},
            "page": {"type": "integer", "minimum": 1, "description": "原文页号，第一页为 1。"},
        })
        yield Tool(spec, self.invoke, Policy(exclusive=True), bind_choices=True, on_refusal=self.output.reset,
                   intensive=lambda _: True)

    def invoke(self, args, timeout):
        self.output.reset()
        handle, page = args["asset_id"], args["page"]
        ext, raw = self.files.content(handle)
        info = self.files.inputs.get(handle, {}).get("meta") or formats.inspect(ext, raw).info
        if ext != "pdf" or type(page) is not int or not 1 <= page <= info["pages"]:
            raise Rejected("invalid_arguments", field="page")
        if timeout < 2:
            raise Rejected("budget_exhausted")
        image = formats.decode(ext, raw, worker=Path(__file__).with_name("pdf_raster.py"),
                               args=(str(page), str(info["pages"])))
        asset = self.output.publish(self.files.validate("png", image))
        return {"safe_code": "ok", "page": page, "assets": [asset], "asset_ids": [asset["asset_id"]]}
