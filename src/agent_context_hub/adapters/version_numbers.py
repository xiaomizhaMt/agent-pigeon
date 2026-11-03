"""Compare numeric native versions without guessing suffixes or appending '.0'."""

import re


def numeric_version(value: object) -> tuple[int, ...] | None:
    if (
        not isinstance(value, str)
        or re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]{1,9}){2,3}", value) is None
    ):
        return None
    parts = tuple(int(part) for part in value.split("."))
    while len(parts) > 1 and parts[-1] == 0:
        parts = parts[:-1]
    return parts


def same_version(left: object, right: object) -> bool:
    parsed = numeric_version(left)
    return parsed is not None and parsed == numeric_version(right)
