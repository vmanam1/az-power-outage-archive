import unittest
from unittest.mock import Mock, patch

import requests

from providers.kubra import KubraStormCenterProvider
from providers.pnm import PNMProvider
from providers.sdge import SDGEProvider


def encode_polyline(points):
    """Google polyline encoder (test helper; the reader only decodes)."""
    out, prev_lat, prev_lng = [], 0, 0
    for lat, lng in points:
        for value, prev in ((round(lat * 1e5), prev_lat), (round(lng * 1e5), prev_lng)):
            delta = value - prev
            delta = ~(delta << 1) if delta < 0 else delta << 1
            while delta >= 0x20:
                out.append(chr((0x20 | (delta & 0x1F)) + 63))
                delta >>= 5
            out.append(chr(delta + 63))
        prev_lat, prev_lng = round(lat * 1e5), round(lng * 1e5)
    return "".join(out)


def leaf(lat, lng, customers, start="2026-12-04T16:46Z", cause="Investigating"):
    return {
        "id": "x",
        "desc": {
            "n_out": 1, "cluster": False, "cust_a": {"val": customers, "mask": 5},
            "inc_id": None, "etr": "2026-12-04T22:00:00Z", "start_time": start,
            "cause": {"EN-US": f"{cause}: explanation text", "orig": cause},
            "crew_status": {"EN-US": "Crew is on the way", "orig": "Enroute"},
            "comments": None,
        },
        "geom": {"p": [encode_polyline([(lat, lng)])]},
    }


def cluster(lat, lng, members):
    return {
        "id": "c",
        "desc": {
            "n_out": len(members), "cluster": True,
            "cust_a": {"val": sum(m["desc"]["cust_a"]["val"] for m in members)},
            "outages": [
                {k: m["desc"][k] for k in ("crew_status", "cust_a", "etr", "cause", "start_time")}
                for m in members
            ],
        },
        "geom": {"p": [encode_polyline([(lat, lng)])]},
    }


# A small map: zoom 6-8 over central New Mexico.
BBOX = [34.0, -107.0, 35.5, -105.5]   # south, west, north, east
CENTER, VIEW = "sc-id", "view-id"
STATE = {
    "stormcenterDeploymentId": "deploy-1",
    "data": {
        "interval_generation_data": "data/gen-1",
        "cluster_interval_generation_data": "cluster-data/{qkh}/folder/gen-1",
    },
}
CONFIG = {"config": {
    "map": {"minZoom": 6, "maxZoom": 8, "allowedBBox": BBOX},
    "layers": {"data": {"interval_generation_data": [
        {"type": "CLUSTER_LAYER_V2", "id": "cluster-1"},
    ]}},
}}


def summary(outages, served=687659):
    return {"summaryFileData": {"totals": [{
        "total_outages": outages, "total_cust_s": served, "total_cust_a": {"val": 1},
    }]}}


class FakeKubra:
    """Serves currentState, configuration, summary and a dict of tiles."""

    def __init__(self, tiles, total_outages):
        self.tiles = tiles
        self.total = total_outages
        self.tile_requests = []

    def __call__(self, method, url, **kwargs):
        api = f"https://kubra.io/stormcenter/api/v1/stormcenters/{CENTER}/views/{VIEW}"
        if url == f"{api}/currentState":
            return Mock(json=Mock(return_value=STATE))
        if url == f"{api}/configuration/deploy-1":
            return Mock(json=Mock(return_value=CONFIG))
        if url == "https://kubra.io/data/gen-1/public/summary-1/data.json":
            return Mock(json=Mock(return_value=summary(self.total)))
        prefix = "https://kubra.io/cluster-data/"
        if url.startswith(prefix):
            quadkey = url.rsplit("/", 1)[1][:-len(".json")]
            # The {qkh} folder is the last three quadkey digits reversed.
            assert url[len(prefix):len(prefix) + 3] == quadkey[-3:][::-1], url
            assert "/folder/gen-1/public/cluster-1/" in url, url
            self.tile_requests.append(quadkey)
            if quadkey not in self.tiles:
                error = requests.HTTPError("404")
                error.response = Mock(status_code=404)
                raise error
            return Mock(json=Mock(return_value={"file_data": self.tiles[quadkey]}))
        raise AssertionError(f"unexpected url {url}")


class _TestCenter(KubraStormCenterProvider):
    STORM_CENTER_ID = CENTER
    VIEW_ID = VIEW

    def __init__(self):
        super().__init__("pnm")


def qk(lat, lng, zoom):
    x, y = KubraStormCenterProvider.tile_xy(lat, lng, zoom)
    return KubraStormCenterProvider.quadkey(x, y, zoom)


class GeometryTests(unittest.TestCase):
    def test_polyline_decoding_matches_pnm_sample(self):
        # Captured from PNM's map on Dec 4 2026.
        lat, lng = KubraStormCenterProvider.decode_polyline("}}qiEnwlsS")[0]
        self.assertAlmostEqual(lat, 33.19279, places=5)
        self.assertAlmostEqual(lng, -108.20488, places=5)
        # And the test encoder round-trips.
        self.assertEqual(
            KubraStormCenterProvider.decode_polyline(encode_polyline([(35.57363, -106.33569)]))[0],
            (35.57363, -106.33569),
        )

    def test_quadkeys(self):
        # PNM's tiles around Albuquerque start with 0231 (seen on its map).
        self.assertTrue(qk(35.08, -106.65, 6).startswith("0231"))
        self.assertEqual(KubraStormCenterProvider.quadkey(0, 0, 3), "000")
        self.assertEqual(KubraStormCenterProvider.quadkey(7, 7, 3), "333")


class WalkTests(unittest.TestCase):
    def run_walk(self, tiles, total, cap=None):
        fake = FakeKubra(tiles, total)
        provider = _TestCenter()
        if cap is not None:
            provider.MAX_TILE_REQUESTS = cap
        with patch("providers.kubra.request_with_retries", side_effect=fake):
            data = provider.fetch_data()
        return data, fake

    def test_descends_into_clusters_and_dedupes(self):
        a = leaf(35.10, -106.60, 4)
        b = leaf(35.12, -106.62, 10, start="2026-12-04T17:00Z")
        lone = leaf(34.20, -106.90, 3, start="2026-12-04T15:00Z")
        root = qk(35.10, -106.60, 6)
        tiles = {
            root: [cluster(35.11, -106.61, [a, b])],
            qk(34.20, -106.90, 6): [lone],
            # One zoom deeper the cluster splits; the lone leaf repeats.
            qk(35.10, -106.60, 7): [a, b, lone] if qk(34.20, -106.90, 7)[:6] == root else [a, b],
        }
        data, fake = self.run_walk(tiles, total=3)

        self.assertEqual(data["summary"]["outage_count"], 3)
        self.assertEqual(data["summary"]["customers_affected"], 17)
        self.assertEqual(data["summary"]["total_customers"], 687659)
        first = next(o for o in data["outages"] if o["customers"] == 4)
        self.assertAlmostEqual(first["latitude"], 35.10, places=4)
        self.assertEqual(first["cause"], "Investigating")
        self.assertEqual(first["comments"], "Crew is on the way")
        self.assertEqual(first["start_time"], "2026-12-04 09:46:00 MST")
        self.assertEqual(first["etr"], "2026-12-04 15:00:00 MST")
        # All four children of the clustered tile were requested.
        for d in "0123":
            self.assertIn(root + d, fake.tile_requests)

    def test_clusters_at_max_zoom_are_recorded_in_place(self):
        a, b = leaf(35.10, -106.60, 4), leaf(35.10, -106.60, 6, start="2026-12-04T17:00Z")
        tiles = {qk(35.10, -106.60, z): [cluster(35.10, -106.60, [a, b])] for z in (6, 7, 8)}
        with self.assertLogs("power-outage-archive", level="WARNING"):
            data, _ = self.run_walk(tiles, total=2)
        self.assertEqual(data["summary"]["outage_count"], 2)
        self.assertEqual(data["summary"]["customers_affected"], 10)
        self.assertTrue(all("approximate" in o["comments"] for o in data["outages"]))

    def test_request_cap_keeps_every_outage(self):
        a, b = leaf(35.10, -106.60, 4), leaf(35.12, -106.62, 6, start="2026-12-04T17:00Z")
        tiles = {qk(35.10, -106.60, 6): [cluster(35.11, -106.61, [a, b])]}
        roots = len({qk(lat, lng, 6) for lat in (34.0, 35.5) for lng in (-107.0, -105.5)})
        with self.assertLogs("power-outage-archive", level="WARNING"):
            data, fake = self.run_walk(tiles, total=2, cap=roots + 3)
        # Not enough budget for four children: members recorded at the cluster.
        self.assertEqual(data["summary"]["outage_count"], 2)
        self.assertLessEqual(len(fake.tile_requests), roots + 3)

    def test_count_mismatch_is_logged_not_fatal(self):
        tiles = {qk(35.10, -106.60, 6): [leaf(35.10, -106.60, 4)]}
        with self.assertLogs("power-outage-archive", level="WARNING") as logs:
            data, _ = self.run_walk(tiles, total=5)
        self.assertEqual(data["summary"]["outage_count"], 1)
        self.assertIn("summary says 5", "".join(logs.output))

    def test_empty_map(self):
        data, fake = self.run_walk({}, total=0)
        self.assertEqual(data["summary"]["outage_count"], 0)
        self.assertGreater(len(fake.tile_requests), 0)

    def test_malformed_customer_count_fails_loudly(self):
        bad = leaf(35.10, -106.60, 4)
        bad["desc"]["cust_a"] = {"val": "many"}
        with self.assertRaisesRegex(RuntimeError, "PNM"):
            self.run_walk({qk(35.10, -106.60, 6): [bad]}, total=1)


class ConfiguredProvidersTests(unittest.TestCase):
    def test_ids_and_names(self):
        self.assertEqual(SDGEProvider().name, "sdge")
        self.assertEqual(SDGEProvider.STORM_CENTER_ID, "baefd37d-17f9-4bb7-befb-f2f2b38b8cb8")
        self.assertEqual(PNMProvider().name, "pnm")
        self.assertEqual(PNMProvider.VIEW_ID, "92a8c818-17ed-401d-89be-73e5ae60ee5b")


if __name__ == "__main__":
    unittest.main()
