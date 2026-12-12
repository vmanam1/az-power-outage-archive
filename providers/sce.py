import re

import requests

from providers.arcgis import ArcGISLayerProvider
from scripts.utils import format_local_epoch, format_local_time


class SCEProvider(ArcGISLayerProvider):
    """
    Southern California Edison.

    SCE's outage map (sce.com/outages-safety/outage-center/check-outage-status)
    draws vector tiles, but its list and search read an Esri-hosted
    MapServer: layer 0 is current outages, layer 1 is scheduled future work.
    Only layer 0 is archived; scheduled outages haven't happened yet.

    Times: OutageStartDateTime holds Pacific wall-clock time labelled as UTC
    (checked Dec 4 2026: in 81 of 82 records it fell before the record's own
    local "last changed" time), so it is read as Pacific time. The ERT field
    is text, sometimes prefixed "Most up by", also in Pacific time.

    IncidentType "PO" marks a planned outage (e.g. equipment upgrades); those
    are current outages too, and are marked in ``comments``.
    """

    LAYER_URL = "https://sce-outage-ags.esriemcs.com/arcgis/rest/services/43/outage/MapServer/0"
    LOCAL_TZ = "America/Los_Angeles"
    _ERT_PATTERN = re.compile(r"(\d{1,2}/\d{1,2}/\d{4} \d{1,2}:\d{2}:\d{2} [AP]M)")

    def __init__(self):
        super().__init__("sce")

    def get_source(self):
        return "SCE Outage Map (Esri-hosted ArcGIS MapServer)"

    def fetch_data(self):
        try:
            outages = []
            customers_affected = 0

            for feature in self.query_layer(self.LAYER_URL):
                attr, geometry = self.feature_parts(feature)
                customers = self.whole_count(
                    attr.get("NoOfAffectedCust_Inci"), "NoOfAffectedCust_Inci"
                )
                customers_affected += customers
                latitude, longitude = self.point(geometry)

                notes = []
                if self.clean(attr.get("IncidentType")) == "PO":
                    notes.append("Planned outage")
                status = self.clean(attr.get("CrewStatusCdDesc"))
                if status:
                    notes.append(status.rstrip("."))

                county = self.clean(attr.get("CountyName"))
                incident = attr.get("IncidentId")
                outages.append({
                    "latitude": latitude,
                    "longitude": longitude,
                    "city": self.clean(attr.get("CityName")),
                    "boundary": f"{county.title()} County" if county else None,
                    "customers": customers,
                    "cause": self.clean(attr.get("MemoCauseCdDesc")),
                    "comments": ". ".join(notes) if notes else None,
                    "start_time": format_local_epoch(
                        attr.get("OutageStartDateTime"), self.LOCAL_TZ
                    ),
                    "etr": self._etr(attr.get("ERT")),
                    "incident_id": str(incident) if incident not in (None, "") else None,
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
            raise RuntimeError(f"Failed to fetch SCE outage data: {e}")

    def _etr(self, value):
        if not isinstance(value, str):
            return None
        match = self._ERT_PATTERN.search(value)
        if not match:
            return None
        return format_local_time(match.group(1), "%m/%d/%Y %I:%M:%S %p", self.LOCAL_TZ)
