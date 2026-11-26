"""Prepare the optional property-wide guide and driver accommodation rate."""

import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation


GUIDE_ACCOMMODATION_NAME = "Guide / Driver Accommodation"
DATE_FORMAT = "%d/%m/%Y"
COVERAGE_LABELS = {
    "all": "all seasons",
    "selected": "selected seasons",
    "exact": "an exact date range",
}
GUIDE_DESCRIPTION = re.compile(
    r"USD (\d+\.\d{2}) per (person|group) per night"
    r"(?: for (\d+) groups?)?\. Applies to (all seasons|selected seasons|an exact date range)\."
)


def guide_accommodation_rate(config, date_ranges):
    if config is None:
        return None
    if not isinstance(config, dict):
        raise ValueError("Enter valid guide / driver accommodation settings.")
    try:
        amount = Decimal(str(config.get("amount", "")))
        if not amount.is_finite() or amount < 0:
            raise InvalidOperation
        amount = amount.copy_abs().quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("Enter a valid guide / driver accommodation price.") from exc

    basis = config.get("basis", "person")
    if basis not in ("person", "group"):
        raise ValueError("Choose per person or per group for guide / driver accommodation.")
    quantity = config.get("group_count", 1) if basis == "group" else 1
    if type(quantity) is not int or quantity < 1:
        raise ValueError("Enter a whole number of groups of at least 1.")

    coverage = config.get("coverage", "all")
    if not isinstance(coverage, str) or coverage not in COVERAGE_LABELS:
        raise ValueError("Choose valid guide / driver accommodation date coverage.")
    if coverage == "exact":
        source = [config]
    elif coverage == "selected":
        season_ids = config.get("season_ids")
        if (not isinstance(season_ids, list) or not season_ids
                or any(not isinstance(sid, str) for sid in season_ids)):
            raise ValueError("Select the seasons for guide / driver accommodation.")
        source = [period for period in date_ranges if period.get("sid") in season_ids]
        if set(season_ids) != {period.get("sid") for period in source}:
            raise ValueError("Add dates for every selected guide / driver accommodation season.")
    else:
        source = date_ranges

    try:
        periods = sorted((_parse_date(item["start"]), _parse_date(item["end"])) for item in source)
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("Enter valid dates for guide / driver accommodation.") from exc
    if not periods or any(end < start for start, end in periods):
        raise ValueError("Guide / driver accommodation needs dates with the end on or after the start.")

    coverage_periods = []
    for start, end in periods:
        if coverage_periods and start <= coverage_periods[-1][1]:
            previous_start, previous_end = coverage_periods[-1]
            coverage_periods[-1] = previous_start, max(previous_end, end)
        else:
            coverage_periods.append((start, end))
    description = f"USD {amount:.2f} per {basis} per night"
    if basis == "group":
        group_label = "group" if quantity == 1 else "groups"
        description += f" for {quantity} {group_label}"
    description += f". Applies to {COVERAGE_LABELS[coverage]}."
    return {
        "amount": amount * quantity,
        "description": description,
        "periods": [(start.strftime(DATE_FORMAT), end.strftime(DATE_FORMAT)) for start, end in coverage_periods],
    }


def read_guide_accommodation_row(row):
    if row.get("room_name") != GUIDE_ACCOMMODATION_NAME:
        return None
    match = GUIDE_DESCRIPTION.fullmatch(row.get("room_desc", ""))
    if not match:
        return None
    amount, basis, group_count, coverage_label = match.groups()
    coverage = next(key for key, label in COVERAGE_LABELS.items() if label == coverage_label)
    return {
        "amount": float(amount),
        "basis": basis,
        "group_count": int(group_count or 1),
        "coverage": coverage,
    }


def guide_rate_covers_period(period, guide_periods):
    start, end = map(_parse_date, period)
    return any(_parse_date(first) <= start and end <= _parse_date(last) for first, last in guide_periods)


def _parse_date(value):
    try:
        return date.fromisoformat(value)
    except ValueError:
        return datetime.strptime(value, DATE_FORMAT).date()
