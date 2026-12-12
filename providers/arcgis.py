import requests

from providers.base import BaseProvider
from scripts.config import REQUEST_TIMEOUT
from scripts.http import request_with_retries


class ArcGISLayerProvider(BaseProvider):
    """
    Shared reader for ArcGIS REST point layers (MapServer or FeatureServer).

    ``query_layer`` returns every feature of a layer, fetching it in pages so
    a large storm cannot be cut off at the server's record limit (usually
    2,000). Pages are ordered by OBJECTID so offsets stay stable while the
    utility's data refreshes underneath us.
    """

    HEADERS = {"User-Agent": "az-power-outage-archive/1.0"}
    PAGE_SIZE = 1000
    # 50 pages of 1,000 is far beyond any outage count seen; hitting it means
    # paging is broken (e.g. the offset is ignored), not a real storm.
    MAX_PAGES = 50
    ORDER_BY = "OBJECTID"

    def query_layer(self, layer_url, where="1=1"):
        features = []
        offset = 0
        for _ in range(self.MAX_PAGES):
            response = request_with_retries(
                requests.get,
                f"{layer_url}/query",
                params={
                    "f": "json",
                    "where": where,
                    "outFields": "*",
                    "returnGeometry": "true",
                    "outSR": 4326,
                    "orderByFields": self.ORDER_BY,
                    "resultOffset": offset,
                    "resultRecordCount": self.PAGE_SIZE,
                },
                headers=self.HEADERS,
                timeout=REQUEST_TIMEOUT,
            )
            payload = response.json()
            if isinstance(payload, dict) and payload.get("error"):
                raise ValueError(f"ArcGIS layer returned an error: {payload['error']}")
            if not isinstance(payload, dict) or not isinstance(
                payload.get("features"), list
            ):
                raise ValueError("ArcGIS response is missing a features list")

            batch = payload["features"]
            features.extend(batch)
            if not payload.get("exceededTransferLimit") or not batch:
                return features
            offset += len(batch)

        raise ValueError(
            f"ArcGIS layer still had more records after {self.MAX_PAGES} pages"
        )

    @staticmethod
    def feature_parts(feature):
        """(attributes, geometry) of a feature, rejecting malformed ones."""
        if not isinstance(feature, dict):
            raise ValueError("ArcGIS feature must be an object")
        attributes = feature.get("attributes")
        geometry = feature.get("geometry")
        if not isinstance(attributes, dict):
            raise ValueError("ArcGIS feature has malformed attributes")
        if geometry is not None and not isinstance(geometry, dict):
            raise ValueError("ArcGIS feature has malformed geometry")
        return attributes, geometry or {}

    @staticmethod
    def point(geometry, attributes=None, lat_field=None, lng_field=None):
        """
        (latitude, longitude) from a point geometry requested in WGS84, or
        from the given attribute fields when the geometry is missing.
        Returns (None, None) when neither is usable.
        """
        x, y = geometry.get("x"), geometry.get("y")
        if (
            isinstance(x, (int, float)) and not isinstance(x, bool)
            and isinstance(y, (int, float)) and not isinstance(y, bool)
        ):
            return y, x
        if attributes and lat_field and lng_field:
            lat, lng = attributes.get(lat_field), attributes.get(lng_field)
            if (
                isinstance(lat, (int, float)) and not isinstance(lat, bool)
                and isinstance(lng, (int, float)) and not isinstance(lng, bool)
            ):
                return lat, lng
        return None, None

    def whole_count(self, value, field):
        """
        Customer counts arrive as ArcGIS Double fields (e.g. 32.0). Accept
        whole floats, and reject fractions and junk rather than rounding.
        """
        if isinstance(value, float) and value.is_integer():
            value = int(value)
        return self.parse_customer_count(value, field)

    @staticmethod
    def clean(value):
        if isinstance(value, str):
            return value.strip() or None
        return None
