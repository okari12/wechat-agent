"""A single-use image capability bound to a host connection and its budget."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from io import BytesIO

from ..contracts import Rejected, digest, identity
from ..policy.metering import Rates
from ..scheduling.calendar import window
from .capabilities import ProviderCapability

MAX_BYTES = 4 * 1024 * 1024

_REFUSALS = {
    400: "image_request_rejected",
    401: "image_service_denied",
    403: "image_service_denied",
    404: "image_request_rejected",
    422: "image_request_rejected",
    429: "rate_limited",
}


def refusal(status):
    """A redirect, network failure or server error cannot establish non-execution."""
    return _REFUSALS.get(status)


@dataclass(frozen=True)
class ImageRequest:
    request_id: str
    prompt: str = field(repr=False)


@dataclass(frozen=True)
class ApiImageRequest(ImageRequest):
    safety_identifier: str = field(repr=False)


@dataclass(frozen=True)
class ImageResult:
    request_id: str
    verification_id: str
    mime: str
    data: bytes = field(repr=False)


@dataclass(frozen=True)
class VerifiedImage:
    """Verify one route before dispatch. A usage ceiling must never become a reported bill."""

    verified_connection: str
    verification_id: str
    rates: Rates
    fee_nano: int
    send_once: Callable[[ImageRequest, float], ImageResult] = field(repr=False, compare=False)
    protocol: str = "single_png"
    billing: str = "fixed"
    per_scope: int = 0
    daily: int = 0

    def __post_init__(self):
        if (
            not isinstance(self.verified_connection, str)
            or not self.verified_connection
            or not isinstance(self.verification_id, str)
            or not 1 <= len(self.verification_id.strip()) <= 128
            or not isinstance(self.rates, Rates)
            or self.protocol not in ("single_png", "responses", "images")
            or self.billing not in ("fixed", "included", "metered")
            or any(type(v) is not int or not 0 <= v <= 100000 for v in (self.daily, self.per_scope))
            or self.per_scope > self.daily
            or type(self.fee_nano) is not int
            or not 0 <= self.fee_nano <= 10**12
            or (self.fee_nano == 0) != (self.billing == "included")
            or (self.billing != "fixed" and not self.per_scope)
            or (self.billing == "fixed" and not self.rates.model)
            or (self.protocol != "single_png" and self.billing != "metered")
            or not callable(self.send_once)
        ):
            raise ValueError("invalid_image_connection")

    def matches(self, profile):
        return (
            profile.image_in
            and profile.actions
            and (self.protocol == "images" or bool(profile.endpoint.strip()))
            and self.verified_connection == profile.primary_key
            and (not self.rates.model or self.rates.model == profile.model)
        )

    @property
    def capability(self):
        return ProviderCapability(
            "hosted_image",
            self.protocol,
            2,
            ("illustration_prompt",),
            "checked_png+share_review",
            self.fee_nano,
        )

    @property
    def identity(self):
        return digest(
            self.verified_connection, self.verification_id, vars(self.rates), vars(self.capability),
            self.billing, self.per_scope, self.daily,
        )

    def request(self, run, prompt):
        if self.protocol == "single_png":
            return ImageRequest(identity(), prompt)
        return ApiImageRequest(identity(), prompt, digest("image-user", run["s"], run["actor"]))

    def check_limit(self, db, scope, now):
        if self.daily:
            day = window("today", now)[0]
            total, group = db.execute(
                "SELECT count(*),count(*) FILTER (WHERE s=?) FROM model_usage "
                "WHERE day=? AND stage='hosted_image'", (scope, day),
            ).fetchone()
            if total >= self.daily or group >= self.per_scope:
                raise Rejected("daily_limit")

    def status(self, db, scope, now):
        used = db.execute(
            "SELECT count(*) FROM model_usage WHERE s=? AND day=? AND stage='hosted_image'",
            (scope, window("today", now)[0]),
        ).fetchone()[0]
        return {"route": self.protocol, "billing": self.billing, "limit": self.per_scope, "used": used}

    def settle(self, db, ticket, known, *, rejected=False):
        if rejected:
            state, charge = "rejected", 0
        elif not known:
            state, charge = "uncertain", 0
        elif self.billing == "metered":
            # No verifiable bill on this route. Keep the operator's ceiling in the daily budget.
            state, charge = "bounded", 0
        else:
            state, charge = "settled", self.fee_nano
        db.execute(
            "UPDATE model_usage SET state=?,nano=? WHERE ticket=? AND state='pending'", (state, charge, ticket)
        )

    def accepts(self, request, result):
        return (
            type(result) is ImageResult
            and type(result.request_id) is str
            and result.request_id == request.request_id
            and type(result.verification_id) is str
            and result.verification_id == self.verification_id
        )


def checked_png(result):
    """Reject animation, decompression bombs and mislabeled payloads before decoding; remove metadata."""
    from PIL import Image

    from ..media.vision import normalized_png

    raw = result.data
    if (
        type(raw) is not bytes
        or not 1 <= len(raw) <= MAX_BYTES
        or type(result.mime) is not str
        or result.mime != "image/png"
    ):
        raise Rejected("invalid_media")
    try:
        with Image.open(BytesIO(raw), formats=("PNG",)) as image:
            if min(image.size) < 256 or max(image.size) > 1536 or image.n_frames != 1:
                raise Rejected("invalid_media")
            image.verify()
        normalized = normalized_png(raw)
        if len(normalized) > MAX_BYTES:
            raise Rejected("invalid_media")
        return normalized
    except (OSError, ValueError, SyntaxError, OverflowError, Image.DecompressionBombError):
        raise Rejected("invalid_media") from None
