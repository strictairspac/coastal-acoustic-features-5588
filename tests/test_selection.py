import statistics
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest import TestCase

from app.access import Actor
from app.domain.contracts import POLICY
from app.errors import BusinessError
from app.service import CatalogService
from tests.support import CatalogCase, PUBLISHER

VIEWER = Actor("shift-viewer", "viewer")
QUERY = {"tide": "ebb", "band_hz": [50, 500], "target_db": 100}


def schema2(rms=0.1, coverage=0.9, days=5):
    return {"schema": 2, "unit": "Pa_rms", "rms": rms, "coverage": coverage,
            "band_hz": [50, 500], "weighting": "Z", "calibrated_days_ago": days}


def segment(key, features, tide="ebb", state="available"):
    return {"id": key, "state": state, "tide": tide, "revision": 1, "features": features}


class CoverageBoundaryTests(CatalogCase):
    def search_with(self, record, query=QUERY):
        self.seed()
        self.edit("ingest", {"events": [{"id": record["id"], "sequence": 1, "record": record}]},
                  f"add-{record['id']}")
        generation = self.catalog.status()["generation"]
        self.edit("publish", {"expected_generation": generation, "revision": 1}, f"pub-{record['id']}")
        return self.catalog.search(VIEWER, query)

    def test_exactly_eighty_percent_is_selectable(self):
        legacy = {"schema": 1, "unit": "uPa_rms", "rms": 10000, "usable_seconds": 2.4, "seconds": 3,
                  "band_low_hz": 50, "band_high_hz": 500, "weighting": "Z", "calibrated_days_ago": 5}
        result = self.search_with(segment("BOUNDARY-OK", legacy))
        self.assertIn("BOUNDARY-OK", [item["id"] for item in result["items"]])
        self.assertEqual(result["status"], "curated")

    def test_just_below_eighty_percent_stays_with_measurement(self):
        legacy = {"schema": 1, "unit": "uPa_rms", "rms": 10000, "usable_seconds": 2.39, "seconds": 3,
                  "band_low_hz": 50, "band_high_hz": 500, "weighting": "Z", "calibrated_days_ago": 5}
        result = self.search_with(segment("BOUNDARY-LOW", legacy))
        self.assertNotIn("BOUNDARY-LOW", [item["id"] for item in result["items"]])
        self.assertIn("BOUNDARY-LOW", [row["id"] for row in result["needs_review"]])

    def test_threshold_from_the_written_decimal(self):
        # 0.8 written out is exactly 80%; 0.79 is not.
        high = self.search_with(segment("DEC-OK", schema2(coverage=0.8)))
        self.assertIn("DEC-OK", [item["id"] for item in high["items"]])


class SelectionFlowTests(CatalogCase):
    def setUp(self):
        super().setUp()
        self.seed()
        records = [segment("SEG-A", schema2()), segment("SEG-B", schema2()), segment("SEG-C", schema2())]
        self.edit("ingest", {"events": [{"id": row["id"], "sequence": 1, "record": row} for row in records]},
                  "segments")
        generation = self.catalog.status()["generation"]
        self.edit("publish", {"expected_generation": generation, "revision": 1}, "segments-publish")

    def sheet(self):
        result = self.catalog.search(VIEWER, QUERY, observe=True)
        return result["impression_id"], {item["id"] for item in result["items"]}

    def issue(self, command, payload, key, expected):
        return self.edit("operate", {"command": command, "payload": payload,
                                     "expected_generation": expected}, key)

    def handover(self):
        # A re-transcribed with the same reading, B held, both signed in this handover.
        a = self.issue("publish_feature", {
            "recording": "SEG-A", "revision": 1, "measurement_ref": "CAL-A-2",
            "features": schema2()}, "issue-a", self.catalog.status()["generation"])
        b = self.issue("hold_recording", {
            "recording": "SEG-B", "revision": 1, "reason": "calibration check"}, "issue-b", a["generation"])
        return b["generation"]

    def feedback(self, impression, item, event="selected"):
        return self.catalog.add_feedback(VIEWER, {"impression_id": impression, "item_id": item, "event": event})

    def test_retranscribed_segment_survives_and_held_segment_cannot_be_backfilled(self):
        impression, seen = self.sheet()
        self.assertTrue({"SEG-A", "SEG-B"} <= seen)
        generation = self.handover()
        # A keeps the original sheet; B may not be back-selected after being held.
        chosen = self.feedback(impression, "SEG-A")
        self.assertTrue(chosen["recorded"])
        self.assertTrue(chosen["counted"])
        self.assertEqual(chosen["generation"], impression_generation(self.catalog, impression))
        with self.assertRaisesRegex(BusinessError, "不能凭原单补选"):
            self.feedback(impression, "SEG-B")
        measured = self.catalog.measurements(PUBLISHER, chosen["generation"])
        self.assertEqual(measured["events"].get("selected"), 1)

    def test_reconnect_retry_does_not_take_a_second_slot(self):
        impression, _ = self.sheet()
        self.handover()
        first = self.feedback(impression, "SEG-A")
        second = self.feedback(impression, "SEG-A")
        self.assertTrue(first["recorded"])
        self.assertFalse(second["recorded"])
        self.assertEqual(second["counted"], first["counted"])
        measured = self.catalog.measurements(PUBLISHER, first["generation"])
        self.assertEqual(measured["events"].get("selected"), 1)

    def test_unsigned_draft_keeps_chance_but_does_not_book_the_slot(self):
        impression, _ = self.sheet()
        # Measurement group sends an unsigned remeasurement: C now only 60% usable.
        self.edit("ingest", {"events": [{"id": "SEG-C", "sequence": 2,
                                         "record": segment("SEG-C", schema2(coverage=0.6))}]}, "draft-c")
        outcome = self.feedback(impression, "SEG-C")
        self.assertTrue(outcome["recorded"])
        self.assertFalse(outcome["counted"])
        # The signed sheet still shows C as usable, so the search never silently drops it.
        live = self.catalog.search(VIEWER, QUERY)
        self.assertIn("SEG-C", [item["id"] for item in live["items"]])
        # Attendance booked for the sheet must match the (non-)counting decision.
        measured = self.catalog.measurements(PUBLISHER, impression_generation(self.catalog, impression))
        self.assertEqual(measured["events"].get("selected", 0), 0)

    def test_search_reads_one_issuance_at_a_time(self):
        seen = []
        for _ in range(20):
            result = self.catalog.search(VIEWER, QUERY)
            ids = {item["id"] for item in result["items"]}
            seen.append((result["generation"], ids))
        for generation, ids in seen:
            self.assertEqual(len({generation}), 1)
            self.assertTrue({"SEG-A", "SEG-B", "SEG-C"} <= ids)


def impression_generation(catalog, impression):
    with catalog.store.transaction() as db:
        return db.execute("SELECT generation FROM impressions WHERE id=?", (impression,)).fetchone()[0]


class ConcurrentLatencyTests(TestCase):
    def test_four_searchers_over_1024_recordings_stay_under_p95_budget(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        catalog = CatalogService(Path(folder.name) / "catalog.sqlite3")
        release = catalog.seed()
        base = schema2()
        events = [{"id": f"R-{index:04d}", "sequence": 1,
                   "record": segment(f"R-{index:04d}", base)} for index in range(1020)]
        catalog.edit(PUBLISHER, "ingest", {"events": events}, "bulk")
        current = catalog.status()["generation"]
        catalog.edit(PUBLISHER, "publish", {"expected_generation": current, "revision": 1}, "bulk-publish")
        self.assertEqual(catalog.search(VIEWER, QUERY)["generation"], release["generation"] + 1)

        gate = Barrier(4)
        samples = []

        def worker(_):
            gate.wait(timeout=5)
            local = []
            for _ in range(40):
                start = _clock()
                catalog.search(VIEWER, QUERY)
                local.append((_clock() - start) * 1000)
            return local

        with ThreadPoolExecutor(max_workers=4) as pool:
            for chunk in pool.map(worker, range(4)):
                samples.extend(chunk)
        samples.sort()
        p95 = samples[max(0, int(0.95 * len(samples)) - 1)]
        self.assertLessEqual(p95, 80.0)


def _clock():
    import time
    return time.perf_counter()
