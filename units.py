"""Units and numbers: everything is stored in kg, km and seconds.

The filing helper reports numbers in the units the person used ("165", "lb"); the code converts them,
so a model never does arithmetic. ``numbers_in`` lists every number a sentence contains, digits or
words, so a number the helper reports can be checked against what was actually said.
"""

from __future__ import annotations

import re
from typing import Optional

KG_PER = {
    "kg": 1.0, "kgs": 1.0, "kilo": 1.0, "kilos": 1.0, "kilogram": 1.0, "kilograms": 1.0,
    "lb": 0.45359237, "lbs": 0.45359237, "pound": 0.45359237, "pounds": 0.45359237,
}
KM_PER = {
    "km": 1.0, "k": 1.0, "kms": 1.0, "kilometre": 1.0, "kilometres": 1.0, "kilometer": 1.0, "kilometers": 1.0,
    "m": 0.001, "metre": 0.001, "metres": 0.001, "meter": 0.001, "meters": 0.001,
    "mi": 1.609344, "mile": 1.609344, "miles": 1.609344,
}


def to_kg(value: float, unit: Optional[str]) -> float:
    """``value`` in ``unit`` (kg if none given) as kg. Raises ValueError for a unit that isn't a weight."""
    factor = KG_PER.get((unit or "kg").strip().lower().rstrip("."))
    if factor is None:
        raise ValueError(f"{unit!r} isn't a weight unit")
    return round(value * factor, 2)


def to_km(value: float, unit: Optional[str]) -> float:
    """``value`` in ``unit`` (km if none given) as km. Raises ValueError for a unit that isn't a distance."""
    factor = KM_PER.get((unit or "km").strip().lower().rstrip("."))
    if factor is None:
        raise ValueError(f"{unit!r} isn't a distance unit")
    return round(value * factor, 3)


def kg_text(kg: float) -> str:
    return f"{kg:g} kg"


def km_text(km: float) -> str:
    return f"{km:g} km" if km >= 1 else f"{km * 1000:g} m"


def duration_text(seconds: int) -> str:
    """``4500`` -> ``"1 h 15 min"``, ``90`` -> ``"1 min 30 s"``."""
    h, rest = divmod(int(seconds), 3600)
    m, s = divmod(rest, 60)
    parts = [f"{h} h"] if h else []
    if m:
        parts.append(f"{m} min")
    if s and not h:
        parts.append(f"{s} s")
    return " ".join(parts) or "0 s"


# ── numbers in what was said ────────────────────────────────────────────────

_ONES = {"zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
         "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15,
         "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19, "a": 1, "an": 1, "single": 1,
         "once": 1, "twice": 2, "couple": 2, "dozen": 12}
_TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80,
         "ninety": 90}
_DIGITS = re.compile(r"\d+(?:[.,]\d+)?")


def numbers_in(text: str) -> set[float]:
    """Every number in ``text``: digits ("72.5", "3x10" gives 3 and 10) and words ("twenty five",
    "a hundred and ten", "half"). Also 1 and 0.5, which "an hour" or "half an hour" imply."""
    found: set[float] = {1.0, 0.5}
    for match in _DIGITS.finditer(text or ""):
        raw = match.group()
        # "1,000" is a thousand; "72,5" (a decimal comma) is 72.5.
        raw = raw.replace(",", "") if re.fullmatch(r"\d{1,3},\d{3}", raw) else raw.replace(",", ".")
        found.add(float(raw))
    total: Optional[float] = None
    for word in re.findall(r"[a-z]+", (text or "").lower()):
        if word in _ONES or word in _TENS:
            value = _ONES.get(word, _TENS.get(word))
            # "twenty five" and "a hundred and ten": a smaller number after a round one adds to it.
            adds = total is not None and ((total >= 100 and total % 100 == 0 and value < 100)
                                          or (total >= 20 and total % 10 == 0 and value < 10))
            total = total + value if adds else value
            found.add(float(total))
        elif word == "hundred":
            total = (total or 1) * 100
            found.add(float(total))
        elif word == "half":
            found.add(0.5)
            if total is not None:
                found.add(total + 0.5)                 # "one and a half"
        elif word != "and":
            total = None
    return found


def said(value: float, allowed: set[float]) -> bool:
    """Whether ``value`` is one of the numbers that were said (to a rounding)."""
    return any(abs(value - n) < 0.01 for n in allowed)
