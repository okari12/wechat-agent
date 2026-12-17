"""Provider-independent parsing for model decisions. Never put model output into error messages."""
from __future__ import annotations

import json


class InvalidDecision(Exception):
    pass


def _unique(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise InvalidDecision("ambiguous")
        obj[key] = value
    return obj


def decision_object(raw: str, *, allow_wrapped: bool = False) -> dict:
    """Read one action. Only the conversational planner tolerates surrounding text."""
    if not isinstance(raw, str) or len(raw) > 8192:
        raise InvalidDecision("malformed")
    text = raw.strip()
    decoder = json.JSONDecoder(object_pairs_hook=_unique)
    try:
        obj = decoder.decode(text)
    except json.JSONDecodeError:
        if not allow_wrapped:
            raise InvalidDecision("malformed") from None
    except (RecursionError, ValueError):
        raise InvalidDecision("malformed") from None
    else:
        if not isinstance(obj, dict) or "action" not in obj:
            raise InvalidDecision("malformed")
        return obj

    # Some chat models wrap a planner answer in Markdown or a short preamble.
    # Never take the first of two conflicting decisions.
    found = None
    index = 0
    while (start := text.find("{", index)) >= 0:
        try:
            candidate, index = decoder.raw_decode(text, start)
        except json.JSONDecodeError:
            index = start + 1
            continue
        except (RecursionError, ValueError):
            raise InvalidDecision("malformed") from None
        if "action" in candidate:
            if found is not None:
                raise InvalidDecision("ambiguous")
            found = candidate
    if found is None:
        raise InvalidDecision("malformed")
    return found
