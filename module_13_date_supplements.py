"""Split manual contract rate periods at the boundaries of dated supplements."""

from datetime import date, datetime
from math import isfinite


DATE_SUPPLEMENT_TYPE = "date_add"
DATE_FORMAT = "%d/%m/%Y"


class RatePeriodError(ValueError):
    def __init__(self, message, field, index=None):
        super().__init__(message)
        self.field = field
        self.index = index


def rate_periods(date_ranges, supplements, room_ids, band_keys, season_ids):
    """Yield season, inclusive start/end, and active charges for each period."""
    dated = [(index, rule) for index, rule in enumerate(supplements)
             if rule.get("override_type") == DATE_SUPPLEMENT_TYPE]
    base = []
    for index, item in enumerate(date_ranges):
        sid = item.get("sid")
        if sid not in season_ids:
            raise RatePeriodError("Choose a valid season for this date range.", "date_ranges", index)
        try:
            start, end = _day(item["start"]), _day(item["end"])
        except (KeyError, TypeError, ValueError) as exc:
            raise RatePeriodError("Enter valid start and end dates.", "date_ranges", index) from exc
        if end < start:
            raise RatePeriodError("End date must be on or after the start date.", "date_ranges", index)
        base.append((sid, start, end))
    ordered_ranges = sorted(enumerate(base), key=lambda item: item[1][1])
    for (_, (_, _, previous_end)), (index, (_, start, _)) in zip(ordered_ranges, ordered_ranges[1:]):
        if start <= previous_end:
            raise RatePeriodError(f"Date ranges overlap on {_format_day(start)}. A night can belong to one season.",
                                  "date_ranges", index)
    coverage = sorted((start, end) for _, start, end in base)

    rules = []
    for index, item in dated:
        label = item.get("name") or "Dated supplement"
        try:
            start = _day(item["start"])
            end = _day(item.get("end") or item["start"])
        except (KeyError, TypeError, ValueError) as exc:
            raise RatePeriodError(f"{label} needs a valid date or date range.", "extra_supplements", index) from exc
        if end < start:
            raise RatePeriodError(f"{label} ends before it starts.", "extra_supplements", index)
        if not _has_coverage(start, end, coverage):
            raise RatePeriodError(f"{label} needs exactly one season rate for every night it covers.", "date_ranges")

        selected_rooms = item.get("room_ids")
        if item.get("room_scope", "all") == "selected":
            if (not isinstance(selected_rooms, list) or not selected_rooms
                    or any(not isinstance(room, str) or room not in room_ids for room in selected_rooms)):
                raise RatePeriodError(f"Select the rooms that {label} applies to.", "extra_supplements", index)
            rooms = frozenset(selected_rooms)
        else:
            rooms = frozenset(room_ids)

        amounts = item.get("band_amounts") or {}
        if not isinstance(amounts, dict) or not amounts.keys() <= band_keys:
            raise RatePeriodError(f"Choose valid age bands for {label}.", "extra_supplements", index)
        if any(type(amount) not in (float, int) or not isfinite(amount) or amount < 0
               for amount in amounts.values()):
            raise RatePeriodError(f"Enter a valid amount for each age band in {label}.", "extra_supplements", index)
        amounts = {band: amount for band, amount in amounts.items() if amount}
        if not amounts:
            raise RatePeriodError(f"Enter a positive amount for at least one age band in {label}.",
                                  "extra_supplements", index)
        rules.append((start, end, rooms, amounts))

    periods = []
    for sid, start, end in base:
        intersecting = [rule for rule in rules if rule[0] <= end and rule[1] >= start]
        cuts = {start, end + 1}
        for first, last, _, _ in intersecting:
            cuts.update((max(start, first), min(end, last) + 1))
        ordered = sorted(cuts)
        for first, stop in zip(ordered, ordered[1:]):
            active = [(rooms, amounts) for rule_start, rule_end, rooms, amounts in intersecting
                      if rule_start <= first <= rule_end]
            periods.append((sid, _format_day(first), _format_day(stop - 1), active))
    return periods


def age_band_key(label, min_age, max_age):
    return f"{label}_{min_age}_{max_age}"


def _day(value):
    try:
        return date.fromisoformat(value).toordinal()
    except ValueError:
        return datetime.strptime(value, DATE_FORMAT).toordinal()


def _format_day(day):
    return date.fromordinal(day).strftime(DATE_FORMAT)


def _has_coverage(start, end, coverage):
    next_day = start
    for base_start, base_end in coverage:
        first, last = max(start, base_start), min(end, base_end)
        if first > last:
            continue
        if first != next_day:
            return False
        next_day = last + 1
    return next_day == end + 1
