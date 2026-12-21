"""Joint prompt and action budgets independent of a provider's tokenizer."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from ..contracts import Rejected, encode
from .metering import Rates


def conservative(instructions, payload):
    # One unit per UTF-8 byte plus a small allowance for the provider's envelope.
    return len(instructions.encode("utf-8")) + len(payload.encode("utf-8")) + 128


@dataclass(frozen=True)
class Budget:
    window: int = 65536
    reserve: int = 4096
    per_turn: int = 160_000
    estimate: Callable = conservative
    rates: Rates = field(default_factory=Rates)
    heavy_ms: int = 300_000

    def __post_init__(self):
        if type(self.heavy_ms) is not int or not 0 < self.heavy_ms <= 86_400_000:
            raise ValueError("invalid_budget")
        if (any(type(v) is not int or not 0 < v <= 10_000_000 for v in (self.window, self.reserve, self.per_turn))
                or self.reserve >= self.window or not callable(self.estimate) or not isinstance(self.rates, Rates)):
            raise ValueError("invalid_budget")

    def fit(self, stage, instructions, context, *, image_count=0):
        data = context
        if stage == "answer":
            data = dict(context)
            for key in ("nearby", "turns", "preferences", "group_notes"):
                if key in context:
                    data[key] = list(context[key])
        while True:
            payload = encode(data)
            units = self.estimate(instructions, payload)
            if type(units) is not int or units <= 0:
                raise Rejected("input_budget")
            # Images are normalized to at most 1536 px on either axis, one frame each.
            units += 4096 * image_count
            if len(payload) + len(instructions) <= 20_000 and units + self.reserve <= self.window:
                return payload, units
            if stage == "answer":
                if data.get("nearby"):
                    data["nearby"].pop(0)
                    continue
                if data.get("turns"):
                    data["turns"].pop(0)
                    continue
                if data.get("group_notes"):
                    data["group_notes"].pop()
                    continue
                if data.get("preferences"):
                    data["preferences"].pop()
                    continue
            raise Rejected("input_budget")

    def exchange(self, instructions, messages, tools):
        """Count the whole wire conversation, tool schemas and opaque continuation on every call."""
        rows, images = [], 0
        for message in messages:
            content = message.get("content")
            if isinstance(content, list):
                texts = [p for p in content if p["type"] != "image_url"]
                images += len(content) - len(texts)
                message = dict(message, content=texts)
            rows.append(message)
        raw = encode({"messages": rows, "tools": tools})
        units = self.estimate(instructions, raw)
        if (type(units) is not int or units <= 0 or len(raw) > 200_000 or images > 9
                or units + images * 4096 + self.reserve > self.window):
            raise Rejected("input_budget")
        return units + images * 4096

    def charge(self, db, s, run, units, *, limit):
        limit = min(self.per_turn, limit)
        amount = units + self.reserve
        if amount > limit or not db.execute(
            "INSERT INTO run_budget VALUES(?,?,?) ON CONFLICT(s,run) DO UPDATE "
            "SET reserved=reserved+excluded.reserved WHERE reserved+excluded.reserved<=?",
            (s, run, amount, limit),
        ).rowcount:
            raise Rejected("turn_budget")
