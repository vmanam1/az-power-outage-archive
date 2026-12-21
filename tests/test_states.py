import json
import os
import tempfile
import unittest
from unittest.mock import patch

from dashboard.archive_reader import scan_archive
from dashboard.cache import global_cache
from dashboard.geo import nearest_place
from scripts import build_static
from scripts.utils import (
    PROVIDER_STATES,
    filter_snapshot_to_state,
    format_iso_utc,
    format_local_epoch,
    format_local_time,
    is_in_state,
    state_for,
)

LOS_ANGELES = (34.0522, -118.2437)
SAN_FRANCISCO = (37.7749, -122.4194)
ALBUQUERQUE = (35.0844, -106.6504)
PHOENIX = (33.4484, -112.0740)
RENO_NV = (39.5296, -119.8138)        # inside California's loose box
EL_PASO_TX = (31.7619, -106.4850)    # inside New Mexico's loose box
AMARILLO_TX = (35.2220, -101.8313)
DURANGO_CO = (37.2753, -107.8801)
PORTLAND_OR = (45.5152, -122.6784)


def _snapshot(provider, outages, scraped_at="2026-12-04 12:00:00 MST"):
    return {
        "metadata": {
            "provider": provider.upper(),
            "scraped_at": scraped_at,
            "source": "Mock",
            "scraper_version": "1.0.0",
        },
        "summary": {
            "outage_count": len(outages),
            "customers_affected": sum(o["customers"] for o in outages),
        },
        "outages": outages,
    }


def _outage(point, customers=5):
    return {"latitude": point[0], "longitude": point[1], "customers": customers,
            "start_time": "2026-12-04 11:00:00 MST"}


class StateTableTests(unittest.TestCase):
    def test_new_providers_have_their_states(self):
        for name, state in (("pge", "CA"), ("sce", "CA"), ("sdge", "CA"),
                            ("ladwp", "CA"), ("pnm", "NM"), ("aps", "AZ")):
            self.assertEqual(state_for(name), state)

    def test_unknown_providers_default_to_arizona(self):
        self.assertEqual(state_for("somefutureco"), "AZ")
        self.assertEqual(state_for(None), "AZ")

    def test_every_provider_in_the_run_has_a_state(self):
        from scripts import run

        with patch.object(run, "run_providers") as run_providers:
            run.main()
        names = [p.name for p in run_providers.call_args[0][0]]
        self.assertEqual(len(names), 16)
        self.assertEqual(sorted(names), sorted(PROVIDER_STATES))


class StateBoundsTests(unittest.TestCase):
    def test_points_fall_in_their_own_state(self):
        self.assertTrue(is_in_state(*LOS_ANGELES, "CA"))
        self.assertTrue(is_in_state(*SAN_FRANCISCO, "CA"))
        self.assertTrue(is_in_state(*ALBUQUERQUE, "NM"))
        self.assertTrue(is_in_state(*PHOENIX, "AZ"))

    def test_points_outside_the_state_are_rejected(self):
        self.assertFalse(is_in_state(*PHOENIX, "CA"))
        self.assertFalse(is_in_state(*LOS_ANGELES, "AZ"))
        self.assertFalse(is_in_state(*AMARILLO_TX, "NM"))
        self.assertFalse(is_in_state(*DURANGO_CO, "NM"))
        self.assertFalse(is_in_state(*PORTLAND_OR, "CA"))
        self.assertFalse(is_in_state(*ALBUQUERQUE, "AZ"))

    def test_loose_boxes_are_by_design(self):
        # Documented in scripts/utils.py: no tracked utility serves these.
        self.assertTrue(is_in_state(*RENO_NV, "CA"))
        self.assertTrue(is_in_state(*EL_PASO_TX, "NM"))

    def test_unknown_state_and_bad_values(self):
        self.assertFalse(is_in_state(*PHOENIX, "TX"))
        self.assertFalse(is_in_state(None, -118.0, "CA"))
        self.assertFalse(is_in_state(True, -118.0, "CA"))

    def test_filter_keeps_only_the_providers_state(self):
        data = _snapshot("pnm", [_outage(ALBUQUERQUE, 10), _outage(AMARILLO_TX, 7)])
        filtered, dropped, dropped_customers = filter_snapshot_to_state(data, "NM")
        self.assertEqual((dropped, dropped_customers), (1, 7))
        self.assertEqual(filtered["summary"], {"outage_count": 1, "customers_affected": 10})


class TimeConversionTests(unittest.TestCase):
    def test_iso_utc_strings(self):
        self.assertEqual(format_iso_utc("2026-12-04T16:46Z"), "2026-12-04 09:46:00 MST")
        self.assertEqual(format_iso_utc("2026-12-04T20:00:00Z"), "2026-12-04 13:00:00 MST")
        self.assertEqual(format_iso_utc("2026-07-01T20:00:00.123Z"), "2026-07-01 13:00:00 MST")
        self.assertEqual(format_iso_utc("2026-12-04T13:00:00-07:00"), "2026-12-04 13:00:00 MST")
        self.assertIsNone(format_iso_utc("ETR-NULL"))
        self.assertIsNone(format_iso_utc(None))

    def test_pacific_text_follows_daylight_saving(self):
        # Winter: PST (UTC-8) is one hour behind MST.
        self.assertEqual(
            format_local_time("12/04/2026 15:00", "%m/%d/%Y %H:%M", "America/Los_Angeles"),
            "2026-12-04 16:00:00 MST",
        )
        # Summer: PDT (UTC-7) equals MST.
        self.assertEqual(
            format_local_time("07/04/2026 15:00", "%m/%d/%Y %H:%M", "America/Los_Angeles"),
            "2026-07-04 15:00:00 MST",
        )
        self.assertIsNone(format_local_time("soon", "%m/%d/%Y %H:%M", "America/Los_Angeles"))

    def test_local_wall_time_stored_as_epoch(self):
        # 1796376431000 reads 2026-12-04 09:27:11 in UTC; it is really Pacific.
        self.assertEqual(
            format_local_epoch(1796376431000, "America/Los_Angeles"),
            "2026-12-04 10:27:11 MST",
        )
        self.assertIsNone(format_local_epoch(None, "America/Los_Angeles"))


class DashboardStateTests(unittest.TestCase):
    def setUp(self):
        global_cache.clear()

    def _write(self, root, provider, data, name="2026-12-04_12-00.json"):
        folder = os.path.join(root, provider)
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, name), "w", encoding="utf-8") as f:
            json.dump(data, f)

    def test_reader_keeps_each_provider_in_its_own_state(self):
        with tempfile.TemporaryDirectory() as root:
            self._write(root, "pge", _snapshot("pge", [_outage(SAN_FRANCISCO), _outage(PHOENIX)]))
            self._write(root, "aps", _snapshot("aps", [_outage(PHOENIX), _outage(LOS_ANGELES)]))
            snapshots, stats = scan_archive(root)

        by_provider = {s["provider"]: s for s in snapshots}
        self.assertEqual(len(by_provider["pge"]["outages"]), 1)
        self.assertAlmostEqual(by_provider["pge"]["outages"][0]["latitude"], SAN_FRANCISCO[0])
        self.assertEqual(len(by_provider["aps"]["outages"]), 1)
        self.assertAlmostEqual(by_provider["aps"]["outages"][0]["latitude"], PHOENIX[0])
        self.assertEqual(stats.out_of_state, 2)

    def test_place_names_come_from_the_providers_state(self):
        self.assertEqual(nearest_place(33.57215, -112.09013), "Phoenix")
        self.assertEqual(nearest_place(33.57215, -112.09013, "AZ"), "Phoenix")
        # No California list ships yet, so no Arizona name leaks across the
        # border (Needles, CA is near Bullhead City, AZ).
        self.assertIsNone(nearest_place(34.8481, -114.6141, "CA"))


class PublishedStatesTests(unittest.TestCase):
    def setUp(self):
        global_cache.clear()

    def _archive(self, root):
        for provider, point in (("aps", PHOENIX), ("pge", SAN_FRANCISCO), ("pnm", ALBUQUERQUE)):
            folder = os.path.join(root, provider)
            os.makedirs(folder)
            with open(os.path.join(folder, "2026-12-04_12-00.json"), "w", encoding="utf-8") as f:
                json.dump(_snapshot(provider, [_outage(point)]), f)

    def _metadata(self, out):
        with open(os.path.join(out, "metadata.json"), encoding="utf-8") as f:
            return json.load(f)

    def test_default_publishes_arizona_only(self):
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as out:
            self._archive(os.path.join(root, "data"))
            count, _, _ = build_static.build(os.path.join(root, "data"), out)
            self.assertEqual(count, 1)
            meta = self._metadata(out)
            self.assertEqual(meta["providers"], ["aps"])
            self.assertEqual(meta["snapshot_count"], 1)

    def test_listed_states_are_published(self):
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as out:
            self._archive(os.path.join(root, "data"))
            count, _, _ = build_static.build(os.path.join(root, "data"), out, ["AZ", "CA", "NM"])
            self.assertEqual(count, 3)
            self.assertEqual(self._metadata(out)["providers"], ["aps", "pge", "pnm"])

    def test_state_list_parsing(self):
        self.assertEqual(build_static.parse_states(" az, ca ,NM"), ["AZ", "CA", "NM"])
        with self.assertRaises(SystemExit):
            build_static.parse_states("AZ,TX")
        with self.assertRaises(SystemExit):
            build_static.parse_states("")

    def test_environment_variable_sets_the_default(self):
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as out:
            self._archive(os.path.join(root, "data"))
            with patch.dict(os.environ, {"PUBLISHED_STATES": "AZ,NM"}), \
                    patch("builtins.print"):
                build_static.main(["--data", os.path.join(root, "data"), "--out", out])
            self.assertEqual(self._metadata(out)["providers"], ["aps", "pnm"])


class PerStateFilesTests(unittest.TestCase):
    """The per-state layout the website reads once several states are published."""

    def setUp(self):
        global_cache.clear()

    def _write(self, root, provider, stamp, outages):
        folder = os.path.join(root, provider)
        os.makedirs(folder, exist_ok=True)
        scraped = f"{stamp[:10]} {stamp[11:13]}:{stamp[14:16]}:00 MST"
        with open(os.path.join(folder, f"{stamp}.json"), "w", encoding="utf-8") as f:
            json.dump(_snapshot(provider, outages, scraped_at=scraped), f)

    def _archive(self, root):
        # Arizona since November; California and New Mexico since Dec 2.
        self._write(root, "aps", "2026-11-20_12-00", [_outage(PHOENIX)])
        for day in ("02", "03", "04"):
            self._write(root, "aps", f"2026-12-{day}_12-00", [_outage(PHOENIX)])
            self._write(root, "pge", f"2026-12-{day}_12-00", [_outage(SAN_FRANCISCO, 40)])
            self._write(root, "pnm", f"2026-12-{day}_12-00", [_outage(ALBUQUERQUE, 3)])

    def _json(self, out, name):
        with open(os.path.join(out, name), encoding="utf-8") as f:
            return json.load(f)

    def test_each_state_gets_its_own_month_files(self):
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as out:
            self._archive(root)
            build_static.build(root, out, ["AZ", "CA", "NM"])
            self.assertEqual(sorted(os.listdir(os.path.join(out, "months"))), [
                "2026-11.json", "2026-12.ca.w1.json", "2026-12.json", "2026-12.nm.json",
            ])
            arizona = self._json(out, "months/2026-12.json")
            self.assertEqual({s["p"] for s in arizona["snapshots"]}, {"aps"})
            self.assertEqual({s["p"] for s in self._json(out, "months/2026-12.ca.w1.json")["snapshots"]}, {"pge"})
            states = {"aps": "AZ", "pge": "CA", "pnm": "NM"}
            self.assertEqual(self._json(out, "index.json")["provider_states"], states)
            self.assertEqual(self._json(out, "metadata.json")["provider_states"], states)
            self.assertEqual(self._json(out, "index.json")["months"], ["2026-11", "2026-12"])
            self.assertEqual(self._json(out, "index.json")["weekly_states"], ["CA"])

    def test_state_summaries(self):
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as out:
            self._archive(root)
            build_static.build(root, out, ["AZ", "CA", "NM"])
            summary = self._json(out, "public-summary.json")
        self.assertEqual(list(summary["states"]), ["AZ", "CA", "NM"])
        ca = summary["states"]["CA"]
        self.assertEqual(ca["name"], "California")
        self.assertEqual(ca["now"], {"outages": 1, "customers": 40})
        self.assertNotIn("v", ca)
        # Collected since Dec 2: the trend starts on the first whole day.
        self.assertEqual((ca["trend"]["start"], ca["trend"]["end"]), ("2026-12-03", "2026-12-03"))
        self.assertEqual(len(ca["trend"]["daily"]), 1)
        # Each state's window starts on its own first whole day (Arizona: Nov 21);
        # the site-wide trend keeps the full 90 days.
        self.assertEqual(summary["states"]["AZ"]["trend"]["start"], "2026-11-21")
        self.assertEqual(len(summary["trend"]["daily"]), 90)
        self.assertEqual(summary["now"]["customers"], sum(b["now"]["customers"] for b in summary["states"].values()))
        # Still the public file: no utility is named.
        text = json.dumps(summary).lower()
        for provider in ("aps", "pge", "pnm"):
            self.assertNotIn(f'"{provider}"', text)

    def test_one_state_keeps_the_original_layout(self):
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as out:
            self._archive(root)
            build_static.build(root, out, ["AZ", "CA", "NM"])
            build_static.build(root, out, ["AZ"])   # back to Arizona only
            self.assertEqual(sorted(os.listdir(os.path.join(out, "months"))), ["2026-11.json", "2026-12.json"])
            self.assertNotIn("provider_states", self._json(out, "index.json"))
            self.assertNotIn("weekly_states", self._json(out, "index.json"))
            self.assertNotIn("provider_states", self._json(out, "metadata.json"))
            self.assertNotIn("states", self._json(out, "public-summary.json"))

    def test_a_single_other_state_uses_suffixed_files(self):
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as out:
            self._archive(root)
            build_static.build(root, out, ["CA"])
            self.assertEqual(os.listdir(os.path.join(out, "months")), ["2026-12.ca.w1.json"])
            # The site needs the state list to find the files, even for one state.
            self.assertEqual(self._json(out, "index.json")["provider_states"], {"pge": "CA"})
            self.assertEqual(self._json(out, "index.json")["weekly_states"], ["CA"])

    def test_collection_file_for_the_admin_page(self):
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as out:
            self._archive(root)
            # The same outage seen in two snapshots counts once.
            self._write(root, "aps", "2026-12-05_12-00", [_outage(PHOENIX), _outage((32.2226, -110.9747))])
            build_static.build(root, out, ["AZ", "CA", "NM"])
            collection = self._json(out, "collection.json")["providers"]
            self.assertEqual(list(collection), ["aps", "pge", "pnm"])
            aps = collection["aps"]
            self.assertEqual(aps["state"], "AZ")
            self.assertEqual((aps["first"][:10], aps["last"][:10]), ("2026-11-20", "2026-12-05"))
            self.assertEqual(aps["snapshots"], 5)
            self.assertEqual(aps["outages"], 2)
            size = sum(os.path.getsize(os.path.join(root, "aps", n)) for n in os.listdir(os.path.join(root, "aps")))
            self.assertEqual(aps["bytes"], size)
            self.assertEqual(collection["pge"]["state"], "CA")
            # Written for Arizona alone too.
            build_static.build(root, out, ["AZ"])
            self.assertEqual(list(self._json(out, "collection.json")["providers"]), ["aps"])

    def test_new_mexico_is_not_split(self):
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as out:
            self._archive(root)
            build_static.build(root, out, ["NM"])
            self.assertEqual(os.listdir(os.path.join(out, "months")), ["2026-12.nm.json"])
            self.assertNotIn("weekly_states", self._json(out, "index.json"))

    def test_week_of_month(self):
        cases = {1: 1, 7: 1, 8: 2, 14: 2, 15: 3, 21: 3, 22: 4, 28: 4, 29: 4, 31: 4}
        for day, week in cases.items():
            self.assertEqual(build_static.week_of_month(day), week, day)

    def test_california_is_split_into_weeks(self):
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as out:
            self._write(root, "aps", "2026-12-01_12-00", [_outage(PHOENIX)])
            stamps = ["2026-12-07_23-07", "2026-12-08_00-07", "2026-12-21_23-07",
                      "2026-12-22_00-07", "2026-12-31_23-07", "2027-01-01_00-07"]
            for stamp in stamps:
                self._write(root, "pge", stamp, [_outage(SAN_FRANCISCO, 40)])
            build_static.build(root, out, ["AZ", "CA"])
            self.assertEqual(sorted(os.listdir(os.path.join(out, "months"))), [
                "2026-12.ca.w1.json", "2026-12.ca.w2.json", "2026-12.ca.w3.json",
                "2026-12.ca.w4.json", "2026-12.json", "2027-01.ca.w1.json",
            ])
            week4 = self._json(out, "months/2026-12.ca.w4.json")
            self.assertEqual((week4["month"], week4["week"]), ("2026-12", 4))
            self.assertEqual([s["t"][:10] for s in week4["snapshots"]], ["2026-12-22", "2026-12-31"])
            self.assertNotIn("week", self._json(out, "months/2026-12.json"))
            self.assertEqual(self._json(out, "index.json")["months"], ["2026-12", "2027-01"])
            # Every snapshot is in exactly one file.
            names = [n for n in os.listdir(os.path.join(out, "months")) if ".ca." in n]
            found = sorted(s["f"] for n in names for s in self._json(out, f"months/{n}")["snapshots"])
            self.assertEqual(found, sorted(f"{stamp}.json" for stamp in stamps))

    def test_switching_to_weekly_removes_the_old_month_file(self):
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as out:
            self._archive(root)
            os.makedirs(os.path.join(out, "months"))
            with open(os.path.join(out, "months", "2026-12.ca.json"), "w") as f:
                f.write("{}")
            _, _, changed = build_static.build(root, out, ["AZ", "CA", "NM"])
            self.assertIn("months/2026-12.ca.json (removed)", changed)
            self.assertNotIn("2026-12.ca.json", os.listdir(os.path.join(out, "months")))


if __name__ == "__main__":
    unittest.main()
