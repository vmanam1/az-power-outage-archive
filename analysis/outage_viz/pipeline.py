"""Run every stage in order. Used by the notebook and by ``python -m outage_viz.pipeline``.

LLM stages reuse their caches, so reruns only send new strings. Without the
endpoint configured the pipeline still runs: boundaries fall back to the rule
parser and most causes stay "unknown".
"""

import argparse

import pandas as pd

from . import DERIVED, classify, hexgrid, llm, maps
from .load import load_observations
from .outages import build_outages
from .parse_boundaries import parse_boundaries
from .polygons import build_geometries
from .roads import load_roads

OUTAGES_GPKG = DERIVED / "outages.gpkg"
SHAPEFILE_DIR = DERIVED / "outages_shp"
TIME_COLUMNS = ["start_time", "first_seen", "last_seen", "restore_time"]


def run(use_llm=True, boundary_limit=None, make_maps=True, progress=True):
    obs, snapshots = load_observations()
    outages, combos = build_outages(obs, snapshots)

    labels_table = classify.classify_combos(combos, use_llm=use_llm, progress=progress)
    outages = outages.join(classify.label_outages(combos, labels_table))

    texts = outages.loc[outages["provider"].isin(["aps", "srp"]), ["boundary_text", "city"]]
    parses = parse_boundaries(texts, use_llm=use_llm, limit=boundary_limit, progress=progress)

    roads = load_roads()
    geo = build_geometries(outages, parses, roads, progress=progress)
    geo["parse_source"] = geo["boundary_text"].map(parses["source"])
    mapped = geo[geo["label"] != "not_an_outage"]

    shares = hexgrid.outage_cells(mapped)
    tables = hexgrid.aggregate(mapped, shares)
    causes = {res: hexgrid.top_causes(mapped, shares, res=res) for res in maps.SIZES}

    save(geo, tables)
    result = {"observations": obs, "snapshots": snapshots, "outages": geo, "mapped": mapped,
              "labels": labels_table, "parses": parses, "tables": tables, "causes": causes,
              "llm_used": use_llm and llm.available()}
    if make_maps:
        result["map"] = maps.interactive_map(tables[8], causes, mapped)
        result["figures"] = maps.static_figures(tables, roads)
    return result


def save(geo, tables):
    geo.to_file(OUTAGES_GPKG, layer="outages", driver="GPKG")
    # Shapefiles limit field names to 10 characters and have no datetime type.
    shp = geo.reset_index().copy()
    for col in TIME_COLUMNS:
        shp[col] = shp[col].dt.strftime("%Y-%m-%d %H:%M").fillna("")
    shp = shp.rename(columns={
        "outage_id": "outage_id", "start_time": "start", "first_seen": "first_seen",
        "last_seen": "last_seen", "restore_time": "restored", "n_snapshots": "snapshots",
        "peak_customers": "peak_cust", "duration_hours": "dur_hours", "customer_hours": "cust_hours",
        "boundary_text": "boundary", "cause_last": "cause", "comments_last": "comments",
        "event_active": "event", "subcategory": "subcat", "geom_source": "geom_src",
        "geom_note": "geom_note", "parse_source": "parse_src",
    }).drop(columns=["bbox_s", "bbox_w", "bbox_n", "bbox_e"])
    SHAPEFILE_DIR.mkdir(exist_ok=True)
    shp.to_file(SHAPEFILE_DIR / "outages.shp")
    for res, table in tables.items():
        table.to_csv(DERIVED / f"hex_res{res}.csv", float_format="%.3f")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--no-llm", action="store_true", help="skip the LLM stages")
    parser.add_argument("--boundary-limit", type=int, help="pilot: only parse this many new strings")
    args = parser.parse_args()
    result = run(use_llm=not args.no_llm, boundary_limit=args.boundary_limit)
    geo = result["outages"]
    print(pd.crosstab(geo["provider"], geo["geom_source"], margins=True))
    print(geo.groupby("label")["customer_hours"].agg(["size", "sum"]).round(0))


if __name__ == "__main__":
    main()
