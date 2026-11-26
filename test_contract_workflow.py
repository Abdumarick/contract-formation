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
        self.assertEqual(prices["Triple", "03/12/2027", "0"], (0, 0))
        self.assertEqual(prices["Single", "03/12/2027", "12"], (140, 0))
        preview = self.client.post("/manual/preview?room=triple&date=2027-12-03", json=payload)
        self.assertEqual(preview.status_code, 200, preview.json)
        self.assertEqual([rate["single_supplement"] for rate in preview.json["rates"]], [140, 140, 0])


if __name__ == "__main__":
    unittest.main()
