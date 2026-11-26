"""Keep children-only pricing with the existing room in the fixed CRM schema."""

import re
from math import isfinite


_RULE = re.compile(
    r"Children aged (\d+) to (\d+) sharing a room without adults pay "
    r"(?:USD (\d+(?:\.\d+)?)|(\d+(?:\.\d+)?)% of the adult room rate)"
    r" per child per night before any dated supplements\."
)


def add_child_occupancy_notes(description, age_bands):
    notes = []
    for band in age_bands:
        if band.get("label") != "child":
            continue
        fixed, percent = band.get("own_room_fixed"), band.get("own_room_pct")
        if fixed is None and percent is None:
            continue
        amount = fixed if fixed is not None else percent
        if ((fixed is not None and percent is not None)
                or type(amount) not in (int, float) or amount < 0 or not isfinite(amount)):
            raise ValueError("Enter one valid Child in Own Room rate for each enabled child age band.")
        min_age, max_age = int(band.get("min_age", 0)), int(band.get("max_age", 99))
        formatted = format(amount, ".2f").lstrip("-")
        charge = f"USD {formatted}" if fixed is not None else f"{formatted.rstrip('0').rstrip('.')}% of the adult room rate"
        notes.append(f"Children aged {min_age} to {max_age} sharing a room without adults pay "
                     f"{charge} per child per night before any dated supplements.")
    return "\n".join(filter(None, [description, *dict.fromkeys(notes)]))


def read_child_occupancy_notes(description):
    lines = description.split("\n")
    rates = {}
    while lines:
        match = _RULE.fullmatch(lines[-1])
        if not match:
            break
        min_age, max_age, fixed, percent = match.groups()
        rates[(int(min_age), int(max_age))] = {
            "own_room_fixed": float(fixed) if fixed is not None else None,
            "own_room_pct": float(percent) if percent is not None else None,
        }
        lines.pop()
    return "\n".join(lines), rates
