"""Resolve operator-approved image routes at startup, never after an attempted generation."""

from __future__ import annotations

import json
import os
import re
from dataclasses import replace
from decimal import Decimal

from ..contracts import digest
from ..policy import metering
from .image_port import VerifiedImage
from .openai_images import BASE, OpenAIImages

_FIELDS = {
    "verification_id",
    "native_model",
    "image_model",
    "allow_independent",
    "per_scope_daily",
    "global_daily",
    "reserve_yuan",
}


def _config(path):
    with path.open("rb") as source:
        raw = source.read(4097)
    if len(raw) > 4096:
        raise ValueError("invalid_image_config")
    settings = json.loads(raw.decode(), object_pairs_hook=metering._unique, parse_float=Decimal)
    if not isinstance(settings, dict) or set(settings) != _FIELDS:
        raise ValueError("invalid_image_config")
    for name in ("verification_id", "native_model", "image_model"):
        value = settings[name]
        if not isinstance(value, str) or not (
            (name == "native_model" and not value) or re.fullmatch(r"[a-zA-Z0-9_.-]{1,96}", value)
        ):
            raise ValueError("invalid_image_config")
    if type(settings["allow_independent"]) is not bool:
        raise ValueError("invalid_image_config")
    return settings


def configured(profile, rates, path, *, transport=None):
    if not profile or not profile.image_in or not profile.actions or profile.hosted_image:
        raise ValueError("invalid_image_connection")
    plan = _config(path)
    # The primary API credential is only used at its original, explicitly verified origin.
    # A Codex subscription and a Chat-compatible proxy imply no hosted image rights.
    native = (
        bool(plan["native_model"])
        and profile.model == plan["native_model"]
        and profile.endpoint.rstrip("/") == BASE
    )
    if not native and not plan["allow_independent"]:
        raise ValueError("no_image_route")
    key = os.environ.get("WECHAT_V3_MODEL_KEY" if native else "WECHAT_V3_IMAGE_KEY", "")
    if not key.isascii() or not key.isprintable() or not key.strip() or any(c.isspace() for c in key):
        raise ValueError("missing_image_service")
    protocol = "responses" if native else "images"
    verification = digest(
        "image-v1", plan["verification_id"], protocol, plan["image_model"], plan["native_model"]
    )
    sender = OpenAIImages(verification, plan["image_model"], profile.model if native else "", key, transport)
    service = VerifiedImage(
        profile.primary_key,
        verification,
        rates,
        metering._units(plan["reserve_yuan"], metering.YUAN),
        sender,
        protocol=protocol,
        billing="metered",
        per_scope=plan["per_scope_daily"],
        daily=plan["global_daily"],
    )
    return replace(profile, hosted_image=service)
