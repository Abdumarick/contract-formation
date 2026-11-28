import csv
import io
import unittest
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import web_interface as web
from module_12_csv_import import import_generated_csv


class ContractWorkflowTests(unittest.TestCase):
    def setUp(self):
        contexts = ExitStack()
        self.addCleanup(contexts.close)
        directory = contexts.enter_context(TemporaryDirectory(prefix="contract-workflow-"))
        self.root = Path(directory)
        contexts.enter_context(patch.dict(web.app.config, {"OUTPUT_FOLDER": directory, "TESTING": True}))
        contexts.enter_context(patch.object(web, "APP_USERNAME", ""))
        self.client = contexts.enter_context(web.app.test_client())
        self.data = {
            "hotel_name": "Sample lodge",
            "season_rows": [{"sid": "regular", "name": "Regular"}],
            "room_cols": [{"colId": "double", "name": "Double", "max_cap": 2, "cost_basis": "per_person"}],
            "cost_matrix": {"regular": {"double": 200}},
            "date_ranges": [{"sid": "regular", "start": "01/12/2027", "end": "05/12/2027"}],
            "age_bands": [
                {"label": "adult", "min_age": 12, "max_age": 99, "discount": 100},
                {"label": "child", "min_age": 4, "max_age": 11, "discount": 50, "own_room_fixed": 145},
            ],
        }

    def generate(self, **changes):
        result = self.client.post("/manual", json={**self.data, **changes})
        self.assertEqual(result.status_code, 200, result.json)
        return result.json

    def read_csv(self, contract):
        path = f"/download/{contract['output_dir']}/{contract['csv_file']}"
        with self.client.get(path) as response:
            self.assertEqual(response.status_code, 200)
            return list(csv.DictReader(io.StringIO(response.get_data(as_text=True))))

    def test_missing_and_overlapping_rates_are_blocked(self):
        response = self.client.post("/manual", json={**self.data, "cost_matrix": {"regular": {"double": None}}})
        self.assertEqual(response.status_code, 400)
        self.assertEqual((response.json["sid"], response.json["col_id"]), ("regular", "double"))
        overlap = {"sid": "regular", "start": "05/12/2027", "end": "07/12/2027"}
        response = self.client.post("/manual", json={**self.data, "date_ranges": [*self.data["date_ranges"], overlap]})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json["field"], "date_ranges")
        self.assertEqual(response.json["index"], 1)
        rows = self.read_csv(self.generate(cost_matrix={"regular": {"double": 0}}))
        self.assertTrue(all(float(row["cost"]) == 0 for row in rows))

    def test_simultaneous_timestamp_and_failed_revision_keep_previous_contracts(self):
        stamp = web.datetime(2027, 1, 1, 13, 0, 0)
        with patch.object(web, "datetime", wraps=web.datetime) as clock:
            clock.now.return_value = stamp
            original = self.generate()
            other = self.generate(hotel_name="Another lodge")
        self.assertNotEqual(original["output_dir"], other["output_dir"])
        entry_url = f"/api/contracts/{original['output_dir']}/entry_data"
        with patch.object(web, "_write_active_meta", side_effect=PermissionError("simulated failure")):
            with self.assertLogs(web.app.logger.name, level="ERROR"):
                result = self.client.post("/manual", json={
                    **self.data, "hotel_name": "Interrupted save", "save_to_output_dir": original["output_dir"],
                })
        self.assertEqual(result.status_code, 500)
        self.assertEqual(self.client.get(entry_url).json["hotel_name"], "Sample lodge")
        self.assertEqual(self.read_csv(original)[0]["hotel_name"], "Sample lodge")
        revision = self.generate(hotel_name="Updated lodge", save_to_output_dir=original["output_dir"])
        self.assertEqual(self.client.get(entry_url).json["hotel_name"], "Updated lodge")
        self.assertEqual(self.read_csv(revision)[0]["hotel_name"], "Updated lodge")
        self.assertEqual(self.read_csv(original)[0]["hotel_name"], "Sample lodge")

    def test_csv_import_preserves_irregular_amounts_and_unavailable_rooms(self):
        festival = {"override_type": "date_add", "start": "2027-12-03",
                    "band_amounts": {"adult_12_99": 70, "child_4_11": 20}}
        rows = self.read_csv(self.generate(extra_supplements=[festival]))
        sparse = next(row for row in rows if row["min_age"] == "12" and row["start_date"] == "03/12/2027")
        rows.append({**sparse, "room_name": "Limited Room"})
        source = self.root / "sample.csv"
        with source.open("w", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, fieldnames=web.CSV_COLUMNS)
            writer.writeheader()
            writer.writerows(rows)
        imported = import_generated_csv(source)
        self.assertTrue(imported["extra_supplements"])
        self.assertTrue(imported["csv_rate_gaps"])
        exported = self.read_csv(self.generate(**imported))
        def rates(items):
            fields = ("cost", "single_supplement", "hb_supplement", "fb_supplement")
            return {
                (row["room_name"], row["min_age"], row["start_date"], row["end_date"]):
                tuple(float(row[field]) for field in fields) for row in items
            }
        self.assertEqual(rates(exported), rates(rows))

    def test_preview_is_read_only_and_matches_export(self):
        festival = {"override_type": "date_add", "start": "2027-12-03",
                    "band_amounts": {"adult_12_99": 70, "child_4_11": 20}}
        payload = {**self.data, "extra_supplements": [festival]}
        response = self.client.post("/manual/preview?room=double&date=2027-12-03", json=payload)
        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual(list(self.root.iterdir()), [])
        preview = {row["label"]: (row["base"], row["festival"], row["final"]) for row in response.json["rates"]}
        self.assertEqual(preview, {"adult": (200, 70, 270), "child": (100, 20, 120)})
        exported = self.read_csv(self.generate(extra_supplements=[festival]))
        self.assertEqual(
            {float(row["cost"]) for row in exported if row["start_date"] == "03/12/2027"},
            {270, 120},
        )
        self.assertEqual(self.client.post("/manual/preview?room=double&date=2027-12-07", json=payload).json["rates"], [])

    def test_stay_preview_uses_csv_rates_across_seasons_and_excludes_checkout(self):
        payload = {
            **self.data,
            "season_rows": [*self.data["season_rows"], {"sid": "peak", "name": "Peak"}],
            "cost_matrix": {**self.data["cost_matrix"], "peak": {"double": 240}},
            "date_ranges": [
                {"sid": "regular", "start": "01/12/2027", "end": "02/12/2027"},
                {"sid": "peak", "start": "03/12/2027", "end": "05/12/2027"},
            ],
            "extra_supplements": [{
                "override_type": "date_add", "start": "2027-12-03",
                "band_amounts": {"adult_12_99": 70, "child_4_11": 20},
            }],
        }
        route = "/manual/preview?room=double&check_in=2027-12-02&check_out=2027-12-05"
        response = self.client.post(route, json=payload)
        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertEqual(response.json["nights"], 3)
        periods = response.json["periods"]
        self.assertEqual([period["start"] for period in periods], ["2027-12-02", "2027-12-03", "2027-12-04"])
        self.assertEqual([period["nights"] for period in periods], [1, 1, 1])
        self.assertEqual([rate["festival"] for rate in periods[1]["rates"]], [70, 20])
        exported = self.read_csv(self.generate(**payload))
        for period in periods:
            night = web.date.fromisoformat(period["start"])
            csv_rates = {int(row["min_age"]): float(row["cost"]) for row in exported
                         if web.datetime.strptime(row["start_date"], "%d/%m/%Y").date() <= night
                         <= web.datetime.strptime(row["end_date"], "%d/%m/%Y").date()}
            self.assertEqual({rate["min_age"]: rate["final"] for rate in period["rates"]}, csv_rates)

    def test_stay_preview_marks_unpriced_nights_and_age_bands(self):
        payload = {
            **self.data,
            "date_ranges": [
                {"sid": "regular", "start": "02/12/2027", "end": "03/12/2027"},
                {"sid": "regular", "start": "05/12/2027", "end": "05/12/2027"},
            ],
            "csv_rate_gaps": [{"sid": "regular", "col_id": "double", "min_age": 4, "max_age": 11}],
        }
        route = "/manual/preview?room=double&check_in=2027-12-01&check_out="
        response = self.client.post(route + "2027-12-07", json=payload)
        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual(response.json["nights"], 6)
        periods = response.json["periods"]
        self.assertEqual([period["nights"] for period in periods], [1, 2, 1, 1, 1])
        self.assertEqual([[rate["label"] for rate in period["rates"]] for period in periods],
                         [[], ["adult"], [], ["adult"], []])
        invalid = self.client.post(route + "2027-12-01", json=payload)
        self.assertEqual(invalid.status_code, 400)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_festival_increases_applicable_single_supplement(self):
        payload = {
            **self.data,
            "room_cols": [
                {"colId": "triple", "name": "Triple", "max_cap": 3, "cost_basis": "per_person"},
                {"colId": "solo", "name": "Single", "max_cap": 1, "cost_basis": "per_person"},
            ],
            "cost_matrix": {"regular": {"triple": 120, "solo": 120}},
            "age_bands": [*self.data["age_bands"], {"label": "infant", "min_age": 0, "max_age": 3, "discount": 0}],
            "extra_supplements": [{
                "override_type": "date_add", "start": "2027-12-03",
                "band_amounts": {"adult_12_99": 20, "child_4_11": 20},
            }],
        }
        rows = self.read_csv(self.generate(**payload))
        prices = {(row["room_name"], row["start_date"], row["min_age"]):
                  (float(row["cost"]), float(row["single_supplement"])) for row in rows}
        self.assertEqual(prices["Triple", "01/12/2027", "12"], (120, 120))
        self.assertEqual(prices["Triple", "03/12/2027", "12"], (140, 140))
        self.assertEqual(prices["Triple", "03/12/2027", "4"], (80, 140))
        infant = [row for row in rows if row["room_name"] == "Triple" and row["min_age"] == "0"]
        self.assertEqual([(row["start_date"], row["end_date"], float(row["cost"]),
                           float(row["single_supplement"])) for row in infant], [("01/12/2027", "05/12/2027", 0, 0)])
        self.assertEqual(prices["Single", "03/12/2027", "12"], (140, 0))
        preview = self.client.post("/manual/preview?room=triple&date=2027-12-03", json=payload)
        self.assertEqual(preview.status_code, 200, preview.json)
        self.assertEqual([rate["single_supplement"] for rate in preview.json["rates"]], [140, 140, 0])

    def test_festival_crosses_seasons_and_splits_only_changed_rates(self):
        payload = {
            **self.data,
            "season_rows": [{"sid": "low", "name": "Low"}, {"sid": "high", "name": "High"}],
            "room_cols": [*self.data["room_cols"],
                          {"colId": "twin", "name": "Twin", "max_cap": 2, "cost_basis": "per_person"}],
            "cost_matrix": {"low": {"double": 120, "twin": 100}, "high": {"double": 150, "twin": 130}},
            "date_ranges": [
                {"sid": "low", "start": "01/01/2026", "end": "31/03/2026"},
                {"sid": "high", "start": "01/04/2026", "end": "31/05/2026"},
                {"sid": "low", "start": "01/05/2026", "end": "01/07/2026"},
            ],
            "extra_supplements": [{
                "name": "Festival", "override_type": "date_add", "start": "2026-01-01", "end": "2026-04-30",
                "room_scope": "selected", "room_ids": ["double"], "band_amounts": {"adult_12_99": 20},
            }],
        }
        overlap = self.client.post("/manual", json=payload)
        self.assertEqual(overlap.status_code, 400, overlap.json)
        self.assertEqual(overlap.json["index"], 2)
        self.assertIn("High and Low overlap on 01/05/2026 to 31/05/2026", overlap.json["error"])

        payload["date_ranges"][2]["start"] = "01/06/2026"
        rows = self.read_csv(self.generate(**payload))

        def rates(room, min_age):
            return [(row["start_date"], row["end_date"], float(row["cost"]), float(row["single_supplement"]))
                    for row in rows if row["room_name"] == room and row["min_age"] == min_age]

        self.assertEqual(rates("Double", "12"), [
            ("01/01/2026", "31/03/2026", 140, 140),
            ("01/04/2026", "30/04/2026", 170, 170),
            ("01/05/2026", "31/05/2026", 150, 150),
            ("01/06/2026", "01/07/2026", 120, 120),
        ])
        self.assertEqual(rates("Double", "4"), [
            ("01/01/2026", "31/03/2026", 60, 120),
            ("01/04/2026", "31/05/2026", 75, 150),
            ("01/06/2026", "01/07/2026", 60, 120),
        ])
        self.assertEqual(rates("Twin", "12"), [
            ("01/01/2026", "31/03/2026", 100, 100),
            ("01/04/2026", "31/05/2026", 130, 130),
            ("01/06/2026", "01/07/2026", 100, 100),
        ])
        for night, expected in (("2026-03-31", 140), ("2026-04-30", 170), ("2026-05-01", 150)):
            response = self.client.post(f"/manual/preview?room=double&date={night}", json=payload)
            self.assertEqual(response.status_code, 200, response.json)
            self.assertEqual(response.json["rates"][0]["final"], expected)

    def test_full_year_supplement_preserves_ranges_and_reports_coverage_gaps(self):
        payload = {
            **self.data,
            "date_ranges": [
                {"sid": "regular", "start": "01/01/2026", "end": "30/06/2026"},
                {"sid": "regular", "start": "01/07/2026", "end": "31/12/2026"},
            ],
            "extra_supplements": [{
                "name": "Annual supplement", "override_type": "date_add", "start": "2026-01-01", "end": "2026-12-31",
                "band_amounts": {"adult_12_99": 25, "child_4_11": 10},
            }],
        }
        rows = self.read_csv(self.generate(**payload))
        self.assertEqual(len(rows), 4)
        self.assertEqual([(row["start_date"], row["end_date"], float(row["cost"])) for row in rows], [
            ("01/01/2026", "30/06/2026", 225), ("01/01/2026", "30/06/2026", 110),
            ("01/07/2026", "31/12/2026", 225), ("01/07/2026", "31/12/2026", 110),
        ])
        payload["date_ranges"][1]["start"] = "02/07/2026"
        gap = self.client.post("/manual", json=payload)
        self.assertEqual(gap.status_code, 400, gap.json)
        self.assertIn("Annual supplement covers 01/07/2026, which has no season rate", gap.json["error"])

    def test_festival_can_use_multiple_seasons_without_manual_dates(self):
        dates = [
            {"sid": season, "start": f"{day:02}/12/2027", "end": f"{day:02}/12/2027"}
            for day, season in enumerate(("regular", "peak", "closed", "regular"), start=1)
        ]
        festival = {"override_type": "date_add", "coverage": "selected", "season_ids": ["regular", "peak"],
                    "band_amounts": {"adult_12_99": 20}}
        payload = {
            **self.data,
            "season_rows": [*self.data["season_rows"], {"sid": "peak", "name": "Peak"}, {"sid": "closed", "name": "Other"}],
            "cost_matrix": {"regular": {"double": 200}, "peak": {"double": 240}, "closed": {"double": 150}},
            "date_ranges": dates, "extra_supplements": [festival],
        }
        rows = self.read_csv(self.generate(**payload))
        self.assertEqual([float(row["cost"]) for row in rows if row["min_age"] == "12"], [220, 260, 150, 220])
        festival["season_ids"] = []
        rejected = self.client.post("/manual", json=payload)
        self.assertEqual(rejected.status_code, 400, rejected.json)
        self.assertEqual(rejected.json["field"], "extra_supplements")

    def test_festival_can_follow_selected_date_range_rows(self):
        ranges = [
            {"range_id": "first-low", "sid": "regular", "start": "01/12/2027", "end": "05/12/2027"},
            {"range_id": "second-low", "sid": "regular", "start": "12/12/2027", "end": "18/12/2027"},
            {"range_id": "peak", "sid": "high", "start": "24/12/2027", "end": "26/12/2027"},
        ]
        payload = {
            **self.data,
            "season_rows": [*self.data["season_rows"], {"sid": "high", "name": "High"}],
            "cost_matrix": {**self.data["cost_matrix"], "high": {"double": 240}},
            "date_ranges": ranges,
            "extra_supplements": [{
                "override_type": "date_add", "coverage": "ranges", "range_ids": ["second-low", "peak"],
                "band_amounts": {"adult_12_99": 20},
            }],
        }
        rows = self.read_csv(self.generate(**payload))
        self.assertEqual([(row["start_date"], row["end_date"], float(row["cost"]))
                          for row in rows if row["min_age"] == "12"],
                         [("01/12/2027", "05/12/2027", 200), ("12/12/2027", "18/12/2027", 220),
                          ("24/12/2027", "26/12/2027", 260)])
        ranges[1]["end"] = "19/12/2027"
        preview = self.client.post("/manual/preview?room=double&date=2027-12-19", json=payload)
        self.assertEqual(preview.status_code, 200, preview.json)
        self.assertEqual(preview.json["rates"][0]["festival"], 20)
        payload["date_ranges"] = [ranges[0], ranges[2]]
        missing = self.client.post("/manual", json=payload)
        self.assertEqual(missing.status_code, 400, missing.json)
        self.assertEqual(missing.json["field"], "extra_supplements")

    def test_guide_percentage_uses_room_table_rates_and_survives_csv_import(self):
        guide = {"price_type": "percent", "room_id": "double", "amount": 12.5, "basis": "group", "group_count": 2,
                 "coverage": "exact", "start": "2027-12-02", "end": "2027-12-05"}
        payload = {
            **self.data,
            "season_rows": [*self.data["season_rows"], {"sid": "peak", "name": "Peak"}],
            "room_cols": [{**self.data["room_cols"][0], "cost_basis": "per_room"}],
            "cost_matrix": {"regular": {"double": 300}, "peak": {"double": 400}},
            "date_ranges": [
                {"sid": "regular", "start": "01/12/2027", "end": "03/12/2027"},
                {"sid": "peak", "start": "04/12/2027", "end": "06/12/2027"},
            ],
            "extra_supplements": [{"override_type": "date_add", "start": "2027-12-03",
                                   "band_amounts": {"adult_12_99": 20}}],
            "guide_accommodation": guide,
        }
        rows = self.read_csv(self.generate(**payload))

        def nightly(items):
            rates = {}
            for row in items:
                first, last = (web.datetime.strptime(row[field], "%d/%m/%Y").toordinal()
                               for field in ("start_date", "end_date"))
                for night in range(first, last + 1):
                    rates[row["room_name"], row["min_age"], night] = tuple(
                        float(row[field]) for field in ("cost", "single_supplement", "hb_supplement", "fb_supplement"))
            return rates

        guide_rows = [row for row in rows if row["room_name"] == web.GUIDE_ACCOMMODATION_NAME]
        self.assertEqual([(row["start_date"], row["end_date"], float(row["cost"])) for row in guide_rows],
                         [("02/12/2027", "03/12/2027", 75), ("04/12/2027", "05/12/2027", 100)])
        source = self.root / "guide.csv"
        with source.open("w", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, fieldnames=web.CSV_COLUMNS)
            writer.writeheader()
            writer.writerows(rows)
        imported = import_generated_csv(source)
        imported_guide = imported["guide_accommodation"]
        self.assertEqual(imported_guide["room_id"], imported["room_cols"][0]["colId"])
        self.assertEqual(imported["room_cols"][0]["cost_basis"], "per_room")
        self.assertEqual(imported_guide["price_type"], "percent")
        self.assertEqual(imported_guide["amount"], 12.5)
        self.assertEqual(nightly(self.read_csv(self.generate(**imported))), nightly(rows))
        guide["start"] = "2027-11-30"
        rejected = self.client.post("/manual", json=payload)
        self.assertEqual(rejected.status_code, 400, rejected.json)
        self.assertIn("30/11/2027", rejected.json["error"])

    def test_legacy_fixed_guide_price_still_allows_independent_dates(self):
        rows = self.read_csv(self.generate(guide_accommodation={
            "amount": 25, "basis": "group", "group_count": 2, "coverage": "exact",
            "start": "2027-11-29", "end": "2027-12-02",
        }))
        guide = next(row for row in rows if row["room_name"] == web.GUIDE_ACCOMMODATION_NAME)
        self.assertEqual((guide["start_date"], guide["end_date"], float(guide["cost"])),
                         ("29/11/2027", "02/12/2027", 50))


if __name__ == "__main__":
    unittest.main()
