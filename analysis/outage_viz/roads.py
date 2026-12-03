"""Stage 5: Arizona road network from OpenStreetMap, with a normalized-name index.

The Geofabrik extract is downloaded once into analysis/osm/ (not committed:
it is ~200 MB). All lookups after that are local.
"""

import re

import geopandas as gpd
import pandas as pd
import requests

from . import OSM_DIR

PBF_URL = "https://download.geofabrik.de/north-america/us/arizona-latest.osm.pbf"
PBF_PATH = OSM_DIR / "arizona-latest.osm.pbf"
ROADS_PATH = OSM_DIR / "roads.parquet"
METRIC_CRS = "EPSG:26912"  # UTM zone 12N, metres, covers Arizona

SKIP_HIGHWAY = {"footway", "path", "cycleway", "steps", "pedestrian", "bridleway", "corridor",
                "proposed", "construction", "platform", "elevator", "bus_stop", "rest_area"}

DIRECTIONS = {"north": "n", "south": "s", "east": "e", "west": "w",
              "northeast": "ne", "northwest": "nw", "southeast": "se", "southwest": "sw"}
SUFFIXES = {
    "street": "st", "avenue": "ave", "av": "ave", "road": "rd", "drive": "dr", "boulevard": "blvd",
    "lane": "ln", "highway": "hwy", "trail": "trl", "parkway": "pkwy", "pky": "pkwy", "place": "pl",
    "court": "ct", "circle": "cir", "terrace": "ter", "freeway": "fwy", "route": "rte",
    "mountain": "mtn", "mount": "mt", "saint": "st", "fort": "ft", "county": "co", "state": "sr",
    "interstate": "i", "expressway": "expy", "crossing": "xing", "point": "pt", "heights": "hts",
    "junction": "jct", "tl": "trl", "tr": "trl", "wy": "way", "pwy": "pkwy", "bl": "blvd", "pkway": "pkwy", "creek": "crk", "canyon": "cyn", "valley": "vly", "ranch": "rnch",
}
SUFFIX_CODES = set(SUFFIXES.values()) | {"way", "loop", "pass", "run", "row", "path", "walk"}
DIRECTION_CODES = set(DIRECTIONS.values())
ORDINAL = re.compile(r"^(\d+)(st|nd|rd|th)$")
# 'AZ 188', 'N HWY 188', 'State Route 188', 'I 17', 'US 60', 'AZ 101 Loop' -> one form.
NUMBERED_ROUTE = re.compile(
    r"^(?:[nsew] )?(?:(?:us|az|sr|i|hwy|rte|loop|sr rte|us hwy|sr hwy|az hwy|sr loop|az loop) )+(\d+[a-z]?)(?: loop)?$"
)


def normalize_name(name):
    """'North 36th Street' and 'N 36TH  ST' both become 'n 36 st'."""
    if not name:
        return ""
    tokens = re.sub(r"[^a-z0-9 ]", " ", str(name).lower().replace("'", "")).split()
    out = []
    for tok in tokens:
        tok = DIRECTIONS.get(tok, tok)
        tok = SUFFIXES.get(tok, tok)
        match = ORDINAL.match(tok)
        out.append(match.group(1) if match else tok)
    return " ".join(out)


def core_name(normalized):
    """Drop leading direction and trailing street type: 'n 36 st' -> '36'."""
    numbered = NUMBERED_ROUTE.match(normalized)
    if numbered:
        return f"hwy {numbered.group(1)}"
    tokens = normalized.split()
    if len(tokens) > 1 and tokens[0] in DIRECTION_CODES:
        tokens = tokens[1:]
    if len(tokens) > 1 and tokens[-1] in SUFFIX_CODES:
        tokens = tokens[:-1]
    return " ".join(tokens)


def download_extract(force=False):
    if PBF_PATH.exists() and not force:
        return PBF_PATH
    with requests.get(PBF_URL, stream=True, timeout=120) as resp:
        resp.raise_for_status()
        tmp = PBF_PATH.with_suffix(".part")
        with open(tmp, "wb") as fh:
            for chunk in resp.iter_content(1 << 20):
                fh.write(chunk)
        tmp.rename(PBF_PATH)
    return PBF_PATH


def _tag(other_tags, key):
    return other_tags.str.extract(rf'"{key}"=>"([^"]*)"', expand=False)


def build_roads(force=False):
    """Extract named roads from the PBF and cache them as GeoParquet."""
    if ROADS_PATH.exists() and not force:
        return ROADS_PATH
    download_extract()
    lines = gpd.read_file(PBF_PATH, layer="lines", engine="pyogrio",
                          columns=["name", "highway", "other_tags"], where="highway IS NOT NULL")
    lines = lines[~lines["highway"].isin(SKIP_HIGHWAY)]
    tags = lines["other_tags"].fillna("")
    names = pd.DataFrame({
        "name": lines["name"],
        "alt_name": _tag(tags, "alt_name"),
        "old_name": _tag(tags, "old_name"),
        "official_name": _tag(tags, "official_name"),
        "ref": _tag(tags, "ref"),
    })
    # One row per (segment, name variant) so every alias is searchable.
    long = names.stack().str.split(";").explode().str.strip()
    long = long.dropna()
    long = long[long != ""].rename("label").reset_index(level=1, drop=True)
    roads = lines[["highway", "geometry"]].join(long, how="inner")
    roads["norm"] = roads["label"].map(normalize_name)
    roads["core"] = roads["norm"].map(core_name)
    roads = roads[roads["norm"] != ""].to_crs(METRIC_CRS).reset_index(drop=True)
    roads.to_parquet(ROADS_PATH)
    return ROADS_PATH


def load_roads():
    build_roads()
    roads = gpd.read_parquet(ROADS_PATH)
    roads.sindex  # build once
    return roads
