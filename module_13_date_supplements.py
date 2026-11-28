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


def rate_periods(date_ranges, supplements, room_ids, band_keys, season_names):
    """Return priced periods, retaining the start of each original season range."""
    dated = [(index, rule) for index, rule in enumerate(supplements)
             if rule.get("override_type") == DATE_SUPPLEMENT_TYPE]
    base = []
    ranges_by_id = {}
    for index, item in enumerate(date_ranges):
        sid = item.get("sid")
        if sid not in season_names:
            raise RatePeriodError("Choose a valid season for this date range.", "date_ranges", index)
        try:
            start, end = _day(item["start"]), _day(item["end"])
        except (KeyError, TypeError, ValueError) as exc:
            raise RatePeriodError("Enter valid start and end dates.", "date_ranges", index) from exc
        if end < start:
            raise RatePeriodError("End date must be on or after the start date.", "date_ranges", index)
        base.append((sid, start, end))
        range_id = item.get("range_id")
        if isinstance(range_id, str) and range_id:
            if range_id in ranges_by_id:
                raise RatePeriodError("Two season date ranges have the same reference.", "date_ranges", index)
            ranges_by_id[range_id] = (start, end)
    ordered_ranges = sorted(enumerate(base), key=lambda item: item[1][1])
    for (_, (previous_sid, _, previous_end)), (index, (sid, start, end)) in zip(ordered_ranges, ordered_ranges[1:]):
        if start <= previous_end:
            last = min(previous_end, end)
            dates = _format_day(start) if last == start else f"{_format_day(start)} to {_format_day(last)}"
            raise RatePeriodError(
                f"{season_names[previous_sid]} and {season_names[sid]} overlap on {dates}. "
                "A night can belong to one season.", "date_ranges", index,
            )
    coverage = sorted((start, end) for _, start, end in base)

    rules = []
    for index, item in dated:
        label = item.get("name") or "Festival supplement"
        mode = item.get("coverage", "exact")
        if mode == "ranges":
            ids = item.get("range_ids")
            if not isinstance(ids, list) or not ids or any(not isinstance(key, str) or key not in ranges_by_id for key in ids):
                raise RatePeriodError(f"Select existing season date ranges for {label}.", "extra_supplements", index)
            ranges = [ranges_by_id[key] for key in dict.fromkeys(ids)]
        elif mode == "selected":
            ids = item.get("season_ids")
            if not isinstance(ids, list) or not ids or any(not isinstance(sid, str) or sid not in season_names for sid in ids):
                raise RatePeriodError(f"Select the seasons for {label}.", "extra_supplements", index)
            ranges = [(start, end) for sid, start, end in base if sid in ids]
            if set(ids) - {sid for sid, _, _ in base}:
                raise RatePeriodError(f"Add dates for every season selected for {label}.", "date_ranges")
        else:
            try:
                start = _day(item["start"])
                end = _day(item.get("end") or item["start"])
            except (KeyError, TypeError, ValueError) as exc:
                raise RatePeriodError(f"{label} needs a valid date or date range.", "extra_supplements", index) from exc
            if end < start:
                raise RatePeriodError(f"{label} ends before it starts.", "extra_supplements", index)
            uncovered = first_uncovered_day(start, end, coverage)
            if uncovered is not None:
                raise RatePeriodError(f"{label} covers {_format_day(uncovered)}, which has no season rate. "
                                      "Add a season date range for this night or change the supplement dates.",
                                      "date_ranges")
            ranges = [(start, end)]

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
        rules.extend((start, end, rooms, amounts) for start, end in ranges)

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
            periods.append((sid, _format_day(first), _format_day(stop - 1), active, first == start))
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


def first_uncovered_day(start, end, coverage):
    """Find the first missing ordinal in a range using ordered season coverage."""
    next_day = start
    for base_start, base_end in coverage:
        first, last = max(start, base_start), min(end, base_end)
        if first > last:
            continue
        if first != next_day:
            return next_day
        next_day = last + 1
    return next_day if next_day <= end else None
