"""Prepare the optional property-wide guide and driver accommodation rate."""

import json
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from module_13_date_supplements import first_uncovered_day

GUIDE_ACCOMMODATION_NAME = "Guide / Driver Accommodation"
DATE_FORMAT = "%d/%m/%Y"
COVERAGE_LABELS = {
    "all": "all seasons",
    "selected": "selected seasons",
    "exact": "an exact date range",
}
CHARGE_DESCRIPTION = (r" per (person|group) per night(?: for (\d+) groups?)?"
                      r"\. Applies to (all seasons|selected seasons|an exact date range)\.")
GUIDE_DESCRIPTION = re.compile(r"USD (\d+\.\d{2})" + CHARGE_DESCRIPTION)
PERCENT_DESCRIPTION = re.compile(
    r'(\d+\.\d{2})% of ("(?:[^"\\]|\\.)*") \(capacity (\d+)\)' + CHARGE_DESCRIPTION
    + r" Reference room rate USD (\d+(?:\.\d+)?) (per room|per person)\."
)


def guide_accommodation_rate(config, date_ranges, cost_matrix, room_cols):
    if config is None:
        return []
    if not isinstance(config, dict):
        raise ValueError("Enter valid guide / driver accommodation settings.")
    price_type = config.get("price_type", "fixed")
    if price_type not in ("fixed", "percent"):
        raise ValueError("Choose fixed price or percentage for guide / driver accommodation.")
    amount = _price(config.get("amount"), "Enter a valid guide / driver accommodation price.", cents=True)
    reference = None
    if price_type == "percent":
        reference = next((room for room in room_cols if room["colId"] == config.get("room_id")), None)
        if reference is None:
            raise ValueError("Select a reference room for guide / driver accommodation.")

    basis = config.get("basis", "person")
    if basis not in ("person", "group"):
        raise ValueError("Choose per person or per group for guide / driver accommodation.")
    quantity = config.get("group_count", 1) if basis == "group" else 1
    if type(quantity) is not int or quantity < 1:
        raise ValueError("Enter a whole number of groups of at least 1.")

    coverage = config.get("coverage", "all")
    if not isinstance(coverage, str) or coverage not in COVERAGE_LABELS:
        raise ValueError("Choose valid guide / driver accommodation date coverage.")
    source = date_ranges
    if coverage == "selected":
        season_ids = config.get("season_ids")
        if (not isinstance(season_ids, list) or not season_ids
                or any(not isinstance(sid, str) for sid in season_ids)):
            raise ValueError("Select the seasons for guide / driver accommodation.")
        source = [period for period in date_ranges if period.get("sid") in season_ids]
        if set(season_ids) != {period.get("sid") for period in source}:
            raise ValueError("Add dates for every selected guide / driver accommodation season.")
    if coverage == "exact" and reference is None:
        source = [config]
    periods = sorted(_period(item) for item in source)
    if coverage == "exact" and reference is not None:
        arrival, departure, _ = _period(config)
        uncovered = first_uncovered_day(arrival, departure, [(first, last) for first, last, _ in periods])
        if uncovered is not None:
            raise ValueError(f"The guide percentage needs a season rate on {_format_day(uncovered)}.")
        periods = [(max(first, arrival), min(last, departure), sid) for first, last, sid in periods
                   if first <= departure and last >= arrival]

    suffix = f" per {basis} per night"
    if basis == "group":
        group_label = "group" if quantity == 1 else "groups"
        suffix += f" for {quantity} {group_label}"
    suffix += f". Applies to {COVERAGE_LABELS[coverage]}."
    result = []
    for start, end, sid in periods:
        price = amount
        description = f"USD {amount:.2f}{suffix}"
        if reference is not None:
            name = reference["name"]
            missing_rate = f"Enter a valid reference room rate for {name} on {_format_day(start)}."
            raw = _price((cost_matrix.get(sid) or {}).get(reference["colId"]), missing_rate)
            price = _price(raw * amount / 100, missing_rate, cents=True)
            reference_basis = "per room" if reference.get("cost_basis", "per_room") == "per_room" else "per person"
            capacity = max(1, int(reference.get("max_cap", 1)))
            description = (f"{amount:.2f}% of {json.dumps(name, ensure_ascii=False)} (capacity {capacity}){suffix}"
                           f" Reference room rate USD {raw:f} {reference_basis}.")
        result.append({"cost": price * quantity, "room_desc": description,
                       "start_date": _format_day(start), "end_date": _format_day(end)})
    return result


def read_guide_accommodation_row(row):
    if row.get("room_name") != GUIDE_ACCOMMODATION_NAME:
        return None
    match = GUIDE_DESCRIPTION.fullmatch(row.get("room_desc", ""))
    options = {}
    if match:
        amount, basis, group_count, coverage_label = match.groups()
    else:
        match = PERCENT_DESCRIPTION.fullmatch(row.get("room_desc", ""))
        if not match:
            return None
        amount, room, capacity, basis, group_count, coverage_label, reference_price, reference_basis = match.groups()
        options = {"price_type": "percent", "source_room": (json.loads(room), int(capacity)),
                   "source_basis": reference_basis.replace(" ", "_"), "reference_price": float(reference_price)}
    coverage = next(key for key, label in COVERAGE_LABELS.items() if label == coverage_label)
    return {
        "amount": float(amount),
        "basis": basis,
        "group_count": int(group_count or 1),
        "coverage": coverage,
        **options,
    }


def guide_rate_covers_period(period, guide_periods):
    start, end = map(_parse_date, period)
    return any(_parse_date(first) <= start and end <= _parse_date(last) for first, last in guide_periods)


def _price(value, message, *, cents=False):
    try:
        amount = Decimal(str(value))
        if not amount.is_finite() or amount < 0:
            raise InvalidOperation
        amount = amount.copy_abs()
        return amount.quantize(Decimal("0.01")) if cents else amount
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(message) from exc


def _period(item):
    try:
        start, end = (_parse_date(item[key]).toordinal() for key in ("start", "end"))
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("Enter valid dates for guide / driver accommodation.") from exc
    if end < start:
        raise ValueError("Guide / driver accommodation needs dates with the end on or after the start.")
    return start, end, item.get("sid")


def _format_day(day):
    return date.fromordinal(day).strftime(DATE_FORMAT)


def _parse_date(value):
    try:
        return date.fromisoformat(value)
    except ValueError:
        return datetime.strptime(value, DATE_FORMAT).date()
