"""Stage 6: give every outage a polygon.

Order of preference:
  osm_box           four street corners found in OpenStreetMap
  osm_partial       two or three corners; the open side is closed through the
                    outage's known point
  osm_intersection  circle around a matched street intersection
  utility_bbox      TEP/UES bounding box
  point_circle      circle around the known point (everything else, and any
                    OSM polygon that fails its checks)
"""

from itertools import product

import geopandas as gpd
import numpy as np
import pandas as pd
import shapely
from rapidfuzz import fuzz
from shapely.geometry import MultiPoint, Point, box
from tqdm import tqdm

from .roads import DIRECTION_CODES, METRIC_CRS, SUFFIX_CODES, core_name, normalize_name

SEARCH_RADII_M = (5_000, 15_000)
MATCH_THRESHOLD = 84
CORNER_GAP_M = 250          # streets that nearly meet still count as a corner
POINT_TOLERANCE_M = 500     # known point must be inside or this close
MAX_AREA_M2 = 150e6
MIN_AREA_M2 = 2_000
MIN_RADIUS_M, MAX_RADIUS_M = 100.0, 3_000.0
DEFAULT_RADIUS_FIT = (9.0, 0.6)  # ln(area m2) = a + b ln(customers); used until boxes exist
MIN_BOXES_FOR_FIT = 50


def _parts(norm):
    tokens = norm.split()
    direction = tokens[0] if len(tokens) > 1 and tokens[0] in DIRECTION_CODES else None
    suffix = tokens[-1] if len(tokens) > 1 and tokens[-1] in SUFFIX_CODES else None
    return direction, core_name(norm), suffix


def name_score(query_norm, cand_norm):
    """0-100 similarity between two normalized street names."""
    if query_norm == cand_norm:
        return 100.0
    q_dir, q_core, q_suf = _parts(query_norm)
    c_dir, c_core, c_suf = _parts(cand_norm)
    if q_core == c_core:
        score = 98.0
    elif len(q_core) >= 5 and not q_core.replace(" ", "").isdigit():
        score = fuzz.ratio(q_core, c_core) - 8.0
    else:
        return 0.0
    if q_suf and c_suf and q_suf != c_suf:
        # 36th St and 36th Ave are different roads; Oak Rd vs Oak Dr is
        # more often a labelling slip.
        if q_core.replace(" ", "").isdigit():
            return 0.0
        score -= 10.0
    if q_dir and c_dir and q_dir != c_dir:
        score -= 4.0
    return score


class RoadMatcher:
    def __init__(self, roads):
        self.roads = roads
        self.geoms = roads.geometry.to_numpy()
        self.norms = roads["norm"].to_numpy()
        self.cores = roads["core"].to_numpy()
        self.sindex = roads.sindex

    def local(self, x, y, radius):
        return self.sindex.query(box(x - radius, y - radius, x + radius, y + radius))

    def find(self, idx, name):
        """Geometry of the best-matching street among road rows ``idx``."""
        query = normalize_name(name)
        if not query:
            return None
        norms = self.norms[idx]
        core = core_name(query)
        # Cheap pre-filter: same core first, fuzzy only when that finds nothing.
        pool = np.unique(norms[self.cores[idx] == core])
        if len(pool) == 0:
            pool = np.unique(norms)
        scores = {n: name_score(query, n) for n in pool}
        best = max(scores.values(), default=0)
        if best < MATCH_THRESHOLD:
            return None
        keep = [n for n, s in scores.items() if s >= best - 0.5]
        return shapely.union_all(self.geoms[idx[np.isin(norms, keep)]])


def _corner(geom_a, geom_b, point):
    """Where two streets meet, choosing the meeting point nearest ``point``."""
    if geom_a is None or geom_b is None:
        return None
    hit = geom_a.intersection(geom_b)
    if hit.is_empty:
        if geom_a.distance(geom_b) > CORNER_GAP_M:
            return None
        pa, pb = shapely.ops.nearest_points(geom_a, geom_b)
        return Point((pa.x + pb.x) / 2, (pa.y + pb.y) / 2)
    candidates = [g.representative_point() if g.geom_type != "Point" else g
                  for g in getattr(hit, "geoms", [hit])]
    return min(candidates, key=point.distance)


def _check(polygon, point):
    if polygon is None or polygon.is_empty or not polygon.is_valid:
        return False
    if not MIN_AREA_M2 <= polygon.area <= MAX_AREA_M2:
        return False
    return polygon.distance(point) <= POINT_TOLERANCE_M


def _foot(geom, point):
    """Nearest point on a street to the outage's known point."""
    return None if geom is None else shapely.ops.nearest_points(geom, point)[0]


def _extent_box(feet_1, feet_2, point):
    """Parallelogram bounded by four streets that need not meet each other.

    Boundary text often means "between A and B, and between C and D" where the
    streets never actually cross. Each street's nearest point to the known
    point fixes one side; a missing side is mirrored through the known point.
    Returns (polygon, number of mirrored sides) or (None, 0).
    """
    centre = np.array([point.x, point.y])
    axes, mirrored = [], 0
    for feet in (feet_1, feet_2):
        pts = [None if f is None else np.array([f.x, f.y]) for f in feet]
        if pts[0] is None and pts[1] is None:
            return None, 0
        for i in (0, 1):
            if pts[i] is None:
                pts[i] = 2 * centre - pts[1 - i]
                mirrored += 1
        axes.append(pts)
    (a, b), (c, d) = axes
    u, v = b - a, d - c
    len_u, len_v = np.linalg.norm(u), np.linalg.norm(v)
    if min(len_u, len_v) < 50:
        return None, 0
    u, v = u / len_u, v / len_v
    if abs(u[0] * v[1] - u[1] * v[0]) < 0.35:  # the two pairs run the same way
        return None, 0
    corners = []
    for p, q in ((a, c), (a, d), (b, d), (b, c)):
        # Side through p runs along v; side through q runs along u.
        s, _ = np.linalg.solve(np.column_stack([v, -u]), q - p)
        corners.append(p + s * v)
    return shapely.Polygon(corners), mirrored


def _between_two(foot_a, foot_b, point):
    """'A and B' naming two parallel streets: a square spanning the gap."""
    if foot_a is None or foot_b is None:
        return None
    a, b = np.array([foot_a.x, foot_a.y]), np.array([foot_b.x, foot_b.y])
    centre = np.array([point.x, point.y])
    if np.dot(a - centre, b - centre) >= 0:  # both streets on the same side
        return None
    u = b - a
    half = np.array([-u[1], u[0]]) / 2
    return shapely.Polygon([a - half, a + half, b + half, b - half])


def street_polygon(parse, point, matcher):
    """Return (geometry, source, note) for one parsed boundary, or (None, None, note)."""
    kind = parse["type"]
    if kind not in ("box", "partial", "intersection"):
        return None, None, kind
    pair_1, pair_2 = parse["pair_1"], parse["pair_2"]
    note = "streets not found"
    for radius in SEARCH_RADII_M:
        idx = matcher.local(point.x, point.y, radius)
        if len(idx) == 0:
            continue
        g1 = [matcher.find(idx, s) if s else None for s in pair_1]
        g2 = [matcher.find(idx, s) if s else None for s in pair_2]
        wanted = sum(s is not None for s in pair_1 + pair_2)
        found = sum(g is not None for g in g1 + g2)
        note = f"{found}/{wanted} streets matched"

        if kind == "intersection":
            corner = _corner(g1[0], g2[0], point)
            if corner is not None and corner.distance(point) <= MAX_RADIUS_M:
                return corner, "osm_intersection", note
            poly = _between_two(_foot(g1[0], point), _foot(g2[0], point), point)
            if _check(poly, point):
                return poly, "osm_partial", note + ", between two parallel streets"
            continue

        # Best case: all four streets really cross, so use the true corners.
        # corners[i][j] is where pair_1[i] meets pair_2[j].
        corners = [_corner(g1[i], g2[j], point) for i, j in product((0, 1), (0, 1))]
        if all(c is not None for c in corners):
            poly = MultiPoint(corners).convex_hull
            if _check(poly, point) and poly.contains(point):
                return poly, "osm_box", note + ", 4 corners"

        poly, mirrored = _extent_box([_foot(g, point) for g in g1], [_foot(g, point) for g in g2], point)
        if _check(poly, point):
            if mirrored == 0:
                return poly, "osm_box", note + ", extent box"
            return poly, "osm_partial", note + f", {mirrored} side(s) mirrored"
    return None, None, note


def fit_radius_model(customers, areas):
    """Least-squares fit of ln(area) on ln(customers) from the OSM boxes."""
    if len(customers) < MIN_BOXES_FOR_FIT:
        return DEFAULT_RADIUS_FIT
    x = np.log(np.clip(np.asarray(customers, float), 1, None))
    slope, intercept = np.polyfit(x, np.log(np.asarray(areas, float)), 1)
    return float(intercept), float(slope)


def circle_radius(customers, model):
    intercept, slope = model
    area = np.exp(intercept + slope * np.log(max(float(customers), 1.0)))
    return float(np.clip(np.sqrt(area / np.pi), MIN_RADIUS_M, MAX_RADIUS_M))


def build_geometries(outages, parses, roads, progress=True):
    """Attach a polygon to every outage. Returns a GeoDataFrame in WGS84."""
    matcher = RoadMatcher(roads)
    points = gpd.GeoSeries(gpd.points_from_xy(outages["lon"], outages["lat"]),
                           index=outages.index, crs=4326).to_crs(METRIC_CRS)
    geoms, sources, notes = {}, {}, {}

    has_text = outages["boundary_text"].notna() & outages["boundary_text"].isin(parses.index)
    rows = outages[has_text]
    parse_records = parses.to_dict("index")
    for oid, text in tqdm(rows["boundary_text"].items(), total=len(rows),
                          desc="street polygons", disable=not progress):
        geom, source, note = street_polygon(parse_records[text], points[oid], matcher)
        notes[oid] = note
        if geom is not None:
            geoms[oid], sources[oid] = geom, source

    # TEP/UES bounding boxes.
    boxed = outages.dropna(subset=["bbox_s", "bbox_n", "bbox_w", "bbox_e"])
    if len(boxed):
        rects = gpd.GeoSeries(
            [box(r.bbox_w, r.bbox_s, r.bbox_e, r.bbox_n) for r in boxed.itertuples()],
            index=boxed.index, crs=4326,
        ).to_crs(METRIC_CRS)
        for oid, rect in rects.items():
            if _check(rect, points[oid]):
                geoms[oid], sources[oid] = rect, "utility_bbox"

    # Circle size learned from the street boxes: area as a function of customers.
    box_ids = [oid for oid, s in sources.items() if s == "osm_box"]
    model = fit_radius_model(outages.loc[box_ids, "peak_customers"], [geoms[o].area for o in box_ids])

    final, final_source = [], []
    for oid, customers in outages["peak_customers"].items():
        source = sources.get(oid, "point_circle")
        if source == "osm_intersection":
            geom = geoms[oid].buffer(circle_radius(customers, model))
        elif source == "point_circle":
            geom = points[oid].buffer(circle_radius(customers, model))
        else:
            geom = geoms[oid]
        final.append(geom)
        final_source.append(source)

    out = gpd.GeoDataFrame(outages.copy(), geometry=final, crs=METRIC_CRS)
    out["geom_source"] = final_source
    out["geom_note"] = pd.Series(notes).reindex(out.index)
    out["area_km2"] = out.geometry.area / 1e6
    out = out.to_crs(4326)
    out.attrs["radius_model"] = model
    return out
