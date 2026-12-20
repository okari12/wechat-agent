"""One isolated OpenAI image request. No conversation, redirects, implicit retries or secondary sends."""

from __future__ import annotations

import base64
import json
import re
from dataclasses import dataclass, field
from time import monotonic

import httpx

from ..execution.tools import SINGLE_SEND_SECONDS
from .image_port import MAX_BYTES, ApiImageRequest, ImageResult

BASE = "https://api.openai.com/v1"
MAX_BASE64 = 4 * ((MAX_BYTES + 2) // 3)
MAX_RESPONSE = MAX_BASE64 + 128 * 1024
OPTIONS = {"size": "1024x1024", "quality": "medium", "output_format": "png"}


def _unique(entries):
    parsed = {}
    for key, value in entries:
        if key in parsed:
            raise ValueError("ambiguous_response")
        parsed[key] = value
    return parsed


def _read(response, deadline):
    response.raise_for_status()
    if (
        response.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json"
        or response.headers.get("content-encoding", "identity").lower() != "identity"
        or int(response.headers.get("content-length", "0")) > MAX_RESPONSE
    ):
        raise ValueError("invalid_image_response")
    raw = bytearray()
    for part in response.iter_bytes():
        if monotonic() >= deadline or len(raw) + len(part) > MAX_RESPONSE:
            raise ValueError("invalid_image_response")
        raw.extend(part)
    data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    if not isinstance(data, dict) or data.get("error") is not None:
        raise ValueError("invalid_image_response")
    return data


def _decode(value):
    if not isinstance(value, str) or not 0 < len(value) <= MAX_BASE64:
        raise ValueError("invalid_image_response")
    raw = base64.b64decode(value, validate=True)
    if not 0 < len(raw) <= MAX_BYTES:
        raise ValueError("invalid_image_response")
    return raw


def _generated(data, model):
    """A provider event is already executed. Never turn it into another local tool call."""
    output = data.get("output")
    if (
        data.get("status") != "completed"
        or data.get("model") != model
        or data.get("incomplete_details") is not None
        or not isinstance(output, list)
        or not 1 <= len(output) <= 16
        or any(
            not isinstance(item, dict)
            or item.get("type") not in ("reasoning", "message", "image_generation_call")
            for item in output
        )
    ):
        raise ValueError("invalid_image_response")
    images = [item for item in output if item["type"] == "image_generation_call"]
    if (
        len(images) != 1
        or images[0].get("status") != "completed"
        or not isinstance(images[0].get("id"), str)
        or not images[0]["id"].strip()
        or images[0].get("output_format", "png") != "png"
    ):
        raise ValueError("invalid_image_response")
    return _decode(images[0].get("result"))


def _independent(data):
    images = data.get("data")
    if (
        not isinstance(images, list)
        or len(images) != 1
        or not isinstance(images[0], dict)
        or "url" in images[0]
        or data.get("output_format", "png") != "png"
    ):
        raise ValueError("invalid_image_response")
    return _decode(images[0].get("b64_json"))


@dataclass(frozen=True)
class OpenAIImages:
    """Native and independent routes use separately authorized credentials."""

    verification: str
    image_model: str
    primary_model: str
    key: str = field(repr=False, compare=False)
    transport: object | None = field(default=None, repr=False, compare=False)

    def __call__(self, request: ApiImageRequest, timeout: float):
        if (
            not isinstance(request, ApiImageRequest)
            or not re.fullmatch(r"[a-f0-9]{64}", request.safety_identifier)
            or not 0 < timeout <= SINGLE_SEND_SECONDS
        ):
            raise ValueError("invalid_image_request")
        safety = {"safety_identifier": request.safety_identifier}
        if self.primary_model:
            url = BASE + "/responses"
            body = {
                "model": self.primary_model,
                "input": request.prompt,
                "instructions": "Generate one image of the requested scene. Use the image tool exactly once.",
                "store": False,
                "tools": [
                    {"type": "image_generation", "model": self.image_model, "action": "generate", **OPTIONS}
                ],
                "tool_choice": "required",
                "parallel_tool_calls": False,
                "max_tool_calls": 1,
                "max_output_tokens": 4096,
                **safety,
            }
        else:
            url = BASE + "/images/generations"
            body = {"model": self.image_model, "prompt": request.prompt, "n": 1, **OPTIONS, **safety}
        headers = {
            "X-Client-Request-Id": request.request_id,
            "Authorization": "Bearer " + self.key,
            "Accept-Encoding": "identity",
        }
        deadline = monotonic() + timeout
        with httpx.Client(
            timeout=timeout, follow_redirects=False, trust_env=False, transport=self.transport
        ) as client:
            with client.stream("POST", url, json=body, headers=headers) as response:
                data = _read(response, deadline)
        image = _generated(data, self.primary_model) if self.primary_model else _independent(data)
        return ImageResult(request.request_id, self.verification, "image/png", image)
