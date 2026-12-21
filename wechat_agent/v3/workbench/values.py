"""Bounded JSON values shared by steps of exactly one revision."""

from __future__ import annotations

import csv
from io import StringIO
from math import isfinite

from ..context.excerpts import clean, mask_fields, structured
from ..contracts import Rejected, encode

MAX_VALUE_BYTES = 8192
MAX_INPUT_BYTES = 32768
MAX_ITEMS = 256


def normalize(value):
    """Bound shape before serialization and discard private fragments before any projection."""
    remaining = MAX_ITEMS
    size = MAX_VALUE_BYTES

    def atom(item, level):
        nonlocal remaining, size
        remaining -= 1
        if remaining < 0 or level > 4:
            raise Rejected("compute_limit")
        if type(item) in (int, float):
            if abs(item) > 10**15 or not isfinite(item):
                raise Rejected("compute_limit")
            return item
        if type(item) is bool or item is None:
            return item
        if type(item) is str:
            size -= len(item)
            if size < 0 or len(item) > 1024:
                raise Rejected("compute_limit")
            return clean(item, None)
        if type(item) in (tuple, list):
            return [atom(part, level + 1) for part in item]
        if type(item) is dict:
            result = {}
            for key, part in item.items():
                if type(key) is not str or not 0 < len(key) <= 64 or clean(key, None) != key:
                    raise Rejected("compute_error")
                result[key] = atom(part, level + 1)
            return result
        raise Rejected("compute_error")

    if value is None:
        raise Rejected("empty_result")
    result = atom(value, 0)
    if len(encode(result).encode()) > MAX_VALUE_BYTES:
        raise Rejected("compute_limit")
    return result


def partition(text):
    """Split on the first row containing a delimiter. Never skip over malformed rows."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if "\n" not in text:
        return text, ""
    sep = "\t" if "\t" in text else ","
    lines = text.split("\n")
    start = next((i for i, line in enumerate(lines) if sep in line), len(lines))
    return "\n".join(lines[:start]).strip(), "\n".join(lines[start:])


def table(text):
    """An optional rectangular view. Never infer a missing column or execute spreadsheet formulas."""
    _, text = partition(mask_fields(text))
    sep = "\t" if "\t" in text else ","
    try:
        rows = list(csv.reader(StringIO(text), delimiter=sep, strict=True))
    except csv.Error:
        return []
    if not (2 <= len(rows) <= 256 and 2 <= len(rows[0]) <= 32):
        return []
    if any(len(row) != len(rows[0]) for row in rows):
        return []
    # Split quoted CSV cells before URL redaction so the next columns are never swallowed.
    return [[structured(cell) for cell in row] for row in rows]
