"""
Module 12: Import generated CRM CSV back into the manual editor shape.

The exported CRM CSV is flat: one lodge produces many rows across rooms,
date ranges, and age bands. This module groups those rows back into the
JSON structure consumed by the manual editor.
"""

import csv
import math
from bisect import bisect_left
from collections import Counter, defaultdict
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from module_14_guide_accommodation import guide_rate_covers_period, read_guide_accommodation_row
from module_15_child_occupancy import read_child_occupancy_notes
from module_13_date_supplements import age_band_key
from module_16_rate_values import RATE_FIELDS, base_rate_values, room_rate_per_person, single_supplement_for_room


REQUIRED_COLUMNS = {
    "hotel_name",
    "currency",
    "room_name",
    "max_cap",
    "min_age",
    "max_age",
    "cost",
    "single_supplement",
    "hb_supplement",
    "fb_supplement",
    "start_date",
    "end_date",
}

CSV_ENCODINGS = ("utf-8-sig", "cp1252", "latin-1")
OWN_ROOM_RATE_SUFFIX = " - Children in Own Room"
OWN_ROOM_RATE_PREFIX = "Children in own room pay "
OWN_ROOM_RATE_END = "% of the adult rate."


def import_generated_csv(csv_path):
    rows, encoding = _read_csv_rows(csv_path)

    if not rows:
        raise ValueError("CSV has no data rows")

    missing = sorted(REQUIRED_COLUMNS - set(rows[0].keys()))
    if missing:
        raise ValueError("CSV is missing required columns: " + ", ".join(missing))

    rows = [row for row in rows if row.get("room_name") and row.get("start_date") and row.get("end_date")]
    if not rows:
        raise ValueError("CSV has no usable room/date rows")

    row_count = len(rows)
    guide_accommodation = None
    guide_periods = []
    guide_reference_prices = {}
    own_room_rates = {}
    regular_rows = []
    for row in rows:
        guide_row = read_guide_accommodation_row(row)
        if guide_row is not None:
            period = (_normalise_date(row["start_date"]), _normalise_date(row["end_date"]))
            reference_price = guide_row.pop("reference_price", None)
            if guide_accommodation is not None and guide_row != guide_accommodation:
                raise ValueError("CSV contains more than one guide / driver accommodation rate.")
            guide_accommodation = guide_row
            guide_periods.append(period)
            if reference_price is not None:
                guide_reference_prices[period] = reference_price
            continue
        note = row.get("room_desc", "").rsplit("\n", 1)[-1]
        if (row["room_name"].endswith(OWN_ROOM_RATE_SUFFIX)
                and note.startswith(OWN_ROOM_RATE_PREFIX) and note.endswith(OWN_ROOM_RATE_END)):
            age_key = (_int(row.get("min_age"), 0), _int(row.get("max_age"), 99))
            own_room_rates[age_key] = _number(note[len(OWN_ROOM_RATE_PREFIX):-len(OWN_ROOM_RATE_END)])
        else:
            regular_rows.append(row)
    if regular_rows:
        rows = regular_rows
    elif guide_accommodation:
        raise ValueError("CSV needs guest room rates in addition to guide / driver accommodation.")
    else:
        own_room_rates.clear()

    rows = _split_rate_dates(rows, guide_reference_prices)
    hotel_name = _first_value(rows, "hotel_name")
    location_name = _first_value(rows, "location_name")
    hotel_desc = _first_value(rows, "hotel_desc")
    room_desc, child_occupancy_rates = read_child_occupancy_notes(_first_value(rows, "room_desc"))
    for age_key, percent in own_room_rates.items():
        child_occupancy_rates.setdefault(age_key, {"own_room_pct": percent, "own_room_fixed": None})
    currency = _first_value(rows, "currency") or "USD"
    restricted = _first_value(rows, "inside_restricted_area") or "FALSE"
    ignore_margin = _first_value(rows, "ignore_proposal_margin") or "FALSE"

    date_keys = []
    for row in rows:
        key = (_normalise_date(row.get("start_date")), _normalise_date(row.get("end_date")))
        if key not in date_keys:
            date_keys.append(key)

    room_keys = []
    for row in rows:
        key = (row.get("room_name") or "Room", max(1, _int(row.get("max_cap"), 1)))
        if key not in room_keys:
            room_keys.append(key)

    room_cols = []
    for idx, (room_name, max_cap) in enumerate(room_keys, start=1):
        col_id = f"csv_room_{idx}"
        room_cols.append({
            "colId": col_id,
            "name": room_name,
            "max_cap": max(max_cap, 1),
            "cost_basis": "per_person",
            "sgl_override": 0,
            "sgl_override_type": "usd",
        })

    col_by_room = {(room["name"], room["max_cap"]): room["colId"] for room in room_cols}
    reference_key = guide_accommodation.pop("source_room", None) if guide_accommodation else None
    if reference_key is not None:
        reference_room = next((room for room in room_cols if room["colId"] == col_by_room.get(reference_key)), None)
        if reference_room is None:
            raise ValueError("The guide / driver accommodation reference room is missing from the CSV.")
        reference_room["cost_basis"] = guide_accommodation.pop("source_basis")
        guide_accommodation["room_id"] = reference_room["colId"]
    age_keys = []
    for row in rows:
        key = (_int(row.get("min_age"), 0), _int(row.get("max_age"), 99))
        if key not in age_keys:
            age_keys.append(key)

    adult_key = _choose_adult_key(age_keys)
    adult_rows = []
    by_room_date_age = defaultdict(list)
    exact_prices = {}
    for row in rows:
        dates = (_normalise_date(row.get("start_date")), _normalise_date(row.get("end_date")))
        room_key = (row.get("room_name") or "Room", max(1, _int(row.get("max_cap"), 1)))
        age_key = (_int(row.get("min_age"), 0), _int(row.get("max_age"), 99))
        key = (room_key, dates, age_key)
        amounts = _csv_rate_values(row)
        if key in exact_prices:
            if exact_prices[key] != amounts:
                raise ValueError(f"Conflicting prices for {room_key[0]}, ages {age_key[0]}–{age_key[1]}, on {dates[0]}.")
            continue
        exact_prices[key] = amounts
        by_room_date_age[key].append(row)
        if age_key == adult_key:
            adult_rows.append(row)

    # A season in the rate table represents a unique set of room prices, not a
    # unique date range. Multiple non-contiguous date ranges can therefore map
    # back to the same season (for example: 300, 250, 300 => Season 1, 2, 1).
    price_signature_by_dates = {}
    prices_by_dates = {}
    guide_season_dates = set()
    if guide_accommodation and guide_accommodation["coverage"] == "selected":
        guide_season_dates = {dates for dates in date_keys if guide_rate_covers_period(dates, guide_periods)}
    for dates in date_keys:
        prices = {}
        for room_key in room_keys:
            adult = _first_row(by_room_date_age.get((room_key, dates, adult_key), []))
            if not adult:
                adult = next(
                    (
                        _first_row(by_room_date_age[(room_key, dates, age_key)])
                        for age_key in age_keys
                        if by_room_date_age.get((room_key, dates, age_key))
                    ),
                    None,
                )
            price = _number(adult.get("cost")) if adult else None
            if room_key == reference_key and price is not None:
                if reference_room["cost_basis"] == "per_room":
                    price = round(price * reference_room["max_cap"], 2)
                # Recover the room-table rate before guest-specific festival charges or overrides.
                price = next((base for period, base in guide_reference_prices.items()
                              if guide_rate_covers_period(dates, [period])), price)
            prices[col_by_room[room_key]] = price

        prices_by_dates[dates] = prices
        price_signature_by_dates[dates] = tuple(
            exact_prices.get((room_key, dates, age_key))
            for room_key in room_keys for age_key in age_keys
        ) + (dates in guide_season_dates, prices.get(col_by_room.get(reference_key)))

    season_rows = []
    sid_by_signature = {}
    sid_by_dates = {}
    dates_by_sid = {}
    cost_matrix = {}
    for dates in date_keys:
        signature = price_signature_by_dates[dates]
        sid = sid_by_signature.get(signature)
        if sid is None:
            season_number = len(season_rows) + 1
            sid = f"csv_season_{season_number}"
            sid_by_signature[signature] = sid
            season_rows.append({"sid": sid, "name": f"Season {season_number}"})
            cost_matrix[sid] = prices_by_dates[dates]
            dates_by_sid[sid] = dates
        sid_by_dates[dates] = sid

    date_ranges = [
        {"sid": sid_by_dates[dates], "start": dates[0], "end": dates[1]}
        for dates in date_keys
    ]
    if guide_accommodation:
        if guide_accommodation["coverage"] == "selected":
            guide_accommodation["season_ids"] = list(dict.fromkeys(
                sid_by_dates[dates] for dates in date_keys if dates in guide_season_dates
            ))
        elif guide_accommodation["coverage"] == "exact":
            if reference_key is None:
                (start, end), = set(guide_periods)
            else:
                start = min((first for first, _ in guide_periods), key=_day_number)
                end = max((last for _, last in guide_periods), key=_day_number)
            guide_accommodation.update(start=start, end=end)

    adult_hb = _mode_number(row.get("hb_supplement") for row in adult_rows)
    adult_fb = _mode_number(row.get("fb_supplement") for row in adult_rows)

    for room in room_cols:
        matching = [
            row for row in adult_rows
            if (row.get("room_name") or "Room", max(1, _int(row.get("max_cap"), 1))) == (room["name"], room["max_cap"])
        ]
        sgl = _mode_number(row.get("single_supplement") for row in matching)
        expected_auto = _mode_number(row.get("cost") for row in matching) if room["max_cap"] > 1 else 0
        if sgl and sgl != expected_auto:
            room["sgl_override"] = sgl

    age_bands = []
    for min_age, max_age in age_keys:
        age_key = (min_age, max_age)
        label = "child" if age_key in child_occupancy_rates else _age_label(age_key, adult_key)
        discount, discount_type = _infer_discount(
            rows=rows,
            age_key=(min_age, max_age),
            adult_key=adult_key,
            grouped=by_room_date_age,
        )
        hbfb_mode, child_hb, child_fb = _infer_hbfb_mode(
            rows=rows,
            age_key=(min_age, max_age),
            adult_hb=adult_hb,
            adult_fb=adult_fb,
            label=label,
        )
        age_bands.append({
            "label": label,
            "min_age": min_age,
            "max_age": max_age,
            "discount": discount,
            "discount_type": discount_type,
            "hbfb_mode": hbfb_mode,
            "child_hb": child_hb,
            "child_fb": child_fb,
            "own_room_pct": None,
            "own_room_fixed": None,
            **child_occupancy_rates.get(age_key, {}),
            "notes": "Imported from generated CSV",
        })

    corrections = {}
    gaps = []
    for sid, dates in dates_by_sid.items():
        for room_key, room in zip(room_keys, room_cols):
            col_id = room["colId"]
            for age_key, band in zip(age_keys, age_bands):
                exact = exact_prices.get((room_key, dates, age_key))
                if exact is None:
                    gaps.append({"sid": sid, "col_id": col_id, "min_age": age_key[0], "max_age": age_key[1]})
                    continue
                cost = room_rate_per_person(cost_matrix[sid][col_id], room)
                base_values = base_rate_values(cost, single_supplement_for_room(cost, room), band, adult_hb, adult_fb)
                band_key = age_band_key(band["label"], *age_key)
                for (kind, field), amount in zip(RATE_FIELDS.items(), exact):
                    if amount == base_values[field]:
                        continue
                    key = (col_id, band_key, kind)
                    if key not in corrections:
                        corrections[key] = {
                            "name": f"CSV import • {field.replace('_', ' ').title()} • {room['name']} • Ages {age_key[0]}–{age_key[1]}",
                            "override_type": "season_override", "override_types": [kind], "csv_exact": True,
                            "room_ids": [col_id], "bands": [band_key], "season_amounts": [],
                        }
                    corrections[key]["season_amounts"].append({"season_id": sid, "amount": amount, "amount_type": "usd"})

    year = _year_from_dates(date_ranges)
    return {
        "success": True,
        "source": "csv_import",
        "hotel_name": hotel_name,
        "location_name": location_name,
        "contract_year": year,
        "base_plan": "BB",
        "hotel_desc": hotel_desc,
        "room_desc": room_desc,
        "inside_restricted_area": restricted,
        "ignore_proposal_margin": ignore_margin,
        "notes": "Imported CSV rates. Review the Room Rates and any CSV import overrides in Extra Supplements before exporting.",
        "season_rows": season_rows,
        "room_cols": room_cols,
        "cost_matrix": cost_matrix,
        "date_ranges": date_ranges,
        "age_bands": age_bands,
        "hb_supplement": adult_hb,
        "fb_supplement": adult_fb,
        "single_supplement": _mode_number(row.get("single_supplement") for row in adult_rows),
        "meal_costs": {"breakfast": 0, "lunch": 0, "dinner": 0},
        "extra_supplements": list(corrections.values()),
        "csv_rate_gaps": gaps,
        "guide_accommodation": guide_accommodation,
        "currency": currency,
        "detected_encoding": encoding,
        "import_summary": {
            "rows": row_count,
            "rooms": len(room_cols),
            "date_ranges": len(date_ranges),
            "age_bands": len(age_bands),
            "price_overrides": len(corrections),
        },
    }


def _csv_rate_values(row):
    values = []
    for field in RATE_FIELDS.values():
        value = row.get(field, "").replace(",", "")
        try:
            amount = float(value or ("0" if field != "cost" else ""))
        except ValueError:
            amount = float("nan")
        if not math.isfinite(amount) or (field == "cost" and amount < 0):
            raise ValueError(f"Enter a valid {field.replace('_', ' ')} for {row['room_name']} on {row['start_date']}.")
        values.append(amount)
    return tuple(values)


def _day_number(value):
    return datetime.strptime(_normalise_date(value), "%d/%m/%Y").toordinal()


def _split_rate_dates(rows, extra_periods=()):
    date_cache = {}
    ranges = []
    cuts = {day for first, last in extra_periods for day in (_day_number(first), _day_number(last) + 1)}
    for row in rows:
        keys = (row["start_date"], row["end_date"])
        if keys not in date_cache:
            try:
                start, end = map(_day_number, keys)
            except ValueError as exc:
                raise ValueError(f"Invalid rate dates for {row['room_name']}.") from exc
            if end < start:
                raise ValueError(f"The end date is before the start for {row['room_name']}.")
            date_cache[keys] = (start, end + 1)
            cuts.update((start, end + 1))
        ranges.append(date_cache[keys])
    ordered = sorted(cuts)
    labels = [(date.fromordinal(first).strftime("%d/%m/%Y"), date.fromordinal(stop - 1).strftime("%d/%m/%Y"))
              for first, stop in zip(ordered, ordered[1:])]
    return [{**row, "start_date": labels[index][0], "end_date": labels[index][1]}
            for row, (start, stop) in zip(rows, ranges)
            for index in range(bisect_left(ordered, start), bisect_left(ordered, stop))]


def _read_csv_rows(csv_path):
    last_error = None
    for encoding in CSV_ENCODINGS:
        try:
            with open(csv_path, newline="", encoding=encoding) as f:
                reader = csv.DictReader(f)
                rows = [
                    {k: (v or "").strip() for k, v in row.items()}
                    for row in reader
                ]
            return rows, encoding
        except UnicodeDecodeError as exc:
            last_error = exc
    raise ValueError(f"Could not read CSV encoding: {last_error}")


def _first_value(rows, key):
    return next((row.get(key, "") for row in rows if row.get(key, "")), "")


def _first_row(rows):
    return rows[0] if rows else None


def _int(value, default):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _number(value):
    try:
        return float(Decimal(str(value or "0").replace(",", "")))
    except (InvalidOperation, ValueError):
        return 0.0


def _normalise_date(value):
    value = (value or "").strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(value, fmt).strftime("%d/%m/%Y")
        except ValueError:
            pass
    return value


def _choose_adult_key(age_keys):
    return max(age_keys, key=lambda key: (key[1], key[0]))


def _age_label(age_key, adult_key):
    min_age, max_age = age_key
    if age_key == adult_key:
        return "adult"
    if min_age <= 2 or max_age <= 5:
        return "infant"
    return "child"


def _infer_discount(rows, age_key, adult_key, grouped):
    if age_key == adult_key:
        return 100, "pct"

    ratios = []
    fixed_values = []
    for group_key, age_rows in grouped.items():
        room_key, dates, current_age = group_key
        if current_age != age_key:
            continue
        adult = _first_row(grouped.get((room_key, dates, adult_key), []))
        child = _first_row(age_rows)
        if not child:
            continue
        child_cost = _number(child.get("cost"))
        fixed_values.append(child_cost)
        adult_cost = _number(adult.get("cost")) if adult else 0
        if adult_cost:
            ratios.append(round((child_cost / adult_cost) * 100, 2))

    ratio = _stable_value(ratios)
    if ratio is not None:
        return _clean_number(ratio), "pct"

    fixed = _stable_value(fixed_values)
    if fixed is not None:
        return _clean_number(fixed), "usd"

    return 0, "pct"


def _infer_hbfb_mode(rows, age_key, adult_hb, adult_fb, label):
    if label == "adult":
        return "apply_discount", 0, 0

    pairs = [
        (_number(row.get("hb_supplement")), _number(row.get("fb_supplement")))
        for row in rows
        if (_int(row.get("min_age"), 0), _int(row.get("max_age"), 99)) == age_key
    ]
    pair = _stable_value(pairs)
    if pair is None:
        return "apply_discount", 0, 0
    hb, fb = pair
    if hb == adult_hb and fb == adult_fb:
        return "same_as_adult", 0, 0
    if hb == 0 and fb == 0:
        return "custom", 0, 0
    return "custom", hb, fb


def _mode_number(values):
    nums = [_number(value) for value in values if str(value or "").strip() != ""]
    stable = _stable_value(nums)
    return _clean_number(stable) if stable is not None else 0


def _stable_value(values):
    if not values:
        return None
    counts = Counter(values)
    value, count = counts.most_common(1)[0]
    if count == len(values):
        return value
    if count / len(values) >= 0.8:
        return value
    return None


def _clean_number(value):
    if value is None:
        return 0
    try:
        number = float(value)
    except (TypeError, ValueError):
        return value
    if number.is_integer():
        return int(number)
    return round(number, 2)


def _year_from_dates(date_ranges):
    for item in date_ranges:
        date_value = item.get("start", "")
        try:
            return str(datetime.strptime(date_value, "%d/%m/%Y").year)
        except ValueError:
            pass
    return ""
