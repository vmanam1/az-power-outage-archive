import requests

from providers.arcgis import ArcGISLayerProvider
from scripts.utils import format_local_time


class LADWPProvider(ArcGISLayerProvider):
    """
    Los Angeles Department of Water and Power.

    LADWP's power outage map (ladwp.com/outages/power-outage-map) is an
    ArcGIS Online app over one public point layer. Field meanings come from
    the map's own pop-up: CITY_NAM is the neighborhood, COUNT_IN_RANK is
    "Customers Out", FAC_JOB_STATUS_NAM is the job status, and
    ETR_DATETIME_CHAR is the estimated restore time.

    Known gaps, so treat LADWP's durations with care:
      * There is no outage start time.
      * OBJECTID is reassigned on every refresh, so no stable outage ID.
      * The numeric ETR_DATETIME holds Pacific wall-clock time labelled as
        UTC (8 hours off), so the text version is parsed as Pacific time.
    """

    LAYER_URL = (
        "https://services2.arcgis.com/v0bIBBLIiGigCimX/ArcGIS/rest/services/"
        "PowerOutages_Data/FeatureServer/0"
    )
    LOCAL_TZ = "America/Los_Angeles"

    def __init__(self):
        super().__init__("ladwp")

    def get_source(self):
        return "LADWP Power Outage Map (ArcGIS Online)"

    def fetch_data(self):
        try:
            outages = []
            customers_affected = 0

            for feature in self.query_layer(self.LAYER_URL):
                attr, geometry = self.feature_parts(feature)
                customers = self.whole_count(attr.get("COUNT_IN_RANK"), "COUNT_IN_RANK")
                customers_affected += customers
                latitude, longitude = self.point(
                    geometry, attr, "CENTROID_LAT", "CENTROID_LNG"
                )
                outages.append({
                    "latitude": latitude,
                    "longitude": longitude,
                    "city": self.clean(attr.get("CITY_NAM")),
                    "customers": customers,
                    "cause": None,
                    "comments": self.clean(attr.get("FAC_JOB_STATUS_NAM")),
                    "start_time": None,
                    "etr": format_local_time(
                        attr.get("ETR_DATETIME_CHAR"), "%m/%d/%Y %H:%M", self.LOCAL_TZ
                    ),
                })

            return self.validate_snapshot({
                "metadata": self.build_metadata(),
                "summary": {
                    "outage_count": len(outages),
                    "customers_affected": customers_affected,
                },
                "outages": outages,
            })

        except (requests.RequestException, ValueError, TypeError, KeyError) as e:
            raise RuntimeError(f"Failed to fetch LADWP outage data: {e}")
