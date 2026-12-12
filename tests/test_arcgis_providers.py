import unittest
from unittest.mock import Mock, patch

import requests

from providers.arcgis import ArcGISLayerProvider
from providers.ladwp import LADWPProvider
from providers.pge import PGEProvider
from providers.sce import SCEProvider


class FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


def feature(attributes, x=None, y=None):
    f = {"attributes": attributes}
    if x is not None:
        f["geometry"] = {"x": x, "y": y}
    return f


def layer_router(pages_by_layer):
    """request_with_retries stand-in: pages_by_layer[layer_url] is a list of pages."""
    calls = []

    def _request(method, url, **kwargs):
        calls.append((url, kwargs.get("params", {})))
        layer = url[: -len("/query")]
        pages = pages_by_layer.get(layer)
        if pages is None:
            raise AssertionError(f"unexpected url {url}")
        # The n-th request to a layer gets its n-th page.
        index = sum(1 for call in calls if call[0] == url) - 1
        return FakeResponse(pages[index])

    return _request, calls


class _Layer(ArcGISLayerProvider):
    def __init__(self):
        super().__init__("aps")

    def fetch_data(self):
        return None


class ArcGISPagingTests(unittest.TestCase):
    @patch("providers.arcgis.request_with_retries")
    def test_pages_until_the_server_says_done(self, mock_request):
        url = "https://example.test/MapServer/0"
        mock_request.side_effect, calls = layer_router({url: [
            {"features": [feature({"OBJECTID": 1}), feature({"OBJECTID": 2})], "exceededTransferLimit": True},
            {"features": [feature({"OBJECTID": 3})]},
        ]})
        features = _Layer().query_layer(url)
        self.assertEqual([f["attributes"]["OBJECTID"] for f in features], [1, 2, 3])
        self.assertEqual([c[1]["resultOffset"] for c in calls], [0, 2])
        self.assertTrue(all(c[1]["orderByFields"] == "OBJECTID" for c in calls))
        self.assertTrue(all(c[1]["outSR"] == 4326 for c in calls))

    @patch("providers.arcgis.request_with_retries")
    def test_error_payload_is_raised(self, mock_request):
        mock_request.return_value = FakeResponse({"error": {"code": 400, "message": "bad"}})
        with self.assertRaisesRegex(ValueError, "error"):
            _Layer().query_layer("https://example.test/MapServer/0")

    @patch("providers.arcgis.request_with_retries")
    def test_runaway_paging_is_stopped(self, mock_request):
        mock_request.return_value = FakeResponse(
            {"features": [feature({"OBJECTID": 1})], "exceededTransferLimit": True}
        )
        layer = _Layer()
        layer.MAX_PAGES = 3
        with self.assertRaisesRegex(ValueError, "more records after 3 pages"):
            layer.query_layer("https://example.test/MapServer/0")

    def test_whole_number_counts(self):
        layer = _Layer()
        self.assertEqual(layer.whole_count(32.0, "x"), 32)
        self.assertEqual(layer.whole_count(7, "x"), 7)
        with self.assertRaises(ValueError):
            layer.whole_count(2.5, "x")
        with self.assertRaises(ValueError):
            layer.whole_count(None, "x")


PGE = PGEProvider.MAPSERVER


def pge_pages(layer4=None, layer5=None, layer2=None, layer3=None):
    return {
        f"{PGE}/2": [{"features": layer2 or []}],
        f"{PGE}/3": [{"features": layer3 or []}],
        f"{PGE}/4": [{"features": layer4 or []}],
        f"{PGE}/5": [{"features": layer5 or []}],
    }


class PGEProviderTests(unittest.TestCase):
    def setUp(self):
        totals = Mock()
        totals.json.return_value = {"total_customers": 5686824}
        patcher = patch("providers.pge.requests.get", return_value=totals)
        self.totals_get = patcher.start()
        self.addCleanup(patcher.stop)

    @patch("providers.arcgis.request_with_retries")
    def test_merges_layers_and_marks_psps(self, mock_request):
        mock_request.side_effect, _ = layer_router(pge_pages(
            layer4=[feature({
                "OUTAGE_ID": "421529", "OUTAGE_START": 1796326654000,
                "CURRENT_ETOR": 1796427000000, "EST_CUSTOMERS": 4,
                "OUTAGE_CAUSE": "Awaiting Investigation",
                "CREW_CURRENT_STATUS": "Awaiting Crew",
            }, x=-121.905, y=37.889)],
            layer5=[feature({
                "F_OUTAGE_ID": "421971", "EST_CUSTOMERS": 0,
                "OUTAGE_LATITUDE": 38.4647, "OUTAGE_LONGITUDE": -122.65125,
                "CITY": "Santa Rosa", "COUNTY": "SONOMA",
                "OUTAGE_START": 1796371607000, "CREW_CURRENT_STATUS": "Awaiting Crew",
            })],
            layer2=[feature({
                "OUTAGE_ID": "500001", "EST_CUSTOMERS": 120,
                "OUTAGE_START": 1796371607000, "CREW_CURRENT_STATUS": "De-energized",
            }, x=-122.3, y=38.3)],
        ))
        data = PGEProvider().fetch_data()

        self.assertEqual(data["metadata"]["provider"], "PGE")
        self.assertEqual(data["summary"], {
            "outage_count": 3, "customers_affected": 124, "total_customers": 5686824,
        })
        psps, normal, no_polygon = data["outages"]
        self.assertEqual(psps["comments"], "PSPS (Public Safety Power Shutoff). De-energized")
        self.assertEqual(normal["incident_id"], "421529")
        self.assertEqual(normal["start_time"], "2026-12-03 12:37:34 MST")
        self.assertEqual(normal["etr"], "2026-12-04 16:30:00 MST")
        self.assertAlmostEqual(normal["latitude"], 37.889)
        # Layer 5 has no geometry here: coordinates come from its fields.
        self.assertAlmostEqual(no_polygon["latitude"], 38.4647)
        self.assertEqual(no_polygon["city"], "Santa Rosa")
        self.assertEqual(no_polygon["boundary"], "Sonoma County")
        self.assertEqual(no_polygon["customers"], 0)

    @patch("providers.arcgis.request_with_retries")
    def test_same_outage_in_two_layers_is_kept_once(self, mock_request):
        record = {"OUTAGE_ID": "7", "EST_CUSTOMERS": 3, "OUTAGE_START": 1796371607000}
        mock_request.side_effect, _ = layer_router(pge_pages(
            layer4=[feature(record, x=-122.0, y=37.5)],
            layer5=[feature({**record, "F_OUTAGE_ID": "7"}, x=-122.0, y=37.5)],
        ))
        data = PGEProvider().fetch_data()
        self.assertEqual(data["summary"]["outage_count"], 1)

    @patch("providers.arcgis.request_with_retries")
    def test_total_customers_is_optional(self, mock_request):
        self.totals_get.side_effect = requests.ConnectionError("down")
        mock_request.side_effect, _ = layer_router(pge_pages())
        with self.assertLogs("power-outage-archive", level="WARNING"):
            data = PGEProvider().fetch_data()
        self.assertNotIn("total_customers", data["summary"])

    @patch("providers.arcgis.request_with_retries")
    def test_bad_customer_count_fails_loudly(self, mock_request):
        mock_request.side_effect, _ = layer_router(pge_pages(
            layer4=[feature({"OUTAGE_ID": "1", "EST_CUSTOMERS": "many"}, x=-122.0, y=37.5)]
        ))
        with self.assertRaisesRegex(RuntimeError, "PGE"):
            PGEProvider().fetch_data()


class LADWPProviderTests(unittest.TestCase):
    @patch("providers.arcgis.request_with_retries")
    def test_reads_neighborhood_customers_and_pacific_etr(self, mock_request):
        mock_request.side_effect, _ = layer_router({LADWPProvider.LAYER_URL: [{"features": [
            feature({
                "OBJECTID": 271572, "CITY_NAM": "LOS FELIZ", "OUTAGE_RANK": 1,
                "COUNT_IN_RANK": 32.0, "FAC_JOB_STATUS_NAM": "ASSIGNED",
                # Pacific wall time labelled as UTC: must be ignored.
                "ETR_DATETIME": 1796396400000,
                "ETR_DATETIME_CHAR": "12/04/2026 15:00",
                "CENTROID_LAT": 34.109942, "CENTROID_LNG": -118.273533,
            }, x=-118.273533, y=34.109942),
            feature({
                "OBJECTID": 271574, "CITY_NAM": "VARIOUS LOCATIONS IN LA",
                "COUNT_IN_RANK": 7, "FAC_JOB_STATUS_NAM": "ASSIGNED",
                "ETR_DATETIME_CHAR": None,
                "CENTROID_LAT": 34.109676, "CENTROID_LNG": -118.253738,
            }),
        ]}]})
        data = LADWPProvider().fetch_data()

        self.assertEqual(data["summary"], {"outage_count": 2, "customers_affected": 39})
        first, second = data["outages"]
        self.assertEqual(first["city"], "LOS FELIZ")
        self.assertEqual(first["customers"], 32)
        self.assertEqual(first["comments"], "ASSIGNED")
        self.assertEqual(first["etr"], "2026-12-04 16:00:00 MST")
        self.assertIsNone(first["start_time"])
        self.assertNotIn("incident_id", first)
        # No geometry: falls back to the centroid fields.
        self.assertAlmostEqual(second["latitude"], 34.109676)
        self.assertIsNone(second["etr"])


class SCEProviderTests(unittest.TestCase):
    @patch("providers.arcgis.request_with_retries")
    def test_reads_current_outages_with_pacific_times(self, mock_request):
        mock_request.side_effect, calls = layer_router({SCEProvider.LAYER_URL: [{"features": [
            feature({
                "CountyName": "SAN BERNARDINO", "CityName": "SAN BERNARDINO",
                "NoOfAffectedCust_Inci": 5, "IncidentType": "PO", "IncidentId": 136986664,
                "OutageStartDateTime": 1796376431000,
                "ERT": "Most up by 12/04/2026 11:30:00 AM",
                "MemoCauseCdDesc": "Upgrading Equipment",
                "CrewStatusCdDesc": "We have completed this repair.",
            }, x=-117.2912, y=34.1478),
            feature({
                "CountyName": "LOS ANGELES", "CityName": "REDONDO BEACH",
                "NoOfAffectedCust_Inci": 34, "IncidentType": "Not Available",
                "IncidentId": 137040801, "OutageStartDateTime": 1796338500000,
                "ERT": "12/04/2026 03:30:00 PM", "MemoCauseCdDesc": "Equipment Problems",
                "CrewStatusCdDesc": "Work is in progress.",
            }, x=-118.3892, y=33.8260),
        ]}]})
        data = SCEProvider().fetch_data()

        # Only the current-outage layer is read, never scheduled work.
        self.assertTrue(all(c[0].endswith("/outage/MapServer/0/query") for c in calls))
        self.assertEqual(data["summary"], {"outage_count": 2, "customers_affected": 39})
        planned, unplanned = data["outages"]
        self.assertEqual(planned["start_time"], "2026-12-04 10:27:11 MST")
        self.assertEqual(planned["etr"], "2026-12-04 12:30:00 MST")
        self.assertEqual(planned["comments"], "Planned outage. We have completed this repair")
        self.assertEqual(planned["boundary"], "San Bernardino County")
        self.assertEqual(planned["incident_id"], "136986664")
        self.assertEqual(unplanned["etr"], "2026-12-04 16:30:00 MST")
        self.assertEqual(unplanned["comments"], "Work is in progress")
        self.assertEqual(unplanned["cause"], "Equipment Problems")

    def test_etr_without_a_time_is_none(self):
        self.assertIsNone(SCEProvider()._etr("Most up by "))
        self.assertIsNone(SCEProvider()._etr(None))


if __name__ == "__main__":
    unittest.main()
