import math

import requests

from providers.base import BaseProvider
from scripts.config import REQUEST_TIMEOUT
from scripts.http import request_with_retries
from scripts.logger import logger
from scripts.utils import format_iso_utc


class KubraStormCenterProvider(BaseProvider):
    """
    Reader for Kubra Storm Center outage maps (used by SDG&E and PNM).

    A Storm Center view is identified by a storm center ID and a view ID,
    both visible in the map's own requests to kubra.io. Each run:

    1. ``currentState`` names the live data folders: the summary
       (``interval_generation_data``) and the outage tiles
       (``cluster_interval_generation_data``, with a ``{qkh}`` placeholder).
    2. The view's configuration gives the map's zoom range and bounding box,
       and the id of its outage ("cluster") layer.
    3. The summary gives the utility's totals, including customers served.
    4. Outage tiles are JSON files named by Bing-style quadkey. A missing
       tile (HTTP 404) is an empty area. Each item is either one outage or a
       cluster of nearby outages. The walk starts with the tiles covering the
       bounding box at the minimum zoom, and wherever a tile holds a cluster
       it fetches that tile's four children one zoom deeper, until no
       clusters remain.

    Cluster items list their member outages with every detail except their
    own location. If the walk reaches the maximum zoom or its request cap,
    the remaining clusters' members are recorded at the cluster's location
    rather than dropped. Locations arrive as Google encoded polylines.
    """

    STORM_CENTER_ID = None
    VIEW_ID = None
    BASE = "https://kubra.io"
    HEADERS = {"User-Agent": "az-power-outage-archive/1.0"}
    # Calm days need under 20 tile requests; this cap keeps a large storm
    # from stalling the hourly run (beyond it, clusters are expanded in place).
    MAX_TILE_REQUESTS = 800

    def get_source(self):
        return f"{self.name.upper()} Kubra Storm Center"

    # ---- HTTP -------------------------------------------------------------

    def _get_json(self, url, params=None):
        response = request_with_retries(
            requests.get, url, params=params, headers=self.HEADERS,
            timeout=REQUEST_TIMEOUT,
        )
        return response.json()

    def _get_tile(self, url):
        """A tile's items, or [] when the tile does not exist (empty area)."""
        try:
            payload = self._get_json(url)
        except requests.HTTPError as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status in (403, 404):
                return []
            raise
        items = payload.get("file_data") if isinstance(payload, dict) else None
        if not isinstance(items, list):
            raise ValueError("Kubra tile is missing file_data")
        return items

    # ---- Geometry ---------------------------------------------------------

    @staticmethod
    def decode_polyline(encoded):
        """Decode a Google encoded polyline into [(lat, lng), ...]."""
        points, index, lat, lng = [], 0, 0, 0
        while index < len(encoded):
            for axis in (0, 1):
                shift, result = 0, 0
                while True:
                    byte = ord(encoded[index]) - 63
                    index += 1
                    result |= (byte & 0x1F) << shift
                    shift += 5
                    if byte < 0x20:
                        break
                delta = ~(result >> 1) if result & 1 else result >> 1
                if axis == 0:
                    lat += delta
                else:
                    lng += delta
            points.append((lat / 1e5, lng / 1e5))
        return points

    @staticmethod
    def tile_xy(latitude, longitude, zoom):
        n = 2 ** zoom
        x = int((longitude + 180.0) / 360.0 * n)
        lat_r = math.radians(latitude)
        y = int((1.0 - math.log(math.tan(lat_r) + 1 / math.cos(lat_r)) / math.pi) / 2.0 * n)
        return min(n - 1, max(0, x)), min(n - 1, max(0, y))

    @staticmethod
    def quadkey(x, y, zoom):
        digits = []
        for i in range(zoom, 0, -1):
            mask = 1 << (i - 1)
            digit = (1 if x & mask else 0) + (2 if y & mask else 0)
            digits.append(str(digit))
        return "".join(digits)

    def _item_point(self, item):
        try:
            encoded = item["geom"]["p"][0]
            return self.decode_polyline(encoded)[0], encoded
        except (KeyError, IndexError, TypeError):
            raise ValueError("Kubra item has no point geometry")

    # ---- Text fields ------------------------------------------------------

    @staticmethod
    def _label(value):
        """
        Kubra text fields are {"EN-US": ..., "es-US": ..., "orig": ...}.
        Causes read "Title: explanation"; keep the title.
        """
        if isinstance(value, dict):
            value = value.get("EN-US") or value.get("orig")
        if not isinstance(value, str) or not value.strip():
            return None
        text = value.strip()
        return text.split(": ", 1)[0].strip() if ": " in text else text

    def _customers(self, desc):
        cust = desc.get("cust_a")
        value = cust.get("val") if isinstance(cust, dict) else cust
        return self.parse_customer_count(value, "cust_a")

    def _record(self, desc, latitude, longitude, note=None):
        comments = [c for c in (
            self._label(desc.get("crew_status")),
            desc.get("comments").strip() if isinstance(desc.get("comments"), str) and desc.get("comments").strip() else None,
            note,
        ) if c]
        incident = desc.get("inc_id")
        return {
            "latitude": latitude,
            "longitude": longitude,
            "customers": self._customers(desc),
            "cause": self._label(desc.get("cause")),
            "comments": ". ".join(comments) if comments else None,
            "start_time": format_iso_utc(desc.get("start_time")),
            "etr": format_iso_utc(desc.get("etr")),
            "incident_id": str(incident) if incident not in (None, "") else None,
        }

    # ---- Main -------------------------------------------------------------

    def fetch_data(self):
        try:
            api = f"{self.BASE}/stormcenter/api/v1/stormcenters/{self.STORM_CENTER_ID}/views/{self.VIEW_ID}"
            state = self._get_json(f"{api}/currentState", {"preview": "false"})
            data = state.get("data") or {}
            summary_path = data.get("interval_generation_data")
            cluster_path = data.get("cluster_interval_generation_data")
            deployment = state.get("stormcenterDeploymentId")
            if not (summary_path and cluster_path and deployment):
                raise ValueError("Kubra currentState is missing its data folders")

            config = self._get_json(f"{api}/configuration/{deployment}", {"preview": "false"})
            map_cfg = (config.get("config") or {}).get("map") or {}
            min_zoom, max_zoom = map_cfg.get("minZoom"), map_cfg.get("maxZoom")
            bbox = map_cfg.get("allowedBBox")
            if not (isinstance(min_zoom, int) and isinstance(max_zoom, int)
                    and isinstance(bbox, list) and len(bbox) == 4):
                raise ValueError("Kubra configuration has no usable zoom range or bounding box")
            layer_id = self._cluster_layer_id(config)

            totals = self._summary_totals(summary_path)

            outages = self._walk(cluster_path, layer_id, min_zoom, max_zoom, bbox)
            customers_affected = sum(o["customers"] for o in outages)

            expected = totals.get("total_outages")
            if isinstance(expected, int) and expected != len(outages):
                logger.warning(
                    "%s: tile walk found %d outages; the map's summary says %d",
                    self.name.upper(), len(outages), expected,
                )

            summary = {
                "outage_count": len(outages),
                "customers_affected": customers_affected,
            }
            served = totals.get("total_cust_s")
            if isinstance(served, int) and not isinstance(served, bool) and served >= customers_affected:
                summary["total_customers"] = served

            return self.validate_snapshot({
                "metadata": self.build_metadata(),
                "summary": summary,
                "outages": outages,
            })

        except (requests.RequestException, ValueError, TypeError, KeyError) as e:
            raise RuntimeError(f"Failed to fetch {self.name.upper()} outage data: {e}")

    @staticmethod
    def _cluster_layer_id(config):
        layers = ((config.get("config") or {}).get("layers") or {}).get("data") or {}
        for layer in layers.get("interval_generation_data") or []:
            if isinstance(layer, dict) and str(layer.get("type", "")).startswith("CLUSTER_LAYER"):
                return layer.get("id") or "cluster-1"
        return "cluster-1"

    def _summary_totals(self, summary_path):
        payload = self._get_json(f"{self.BASE}/{summary_path}/public/summary-1/data.json")
        try:
            totals = payload["summaryFileData"]["totals"][0]
        except (KeyError, IndexError, TypeError):
            raise ValueError("Kubra summary has no totals")
        return totals if isinstance(totals, dict) else {}

    def _tile_url(self, cluster_path, layer_id, quadkey):
        folder = cluster_path.replace("{qkh}", quadkey[-3:][::-1])
        return f"{self.BASE}/{folder}/public/{layer_id}/{quadkey}.json"

    def _walk(self, cluster_path, layer_id, min_zoom, max_zoom, bbox):
        south, west, north, east = bbox
        x0, y0 = self.tile_xy(north, west, min_zoom)
        x1, y1 = self.tile_xy(south, east, min_zoom)
        level = [self.quadkey(x, y, min_zoom) for x in range(x0, x1 + 1) for y in range(y0, y1 + 1)]
        if len(level) > self.MAX_TILE_REQUESTS:
            raise ValueError("Kubra bounding box needs more tiles than the request cap")

        leaves = {}       # dedupe key -> record
        unresolved = []   # (cluster item, lat, lng) recorded in place
        # Every queued tile is counted against the cap when it is queued, so
        # a tile that has been queued is always fetched and no cluster is
        # silently dropped.
        reserved = len(level)
        zoom = min_zoom

        while level:
            next_level = []
            for qk in level:
                tile_clusters = []
                for item in self._get_tile(self._tile_url(cluster_path, layer_id, qk)):
                    if not isinstance(item, dict) or not isinstance(item.get("desc"), dict):
                        raise ValueError("Kubra tile item is malformed")
                    desc = item["desc"]
                    (lat, lng), encoded = self._item_point(item)
                    if desc.get("cluster"):
                        tile_clusters.append((item, lat, lng))
                        continue
                    # A single outage can show up again one zoom deeper.
                    key = (encoded, desc.get("start_time"), desc.get("etr"), str(desc.get("cust_a")))
                    leaves.setdefault(key, self._record(desc, lat, lng))
                if not tile_clusters:
                    continue
                if zoom >= max_zoom or reserved + 4 > self.MAX_TILE_REQUESTS:
                    unresolved.extend(tile_clusters)
                else:
                    next_level.extend(qk + d for d in "0123")
                    reserved += 4
            level = next_level
            zoom += 1

        if unresolved:
            logger.warning(
                "%s: %d cluster(s) recorded at their cluster location "
                "(max zoom or request cap reached after %d tiles)",
                self.name.upper(), len(unresolved), reserved,
            )
        records = list(leaves.values())
        for item, lat, lng in unresolved:
            records.extend(self._expand_cluster(item["desc"], lat, lng))
        return records

    def _expand_cluster(self, desc, latitude, longitude):
        note = "Location approximate (grouped on the utility's map)"
        members = desc.get("outages")
        if isinstance(members, list) and members:
            return [self._record(m, latitude, longitude, note) for m in members if isinstance(m, dict)]
        # No member list: keep the cluster as one record with its totals.
        record = self._record(desc, latitude, longitude, note)
        count = desc.get("n_out")
        if isinstance(count, int) and count > 1:
            record["comments"] = f"{count} outages grouped. " + (record["comments"] or "")
        return [record]
