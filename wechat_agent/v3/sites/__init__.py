"""Opt in to named, locally installed media adapters at service composition time."""
from .registry import Adapter, Registry
from .social import RULES

__all__ = ["Adapter", "Registry", "NAMES", "configured"]
NAMES = tuple(sorted(RULES))


def configured(names=()):
    selected = tuple(names)
    if len(set(selected)) != len(selected) or not set(selected).issubset(NAMES):
        raise ValueError("invalid_site_selection")
    return Registry(tuple(rule for name in sorted(selected) for rule in RULES[name]))
