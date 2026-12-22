"""Reserve estimated context tokens before each model call. Settle against provider usage."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from ..contracts import Rejected, encode
from .metering import Rates

COMPACT_AT = 8 * 1024
COMPACT_TO = 6 * 1024
SOFT_TOKENS = 80 * 1024
TURN_TOKENS = 96 * 1024
IMAGE_ESTIMATE = 1024
IMAGE_CEILING = 4096


def estimate_tokens(instructions, payload):
    """Local admission estimate, never used as a provider receipt or a price bound."""
    text = instructions + payload
    ascii_count = len(text.encode("ascii", "ignore"))
    return 128 + (ascii_count * 3 + 9) // 10 + len(text) - ascii_count


def _wire(messages, tools):
    rows, images = [], 0
    for message in messages:
        content = message.get("content")
        if isinstance(content, list):
            texts = [p for p in content if p["type"] != "image_url"]
            images += len(content) - len(texts)
            message = dict(message, content=texts)
        rows.append(message)
    return encode({"messages": rows, "tools": tools}), images


@dataclass(frozen=True)
class Budget:
    window: int = 65536
    reserve: int = 4096
    per_turn: int = TURN_TOKENS
    estimate: Callable = estimate_tokens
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
            if (len(payload) + len(instructions) <= 20_000
                    and units + IMAGE_CEILING * image_count + self.reserve <= self.window):
                return payload, units + IMAGE_ESTIMATE * image_count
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

    def size(self, instructions, messages, tools):
        """Estimated size of the wire transcript, including schemas and provider continuations."""
        raw, images = _wire(messages, tools)
        units = self.estimate(instructions, raw)
        if type(units) is not int or units <= 0:
            raise Rejected("input_budget")
        return units + images * IMAGE_ESTIMATE

    def exchange(self, instructions, messages, tools):
        raw, images = _wire(messages, tools)
        units = self.estimate(instructions, raw)
        if (type(units) is not int or units <= 0 or len(raw) > 200_000 or images > 9
                or units + images * IMAGE_CEILING + self.reserve > self.window):
            raise Rejected("input_budget")
        return units + images * IMAGE_ESTIMATE

    def price_bound(self, instructions, messages, tools, units):
        # A custom tokenizer supplies its own bound. Keep the conservative cost reservation
        # independent of the adaptive task ledger, including for cancelled or timed-out calls.
        if not self.rates.model or self.estimate is not estimate_tokens:
            return units
        raw, images = _wire(messages, tools)
        return 128 + len(instructions.encode()) + len(raw.encode()) + images * IMAGE_CEILING

    def charge(self, db, s, run, units, *, limit):
        limit = min(self.per_turn, limit)
        amount = units + self.reserve
        if amount > limit or not db.execute(
            "INSERT INTO run_budget VALUES(?,?,?) ON CONFLICT(s,run) DO UPDATE "
            "SET reserved=reserved+excluded.reserved WHERE reserved+excluded.reserved<=?",
            (s, run, amount, limit),
        ).rowcount:
            raise Rejected("turn_budget")
