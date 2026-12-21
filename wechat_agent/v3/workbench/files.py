"""Typed data paths inside the guest and authorized output slots on the host."""
from __future__ import annotations

from ..contracts import Rejected
from ..documents import formats
from ..documents.session import MAX_OUTPUTS
from . import plot
from .container import validate_names


class Exchange:
    def __init__(self, files, charts):
        self.files = files
        self.charts = charts
        self.slots = {}
        if files and files.can_send:
            for kind in (("file", "image") if charts else ("file",)):
                needs = ("sandbox", "chart") if kind == "image" else ("sandbox",)
                self.slots[kind] = [files.slot(f"work-{kind}-{i}", *needs) for i in range(MAX_OUTPUTS)]

    def reset(self):
        for slots in self.slots.values():
            for slot in slots:
                slot.reset()

    def offer(self, fields):
        if not self.slots:
            return
        props = dict(plot.PLOT["properties"]) if self.charts else {}
        choices = ["bar", "line", "files"] if self.charts else ["files"]
        allowed = "、".join(formats.MIME) + ("、png、jpg" if self.charts else "")
        props["kind"] = {"type": "string", "enum": choices, "description": "选择产物类型。"}
        props["names"] = {"type": "array", "minItems": 1, "maxItems": MAX_OUTPUTS,
                          "items": {"type": "string", "maxLength": 64},
                          "description": "files 必填。/work/out 下的英文文件名，支持" + allowed + "。"}
        fields["outputs"] = {"type": "object", "required": ["kind"], "additionalProperties": False,
                             "description": "files 返回已验证文件句柄。"
                             + (plot.PLOT["description"] if self.charts else ""), "properties": props}

    def plan(self, options):
        if not self.slots or set(options) != {"kind", "names"}:
            raise Rejected("invalid_arguments", field="outputs")
        names = validate_names(options["names"])
        planned = []
        for i, name in enumerate(names):
            ext = name.split(".")[1]
            kind = "image" if ext in ("jpg", "jpeg", "png") else "file"
            if kind not in self.slots:
                raise Rejected("permission_denied")
            planned.append((self.slots[kind][i], ext))
        return names, planned

    def publish(self, planned, outputs):
        if len(planned) != len(outputs):
            raise Rejected("compute_error")
        checked = [self.files.validate(ext, data) for (_, ext), data in zip(planned, outputs, strict=True)]
        try:
            return [slot.publish(item) for (slot, _), item in zip(planned, checked, strict=True)]
        except Exception:
            self.reset()
            raise
