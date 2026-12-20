"""Normalize completed Responses items without ever running a tool while streaming."""

from __future__ import annotations

import json
import re

from wechat_agent.types import HostedCall, LLMResponse, ToolCall

from .base import response_usage

HOSTED = {
    "web_search_call": "web_search",
    "image_generation_call": "image_generation",
    "file_search_call": "file_search",
    "code_interpreter_call": "code_interpreter",
}
MAX_ITEMS = 96
MAX_ARGS = 32768


def _unique(entries):
    value = dict(entries)
    if len(value) != len(entries):
        raise ValueError("duplicate_field")
    return value


def _string(x, limit=256):
    if not isinstance(x, str) or not x or len(x) > limit or not x.isprintable() or x.strip() != x:
        raise ValueError("invalid_id")
    return x


def function(call_id, name, raw):
    """A broken argument string has no safe default, even for zero-argument functions."""
    if isinstance(raw, str) and 0 < len(raw) <= MAX_ARGS:
        raw = json.loads(raw, object_pairs_hook=_unique)
    if (
        not isinstance(raw, dict)
        or len(json.dumps(raw, ensure_ascii=False, allow_nan=False).encode()) > MAX_ARGS
        or not re.fullmatch(r"[A-Za-z0-9_-]+", _string(name, 128))
    ):
        raise ValueError("invalid_arguments")
    return ToolCall(_string(call_id), name, raw)


def chat_calls(raw):
    if not isinstance(raw, (tuple, list)) or len(raw) > MAX_ITEMS:
        raise ValueError("invalid_calls")
    calls = {}
    for item in raw:
        if item.get("type", "function") != "function":
            raise ValueError("invalid_call_type")
        fn = item["function"]
        call = function(item["id"], fn["name"], fn["arguments"])
        if call.call_id in calls:
            raise ValueError("duplicate_call")
        calls[call.call_id] = call
    return tuple(calls.values())


def _hosted(item):
    state = item.get("status")
    if state not in ("completed", "failed", "incomplete"):
        raise ValueError("unfinished_hosted_call")
    action = item.get("action") or {}
    sources = action.get("sources", ())
    queries = action.get("queries", ())
    if (
        not isinstance(queries, (tuple, list))
        or len(queries) > 32
        or not all(isinstance(q, str) for q in queries)
    ):
        raise ValueError("invalid_search_queries")
    if "query" in action:
        queries = (*queries, _string(action["query"], 2048))
    urls = tuple(dict.fromkeys(row["url"] for row in sources if isinstance(row.get("url"), str)))
    result = item.get("result") if item["type"] == "image_generation_call" else ""
    return HostedCall(
        _string(item["id"]),
        HOSTED[item["type"]],
        state,
        urls[:32],
        result if isinstance(result, str) else "",
        action.get("type", ""),
        tuple(queries),
    )


class Events:
    def __init__(self):
        self.usage = {}
        self.model = ""
        self.completed = self.invalid = False
        self.text = []
        self.items = {}
        self.added = {}
        self.snapshot = []
        self.has_snapshot = False
        self.deltas = {}
        self.final_args = {}
        self.calls = {}
        self.hosted = {}

    def feed(self, data):
        try:
            event = json.loads(data, object_pairs_hook=_unique)
            self._consume(event)
        except (KeyError, AttributeError, ValueError, TypeError, RecursionError):
            self.invalid = True

    def _consume(self, event):
        kind = event["type"]
        if not self.completed and kind in (
            "response.completed",
            "response.failed",
            "response.incomplete",
            "response.cancelled",
            "response.created",
        ):
            data = event.get("response") or {}
            if data.get("usage") is not None:
                self.usage = data["usage"]
            if data.get("model"):
                actual = _string(data["model"])
                if self.model and self.model != actual:
                    self.invalid = True
                self.model = actual
        if (
            self.completed
            or kind in ("response.failed", "response.incomplete", "response.cancelled", "error")
            or kind in ("response.refusal.delta", "response.refusal.done")
        ):
            self.invalid = True
        elif kind == "response.output_text.delta":
            if not isinstance(event.get("delta"), str):
                raise ValueError()
            self.text.append((event.get("item_id"), event.get("content_index", 0), event["delta"]))
        elif kind == "response.output_item.added":
            item = event["item"]
            if item["type"] == "function_call" or item["type"].endswith("_call"):
                key = _string(item["id"])
                self.added[key] = (item["type"], item.get("name"), item.get("call_id"))
        elif kind == "response.function_call_arguments.delta":
            key = _string(event["item_id"])
            value = self.deltas.get(key, "") + event["delta"]
            if len(value) > MAX_ARGS:
                raise ValueError()
            self.deltas[key] = value
        elif kind == "response.function_call_arguments.done":
            key = _string(event["item_id"])
            if self.final_args.setdefault(key, event["arguments"]) != event["arguments"]:
                raise ValueError()
        elif kind == "response.output_item.done":
            self._item(event["item"])
        elif kind == "response.completed":
            self.completed = True
            body = event["response"]
            if body.get("status", "completed") != "completed":
                self.invalid = True
            self.has_snapshot = "output" in body
            for item in body.get("output", ()):
                self._item(item)
                self.snapshot.append(item)
        if (
            max(
                len(self.added),
                len(self.items),
                len(self.snapshot),
                len(self.calls),
                len(self.deltas),
                len(self.final_args),
            )
            > MAX_ITEMS
        ):
            raise ValueError()

    def _item(self, item):
        kind = item["type"]
        key = item.get("id")
        if kind == "function_call":
            if item.get("status", "completed") != "completed":
                raise ValueError()
            call = function(item["call_id"], item["name"], item["arguments"])
            if self.calls.setdefault(call.call_id, call) != call:
                raise ValueError()
            key = key or "local:" + call.call_id
        elif kind in HOSTED:
            hosted = _hosted(item)
            if self.hosted.setdefault(hosted.item_id, hosted) != hosted:
                raise ValueError()
        elif kind == "message":
            if (
                item.get("status", "completed") != "completed"
                or item.get("role", "assistant") != "assistant"
                or any(p.get("type") != "output_text" for p in item.get("content", ()))
            ):
                raise ValueError("undeliverable_message")
        elif kind not in ("reasoning", "compaction"):
            raise ValueError("unsupported_item")
        if key:
            key = _string(key)
            previous = self.items.setdefault(key, item)
            if any(previous.get(k) != item.get(k) for k in ("type", "name", "call_id", "arguments")):
                raise ValueError()
            if kind == "message" and any(previous.get(k) != item.get(k) for k in ("content", "phase")):
                raise ValueError()

    def _check(self):
        for k, start in self.added.items():
            item = self.items[k]
            if start != (item["type"], item.get("name"), item.get("call_id")):
                raise ValueError()
        for part in (self.deltas, self.final_args):
            for k, raw in part.items():
                if self.items[k]["arguments"] != raw:
                    raise ValueError()
        if self.has_snapshot:
            ids = {i.get("call_id") for i in self.snapshot if i["type"] == "function_call"}
            hosted_ids = {i.get("id") for i in self.snapshot if i["type"] in HOSTED}
            if (
                ids != self.calls.keys()
                or hosted_ids != self.hosted.keys()
                or len(hosted_ids) != sum(i["type"] in HOSTED for i in self.snapshot)
            ):
                raise ValueError()
        material = self.snapshot if self.has_snapshot else list(self.items.values())
        final = self._answer([i for i in material if i["type"] == "message"])
        # Retain native item order and item IDs. Only the same live connection may consume this.
        continuation, ordered = [], {}
        for item in material:
            if item["type"] == "reasoning" and item.get("encrypted_content"):
                keep = ("type", "id", "encrypted_content", "summary")
            elif item["type"] == "function_call":
                call_id = item["call_id"]
                if call_id in ordered:
                    raise ValueError("duplicate_call")
                ordered[call_id] = self.calls[call_id]
                keep = ("type", "id", "call_id", "name", "arguments", "status")
            else:
                continue
            continuation.append({k: item[k] for k in keep if k in item})
        self.calls = ordered
        return final.strip(), tuple(continuation)

    def _answer(self, messages):
        # Older gateways omit output entirely. An explicitly empty snapshot is authoritative.
        if not messages and not self.has_snapshot:
            return "".join(token for _, _, token in self.text)
        parts, final = {}, []
        for item in messages:
            for index, part in enumerate(item.get("content", ())):
                parts[(item.get("id"), index)] = part["text"]
                if item.get("phase") in (None, "final_answer"):
                    final.append(part["text"])
        streams = {}
        for key, index, token in self.text:
            streams.setdefault((key, index), []).append(token)
        for position, tokens in streams.items():
            expected = parts.get(position)
            if position[0] is None and len(messages) == 1:
                expected = parts.get((messages[0].get("id"), position[1]))
            if "".join(tokens) != expected:
                raise ValueError("conflicting_text")
        if not final and not (self.calls or self.hosted):
            raise ValueError("no_final_output")
        return "".join(final)

    def result(self, model, *, require_completion):
        try:
            text, continuation = self._check()
        except (ValueError, TypeError, AttributeError, KeyError, RecursionError):
            self.invalid = True
            text, continuation = "", ()
        invalid = self.invalid or require_completion and not self.completed
        return LLMResponse(
            content="" if invalid else text,
            tool_calls=() if invalid else tuple(self.calls.values()),
            hosted_calls=tuple(self.hosted.values()),
            finish_reason="incomplete" if invalid else "tool_calls" if self.calls else "stop",
            continuation=() if invalid else continuation,
            **response_usage(self.usage, "input_tokens", "output_tokens"),
            raw_model=self.model or ("" if self.hosted else model),
        )
