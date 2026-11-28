"""Rates before seasonal overrides and calendar supplements."""


RATE_FIELDS = {
    "cost": "cost",
    "single_supp": "single_supplement",
    "hb_supp": "hb_supplement",
    "fb_supp": "fb_supplement",
}


def room_rate_per_person(amount, room):
    if room.get("cost_basis", "per_room") == "per_room":
        return round(amount / max(1, int(room.get("max_cap", 1))), 2)
    return amount


def single_supplement_for_room(cost, room):
    override = float(room.get("sgl_override") or 0)
    if override > 0:
        if room.get("sgl_override_type") == "pct":
            return round(cost * override / 100, 2)
        return override
    return cost if int(room.get("max_cap", 1)) > 1 else 0.0


def base_rate_values(cost, single_supplement, band, hb, fb):
    share = float(band.get("discount", 100))
    percentage = band.get("discount_type", "pct") != "usd"
    amount = round(cost * (share / 100) if percentage else share, 2)
    if band.get("label") in ("child", "infant"):
        mode = band.get("hbfb_mode", "apply_discount")
        if mode == "custom":
            hb, fb = float(band.get("child_hb") or 0), float(band.get("child_fb") or 0)
        elif mode != "same_as_adult" and percentage:
            hb, fb = round(hb * (share / 100), 2), round(fb * (share / 100), 2)
    return {"cost": amount, "single_supplement": single_supplement if share else 0.0,
            "hb_supplement": hb, "fb_supplement": fb}


def rate_gap_bands(data):
    gaps = {}
    for entry in data.get("csv_rate_gaps", []):
        gaps.setdefault((entry["sid"], entry["col_id"]), set()).add((entry["min_age"], entry["max_age"]))
    return gaps
