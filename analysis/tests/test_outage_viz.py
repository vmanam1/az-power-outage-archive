"""Tests for the analysis pipeline. Skipped where the geo libraries are absent
(the collection CI installs only the scraper's requirements)."""

import sys
from pathlib import Path

import pytest

pytest.importorskip("geopandas")
pytest.importorskip("h3")
pytest.importorskip("rapidfuzz")

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import geopandas as gpd  # noqa: E402
import pandas as pd  # noqa: E402
from shapely.geometry import LineString, Point  # noqa: E402

from outage_viz import hexgrid  # noqa: E402
from outage_viz.classify import structural_label  # noqa: E402
from outage_viz.outages import build_outages  # noqa: E402
from outage_viz.parse_boundaries import rule_parse  # noqa: E402
from outage_viz.polygons import RoadMatcher, name_score, street_polygon  # noqa: E402
from outage_viz.roads import METRIC_CRS, core_name, normalize_name  # noqa: E402

T = pd.Timestamp


def _obs(rows):
    base = {"source": "test", "lat": 33.0, "lon": -112.0, "customers": 0, "customers_restored": None,
            "cause": None, "comments": None, "event": None, "division": None, "city": None,
            "boundary_text": None, "bbox_s": None, "bbox_w": None, "bbox_n": None, "bbox_e": None,
            "incident_id": None, "pole_number": None, "etr": pd.NaT, "last_update": pd.NaT}
    return pd.DataFrame([{**base, **r} for r in rows])


def _snaps(provider, times):
    return pd.DataFrame({"provider": provider, "scraped_at": [T(t) for t in times]})


def test_customer_hours_counts_lead_in_and_hourly_steps():
    hours = ["2026-08-01 10:07", "2026-08-01 11:07", "2026-08-01 12:07", "2026-08-01 13:07"]
    obs = _obs([{"provider": "aps", "scraped_at": T(t), "start_time": T("2026-08-01 09:37"), "customers": 100}
                for t in hours[:2]])
    outages, _ = build_outages(obs, _snaps("aps", hours))
    assert len(outages) == 1
    row = outages.iloc[0]
    # 30 minutes before the first sighting, then two hourly steps.
    assert row["duration_hours"] == pytest.approx(2.5)
    assert row["customer_hours"] == pytest.approx(250)
    assert row["peak_customers"] == 100


def test_future_dated_planned_outage_counts_only_after_it_starts():
    hours = ["2026-08-01 06:00", "2026-08-01 07:00", "2026-08-01 08:00", "2026-08-01 09:00", "2026-08-01 10:00"]
    obs = _obs([{"provider": "trico", "scraped_at": T(t), "start_time": T("2026-08-01 08:00"),
                 "customers": 10, "incident_id": "1"} for t in hours[:4]])
    outages, _ = build_outages(obs, _snaps("trico", hours))
    assert outages.iloc[0]["customer_hours"] == pytest.approx(20)  # 08:00-10:00 only


def test_archive_gap_is_capped():
    obs = _obs([{"provider": "aps", "scraped_at": T("2026-08-01 10:00"),
                 "start_time": T("2026-08-01 10:00"), "customers": 50}])
    outages, _ = build_outages(obs, _snaps("aps", ["2026-08-01 10:00", "2026-08-02 10:00"]))
    assert outages.iloc[0]["customer_hours"] == pytest.approx(100)  # capped at 2 h, not 24


def test_tep_restored_row_ends_outage_and_moving_point_stays_one_outage():
    start = T("2026-08-01 11:38")
    obs = _obs([
        {"provider": "tep", "division": "TEP", "scraped_at": T("2026-08-01 12:07"), "start_time": start,
         "customers": 300, "customers_restored": 0, "event": "Unplanned", "lat": 32.200, "lon": -110.900},
        {"provider": "tep", "division": "TEP", "scraped_at": T("2026-08-01 13:07"), "start_time": start,
         "customers": 0, "customers_restored": 300, "event": "Restored", "lat": 32.205, "lon": -110.905,
         "etr": T("2026-08-01 12:37")},
    ])
    outages, combos = build_outages(obs, _snaps("tep", ["2026-08-01 12:07", "2026-08-01 13:07", "2026-08-01 14:07"]))
    assert len(outages) == 1
    row = outages.iloc[0]
    # 29 min lead-in + 30 min until the stated restoration time.
    assert row["customer_hours"] == pytest.approx(300 * (29 + 30) / 60)
    assert row["peak_customers"] == 300
    assert row["event_active"] == "Unplanned"
    assert "Restored" not in set(combos["event"].dropna())


def test_tep_outage_seen_only_after_restoration_uses_stated_times():
    obs = _obs([{"provider": "tep", "division": "TEP", "scraped_at": T("2026-08-01 20:07"),
                 "start_time": T("2026-08-01 16:00"), "customers": 0, "customers_restored": 40,
                 "event": "Restored", "etr": T("2026-08-01 18:00")}])
    outages, _ = build_outages(obs, _snaps("tep", ["2026-08-01 20:07"]))
    assert outages.iloc[0]["customer_hours"] == pytest.approx(80)


def test_name_normalization_and_scoring():
    assert normalize_name("N 36TH  ST") == normalize_name("North 36th Street") == "n 36 st"
    assert core_name(normalize_name("AZ 188")) == core_name(normalize_name("N HWY 188")) == "hwy 188"
    assert name_score("n 36 st", "n 36 st") == 100
    assert name_score("n 36 st", "n 36 ave") == 0          # numbered street vs avenue
    assert name_score("oak rd", "oak dr") >= 84             # labelling slip tolerated
    assert name_score("e indian school rd", "e thomas rd") < 84


def test_rule_parser_shapes():
    box = rule_parse("N 36TH  ST TO N 40TH  ST AND E INDIAN SCHOOL  RD TO E THOMAS  RD")
    assert box["type"] == "box" and box["pair_1"] == ["N 36TH ST", "N 40TH ST"]
    assert rule_parse("Hidden Valley Rd. and Echo Canyon Rd.")["type"] == "intersection"
    partial = rule_parse("UNKNOWN TO N BEELINE  HWY AND E JOMAX  RD TO E SHEA  BLVD")
    assert partial["type"] == "partial" and partial["pair_1"][0] is None
    assert rule_parse("2 Mi. N/O Salome To 19 Mi. S/E/O Salome Rd.")["type"] == "relative"
    assert rule_parse("Snow Bowl Rd.")["type"] == "unparseable"


def _grid(crossing=True):
    """Four streets forming a 1 km square; optionally stop them short of each other."""
    lo, hi = (0, 1000) if crossing else (200, 800)
    lines = {"n 1 st": LineString([(0, lo), (0, hi)]), "n 2 st": LineString([(1000, lo), (1000, hi)]),
             "e oak rd": LineString([(lo, 0), (hi, 0)]), "e elm rd": LineString([(lo, 1000), (hi, 1000)])}
    roads = gpd.GeoDataFrame({"norm": list(lines), "core": [core_name(n) for n in lines]},
                             geometry=list(lines.values()), crs=METRIC_CRS)
    return RoadMatcher(roads)


BOX = {"type": "box", "pair_1": ["N 1st St", "N 2nd St"], "pair_2": ["E Oak Rd", "E Elm Rd"]}


def test_box_from_true_corners():
    geom, source, note = street_polygon(BOX, Point(500, 500), _grid())
    assert source == "osm_box" and "4 corners" in note
    assert geom.area == pytest.approx(1_000_000)


def test_box_when_streets_do_not_meet():
    geom, source, note = street_polygon(BOX, Point(500, 500), _grid(crossing=False))
    assert source == "osm_box" and "extent box" in note
    assert geom.area == pytest.approx(1_000_000)


def test_missing_side_is_mirrored_through_known_point():
    parse = {**BOX, "type": "partial", "pair_1": ["N 1st St", None]}
    geom, source, _ = street_polygon(parse, Point(400, 500), _grid())
    assert source == "osm_partial"
    assert geom.area == pytest.approx(800 * 1000)  # mirrored side lands at x = 800


def test_unmatched_streets_give_no_polygon():
    parse = {**BOX, "pair_1": ["N 98th St", "N 99th St"]}
    assert street_polygon(parse, Point(500, 500), _grid())[0] is None


def test_hexagon_totals_are_conserved():
    geoms = gpd.GeoSeries([Point(-112.07, 33.45), Point(-110.97, 32.22)], crs=4326).to_crs(METRIC_CRS)
    outages = gpd.GeoDataFrame(
        {"customer_hours": [1000.0, 50.0], "peak_customers": [200, 5], "label": ["planned", "unplanned"]},
        geometry=[geoms[0].buffer(1500), geoms[1].buffer(20)], crs=METRIC_CRS,
        index=pd.Index(["a", "b"], name="outage_id")).to_crs(4326)
    tables = hexgrid.aggregate(outages)
    for table in tables.values():
        assert table["all_customer_hours"].sum() == pytest.approx(1050)
        assert table["planned_customer_hours"].sum() == pytest.approx(1000)
        assert table["unplanned_customer_hours"].sum() == pytest.approx(50)
    assert len(tables[8]) > 2  # the large circle spans several cells


def test_structural_labels():
    assert structural_label("tep", "Equipment Repair", None, "Planned") == ("planned", "maintenance")
    assert structural_label("ssvec", "SSVEC Planned Outage", "Power Out", None) == ("planned", "maintenance")
    assert structural_label("trico", "Pending Investigation", "Planned outage", None) is None
