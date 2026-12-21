"""Immutable deployment contracts. Declarations do not confer user authorization."""

from __future__ import annotations

from dataclasses import dataclass

# SearchProbe generates and checks this same bound. Changing it invalidates the connection.
SEARCH_OUTPUT_LIMIT = 512


@dataclass(frozen=True)
class ProviderCapability:
    name: str
    protocol: str
    version: int
    inputs: tuple[str, ...]
    validator: str
    # An ordinary model exchange is dynamically metered by Turn.reserve. Without
    # attested transport limits it has no verified per-request monetary ceiling.
    max_cost_nano: int | None
    # Once dispatched, neither protocol permits the host to replay an uncertain request.
    retryable: bool = False
