"""Exact conversion between decimal text and integer minor units."""

from __future__ import annotations

import re

MAX_AMOUNT_MINOR = 10**15

_NUMBER = re.compile(r"(-?)([0-9]{1,16})(?:\.([0-9]+))?")


def parse_money(text: str, minor_units: int) -> int:
    """Convert text such as ``"1250.50"`` to minor units, or raise ``ValueError``.

    Extra decimal places are rejected rather than rounded.
    """
    match = _NUMBER.fullmatch(text.strip())
    if match is None:
        raise ValueError(
            f"{text!r} is not a valid amount; write plain digits such as '1250.50', "
            "without currency symbols or thousands separators"
        )
    sign, whole, fraction = match.group(1), match.group(2), match.group(3) or ""
    if len(fraction) > minor_units:
        raise ValueError(f"{text!r} has more than {minor_units} decimal places")
    minor = int(whole + fraction.ljust(minor_units, "0"))
    if minor > MAX_AMOUNT_MINOR:
        raise ValueError(f"{text!r} is too large")
    return -minor if sign else minor


def format_money(amount_minor: int, minor_units: int) -> str:
    """Convert minor units to plain decimal text such as ``"-12.50"``."""
    sign = "-" if amount_minor < 0 else ""
    digits = str(abs(amount_minor)).rjust(minor_units + 1, "0")
    if minor_units == 0:
        return f"{sign}{digits}"
    return f"{sign}{digits[:-minor_units]}.{digits[-minor_units:]}"
