import unittest
from unittest.mock import patch

from providers.ed3 import ED3Provider

# Shapes taken from ED3's hosted map (ed3online.outagemap.coop) on Dec 3 2026.
# The extent is ED3's service area around Maricopa, AZ, in Web Mercator meters.
CONFIG = {
    "mapSettings": {
        "boundaryExtent": [-12490326.0, 3864445.0, -12442616.0, 3928189.0]
    },
    "outageSettings": {"defaultRegionDataSet": "Territory"},
}

SUMMARY = {
    "totalServed": 37744,
    "outages": [
        {
            "id": "331249",
            "nbrOut": 1,
            "planned": False,
            "timeOff": 1796329779000,
            "x": 3986,
            "y": 27185,
        },
        {
            "id": "331250",
            "nbrOut": 14,
            "planned": False,
            "timeOff": 1796330000000,
            "estimateTime": 1796337200000,
            "cause": "EQUIPMENT ",
            "x": 20000,
            "y": 20000,
        },
    ],
    "lastUpdate": 1796336176968,
    "regionDataSets": [],
}

_XMIN, _YMIN = CONFIG["mapSettings"]["boundaryExtent"][:2]

# One delta-encoded square covering the whole extent, standing in for ED3's
# "Territory" regions (named areas such as "West Central").
REGIONS = [
    {
        "attributes": {"name": "West Central"},
        "geometry": {
            "rings": [[
                _XMIN, _YMIN,
                47710, 0,
                0, 63744,
                -47710, 0,
                0, -63744,
            ]]
        },
    },
]


class FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


class ED3ProviderTests(unittest.TestCase):
    @patch("providers.coop.request_with_retries")
    def test_reads_ed3_hosted_outage_map(self, mock_request):
        seen = []

        def fetch(method, url, **kwargs):
            seen.append(url)
            for name, payload in (
                ("config.json", CONFIG),
                ("summary.json", SUMMARY),
                ("region.Territory.json", REGIONS),
            ):
                if url.endswith(name):
                    return FakeResponse(payload)
            raise AssertionError(f"unexpected url {url}")

        mock_request.side_effect = fetch
        provider = ED3Provider()
        data = provider.fetch_data()

        # Same name as before the switch, so the archive folder is unchanged.
        self.assertEqual(provider.name, "ed3")
        self.assertEqual(data["metadata"]["provider"], "ED3")
        self.assertTrue(all(
            u.startswith("https://outagemap-data.cloud.coop/ed3online/Hosted_Outage_Map/")
            for u in seen
        ))

        self.assertEqual(data["summary"]["outage_count"], 2)
        self.assertEqual(data["summary"]["customers_affected"], 15)
        self.assertEqual(data["summary"]["total_customers"], 37744)

        first, second = data["outages"]
        self.assertEqual(first["incident_id"], "331249")
        self.assertEqual(first["boundary"], "West Central")
        self.assertEqual(first["start_time"], "2026-12-03 13:29:39 MST")
        # Decodes to the Maricopa area (checked against the live map).
        self.assertAlmostEqual(first["latitude"], 32.97232, places=4)
        self.assertAlmostEqual(first["longitude"], -112.16670, places=4)

        self.assertEqual(second["customers"], 14)
        self.assertEqual(second["cause"], "EQUIPMENT")
        self.assertTrue(second["etr"].endswith("MST"))

    @patch("providers.coop.request_with_retries")
    def test_malformed_customer_count_is_rejected(self, mock_request):
        bad = {"outages": [{"id": "1", "nbrOut": "unknown", "x": 1, "y": 1}]}

        def fetch(method, url, **kwargs):
            if url.endswith("config.json"):
                return FakeResponse({"mapSettings": CONFIG["mapSettings"]})
            return FakeResponse(bad)

        mock_request.side_effect = fetch
        with self.assertRaises(RuntimeError):
            ED3Provider().fetch_data()


if __name__ == "__main__":
    unittest.main()
