"""Operator-attested transport. Importing this module can never open a connection."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from ..contracts import digest
from ..metering import Rates
from ..provider_capabilities import SEARCH_OUTPUT_LIMIT, ProviderCapability


@dataclass(frozen=True)
class VerifiedSearch:
    """Provision only after verifying the deployment, tariff, hard limits and single-send semantics.

    send_once receives exactly (isolated Responses body, timeout in seconds).
    It must not retry or add conversation history. The independent verification
    identifier is not a credential and must rotate when transport guarantees change.
    """

    verified_connection: str
    verification_id: str
    rates: Rates
    fee_nano: int
    max_input_tokens: int
    send_once: Callable[[dict, float], object] = field(repr=False, compare=False)

    def __post_init__(self):
        if (
            not isinstance(self.verification_id, str)
            or not 1 <= len(self.verification_id.strip()) <= 128
            or not isinstance(self.verified_connection, str)
            or not self.verified_connection
            or not isinstance(self.rates, Rates)
            or not self.rates.model
            or type(self.fee_nano) is not int
            or not 0 <= self.fee_nano <= 10**12
            or type(self.max_input_tokens) is not int
            or not 512 <= self.max_input_tokens <= 128000
            or not callable(self.send_once)
        ):
            raise ValueError("invalid_hosted_connection")

    def matches(self, profile):
        return bool(
            profile.protocol == "responses"
            and profile.endpoint.strip()
            and self.verified_connection == profile.primary_key
            and self.meter_model == profile.model
        )

    @property
    def attestation(self):
        # Changing a local price or allowance must not clear a breached upper bound.
        return digest("hosted-verified", self.verified_connection, self.verification_id)

    @property
    def capability(self):
        ceiling = (
            self.fee_nano
            + self.max_input_tokens * self.rates.input_nano
            + SEARCH_OUTPUT_LIMIT * self.rates.output_nano
        )
        return ProviderCapability(
            "hosted_search", "responses", 1, ("public_query",), "SearchProbe.inspect", ceiling
        )

    @property
    def identity(self):
        return digest(
            "hosted-v2",
            vars(self.capability),
            SEARCH_OUTPUT_LIMIT,
            self.verified_connection,
            self.verification_id,
            vars(self.rates),
            self.fee_nano,
            self.max_input_tokens,
        )

    @property
    def meter_model(self):
        return self.rates.model

    verified_output_limit = True
