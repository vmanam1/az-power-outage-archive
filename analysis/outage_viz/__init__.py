"""Outage heatmap pipeline: snapshots -> outages -> polygons -> hexagons -> maps."""

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
ANALYSIS = REPO / "analysis"
DATA_DIR = REPO / "data"
DERIVED = ANALYSIS / "derived"
OUTPUTS = ANALYSIS / "outputs"
OSM_DIR = ANALYSIS / "osm"

# The collection code (dashboard/, scripts/) is imported for shared helpers.
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

for _d in (DERIVED, OUTPUTS, OSM_DIR):
    _d.mkdir(parents=True, exist_ok=True)

COOPS = ("trico", "mohave", "navopache", "dixie", "garkane")
