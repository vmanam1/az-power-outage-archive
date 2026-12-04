"""Stage 7: spread each outage's customer-hours over H3 hexagons.

Each polygon is filled with fine cells and its totals are split evenly among
them, which approximates area weighting. The fine cells are then rolled up
to the display resolutions. Totals are conserved exactly.
"""

import geopandas as gpd
import h3
import numpy as np
import pandas as pd
import shapely
from shapely.geometry import Polygon

FINE_RES = 10
DISPLAY_RES = (8, 6)
MAX_FINE_CELLS = 4_000   # larger polygons are filled one resolution coarser
METRICS = ("customer_hours", "outages", "customers")
GROUPS = ("all", "planned", "unplanned", "unknown")


def _cells(geom, lat, lon):
    """Fine-resolution cells covering a polygon; never empty."""
    res = FINE_RES
    while True:
        cells = h3.geo_to_cells(geom, res=res)
        if len(cells) <= MAX_FINE_CELLS or res <= DISPLAY_RES[0]:
            break
        res -= 1
    if not cells:
        cells = [h3.latlng_to_cell(lat, lon, res)]
    return cells, res


def outage_cells(outages):
    """Long table: one row per (outage, display-resolution-8 cell) with its share."""
    records = []
    for row in outages.itertuples():
        geom = row.geometry
        if geom.geom_type == "MultiPolygon":
            geom = max(geom.geoms, key=lambda g: g.area)
        centroid = geom.representative_point()
        cells, res = _cells(geom, centroid.y, centroid.x)
        parents = pd.Series([h3.cell_to_parent(c, DISPLAY_RES[0]) if res > DISPLAY_RES[0] else c
                             for c in cells]).value_counts(normalize=True)
        for cell, share in parents.items():
            records.append((row.Index, cell, share))
    return pd.DataFrame(records, columns=["outage_id", "cell", "share"])


def aggregate(outages, shares=None):
    """Return {resolution: DataFrame indexed by cell} with one column per group x metric."""
    if shares is None:
        shares = outage_cells(outages)
    cols = outages[["customer_hours", "peak_customers", "label"]]
    long = shares.join(cols, on="outage_id")
    long["customer_hours"] *= long["share"]
    long["customers"] = long["peak_customers"] * long["share"]
    long["outages"] = long["share"]

    tables = {}
    for res in DISPLAY_RES:
        cell = long["cell"] if res == DISPLAY_RES[0] else long["cell"].map(lambda c: h3.cell_to_parent(c, res))
        frames = {}
        for group in GROUPS:
            mask = slice(None) if group == "all" else long["label"] == group
            summed = long.loc[mask].groupby(cell[mask])[list(METRICS)].sum()
            frames[group] = summed.add_prefix(f"{group}_")
        table = pd.concat(frames.values(), axis=1).fillna(0.0)
        table.index.name = "cell"
        tables[res] = table
    return tables


def to_geodataframe(table):
    """Attach hexagon outlines (WGS84) to a cell table."""
    polys = [Polygon([(lng, lat) for lat, lng in h3.cell_to_boundary(c)]) for c in table.index]
    return gpd.GeoDataFrame(table.reset_index(), geometry=polys, crs=4326)


def top_causes(outages, shares, n=3, res=DISPLAY_RES[0]):
    """Most common causes per cell at the given resolution, by customer-hours, for tooltips."""
    long = shares.join(outages[["customer_hours", "cause_last"]], on="outage_id")
    if res != DISPLAY_RES[0]:
        long["cell"] = long["cell"].map(lambda c: h3.cell_to_parent(c, res))
    long["customer_hours"] *= long["share"]
    long["cause_last"] = long["cause_last"].fillna("not stated")
    ranked = (long.groupby(["cell", "cause_last"])["customer_hours"].sum()
              .sort_values(ascending=False).reset_index())
    ranked = ranked.groupby("cell").head(n)
    return ranked.groupby("cell")["cause_last"].agg("; ".join)
