import requests

from providers.arcgis import ArcGISLayerProvider
from scripts.config import REQUEST_TIMEOUT
from scripts.logger import logger
from scripts.utils import format_epoch


class PGEProvider(ArcGISLayerProvider):
    """
    Pacific Gas and Electric (Northern and Central California).

    PG&E's public map (pgealerts.alerts.pge.com/outage-tools/outage-map/)
    draws vector tiles that carry no outage details, but it reads those
    details from an Esri-hosted MapServer, the same platform as APS. Its
    "Outage Locations" group has four point layers:

        2  PSPS outage locations           (with an outage-area polygon)
        3  PSPS outage locations, no polygon
        4  Outage locations                (with an outage-area polygon)
        5  Outage locations, no polygon    (also has city, county and ZIP)

    PSPS is a Public Safety Power Shutoff: power cut on purpose to prevent
    wildfires. Those records are kept and marked in ``comments``.
    """

    MAPSERVER = "https://ags.pge.esriemcs.com/arcgis/rest/services/43/outages/MapServer"
    # (layer id, is PSPS)
    LAYERS = ((2, True), (3, True), (4, False), (5, False))
    # County totals with PG&E's customer count, used only for total_customers.
    TOTALS_URL = (
        "https://pgealerts-downloads.alerts.pge.com/current_outages/"
        "outage-percentages-nonsync.json"
    )

    def __init__(self):
        super().__init__("pge")

    def get_source(self):
        return "PG&E Outage Map (Esri-hosted ArcGIS MapServer)"

    def fetch_data(self):
        try:
            outages = []
            seen_ids = set()
            customers_affected = 0

            for layer_id, is_psps in self.LAYERS:
                for feature in self.query_layer(f"{self.MAPSERVER}/{layer_id}"):
                    attr, geometry = self.feature_parts(feature)
                    outage_id = attr.get("OUTAGE_ID") or attr.get("F_OUTAGE_ID")
                    outage_id = str(outage_id).strip() if outage_id is not None else None
                    if outage_id:
                        # One outage could in principle be listed in two
                        # layers; keep its first appearance only.
                        if outage_id in seen_ids:
                            continue
                        seen_ids.add(outage_id)

                    customers = self.whole_count(attr.get("EST_CUSTOMERS"), "EST_CUSTOMERS")
                    customers_affected += customers
                    latitude, longitude = self.point(
                        geometry, attr, "OUTAGE_LATITUDE", "OUTAGE_LONGITUDE"
                    )

                    status = self.clean(attr.get("CREW_CURRENT_STATUS"))
                    if is_psps:
                        note = "PSPS (Public Safety Power Shutoff)"
                        comments = f"{note}. {status}" if status else note
                    else:
                        comments = status

                    county = self.clean(attr.get("COUNTY"))
                    outages.append({
                        "latitude": latitude,
                        "longitude": longitude,
                        "city": self.clean(attr.get("CITY")),
                        "boundary": f"{county.title()} County" if county else None,
                        "customers": customers,
                        "cause": self.clean(attr.get("OUTAGE_CAUSE")),
                        "comments": comments,
                        "start_time": format_epoch(attr.get("OUTAGE_START")),
                        "etr": format_epoch(attr.get("CURRENT_ETOR")),
                        "incident_id": outage_id,
                    })

            summary = {
                "outage_count": len(outages),
                "customers_affected": customers_affected,
            }
            total = self._total_customers()
            if total is not None and total >= customers_affected:
                summary["total_customers"] = total

            return self.validate_snapshot({
                "metadata": self.build_metadata(),
                "summary": summary,
                "outages": outages,
            })

        except (requests.RequestException, ValueError, TypeError, KeyError) as e:
            raise RuntimeError(f"Failed to fetch PGE outage data: {e}")

    def _total_customers(self):
        """PG&E's total customer count; enrichment only, so failures return None."""
        try:
            response = requests.get(
                self.TOTALS_URL, headers=self.HEADERS, timeout=REQUEST_TIMEOUT
            )
            response.raise_for_status()
            total = response.json().get("total_customers")
        except (requests.RequestException, ValueError, AttributeError) as exc:
            logger.warning("PGE: total customer count unavailable: %s", exc)
            return None
        if isinstance(total, int) and not isinstance(total, bool) and total > 0:
            return total
        return None
