"""Stage 8: interactive hexagon map (folium) and static figures (matplotlib).

Color is a single-hue sequential ramp on a log scale, with the same class
breaks for every layer so planned and unplanned can be compared directly.
"""

import json

import numpy as np
import pandas as pd

from . import OUTPUTS, REPO, hexgrid

# One hue, light -> dark (blue sequential ramp).
RAMP = ["#cde2fb", "#9ec5f4", "#6da7ec", "#2a78d6", "#1c5cab", "#0d366b"]
INK, MUTED, SURFACE = "#1a1a19", "#6b6b68", "#fcfcfb"
LAYERS = {"all": "All outages", "planned": "Planned", "unplanned": "Unplanned"}
EXTENTS = {  # west, south, east, north
    "Arizona": (-115.0, 31.2, -108.9, 37.1),
    "Phoenix metro": (-112.75, 33.15, -111.45, 33.95),
    "Tucson": (-111.25, 31.95, -110.65, 32.50),
}
MIN_VALUE = 1.0  # cells under one customer-hour are not drawn


def class_breaks(max_value):
    """Powers of ten from 1 up to the data maximum, at most len(RAMP) classes."""
    top = max(int(np.ceil(np.log10(max(max_value, 10)))), 2)
    lows = list(range(max(top - len(RAMP), 0), top))
    return [10.0 ** e for e in lows] + [10.0 ** top]


def _fmt(value):
    if value >= 1e6:
        return f"{value / 1e6:g}M"
    if value >= 1e3:
        return f"{value / 1e3:g}k"
    return f"{value:g}"


def _class_index(values, breaks):
    return np.clip(np.searchsorted(breaks, values, side="right") - 1, 0, len(breaks) - 2)


def _legend_html(breaks, title):
    colors = RAMP[-(len(breaks) - 1):]
    swatches = "".join(
        f'<div style="display:flex;align-items:center;gap:6px;margin-top:3px">'
        f'<span style="width:16px;height:12px;background:{c};border:1px solid #0001"></span>'
        f'<span>{_fmt(lo)} – {_fmt(hi)}</span></div>'
        for c, lo, hi in zip(colors, breaks[:-1], breaks[1:])
    )
    return (
        f'<div style="position:fixed;bottom:24px;left:12px;z-index:9999;background:{SURFACE};'
        f'padding:10px 12px;border-radius:6px;box-shadow:0 1px 4px #0003;'
        f'font:12px/1.3 system-ui,sans-serif;color:{INK}">'
        f'<div style="font-weight:600">{title}</div>'
        f'<div style="color:{MUTED}">per km², log scale</div>{swatches}'
        f'<div style="color:{MUTED};margin-top:4px">lightest class includes lower values</div></div>'
    )


ESRI = "https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/"
ESRI_ATTR = "Tiles &copy; Esri &mdash; Esri, HERE, Garmin, &copy; OpenStreetMap contributors"


SIZES = (8, 7, 6, 5)     # H3 resolutions offered by the size slider, small -> large
DEFAULT_OPACITY = 0.6

CONTROLS_HTML = """
<div id="ov-panel" style="position:fixed;top:12px;right:12px;z-index:9999;background:%(surface)s;
     padding:10px 12px;border-radius:6px;box-shadow:0 1px 4px #0003;width:210px;
     font:12px/1.35 system-ui,sans-serif;color:%(ink)s">
  <div style="font-weight:600">Outage type</div>
  <label style="display:block"><input type="radio" name="ov-type" value="0" checked> All outages</label>
  <label style="display:block"><input type="radio" name="ov-type" value="1"> Planned</label>
  <label style="display:block"><input type="radio" name="ov-type" value="2"> Unplanned</label>
  <div style="font-weight:600;margin-top:8px">Hexagon size <span id="ov-size-label" style="font-weight:400;color:%(muted)s"></span></div>
  <input id="ov-size" type="range" min="0" max="%(max_size)d" step="1" value="0" style="width:100%%">
  <div style="font-weight:600;margin-top:6px">Opacity <span id="ov-opacity-label" style="font-weight:400;color:%(muted)s"></span></div>
  <input id="ov-opacity" type="range" min="5" max="100" step="5" value="%(opacity)d" style="width:100%%">
  <label id="ov-outline-row" style="display:block;margin-top:6px"><input id="ov-outline" type="checkbox"> Outage polygons (largest 1,500)</label>
</div>
"""

CONTROLS_JS = """
window.addEventListener("load", function () {
  var map = %(map)s, outline = %(outline)s;
  var DATA = %(data)s, SIZES = %(sizes)s, WIDTHS = %(widths)s;
  var BREAKS = %(breaks)s, COLORS = %(colors)s, MIN = %(min_value)s;
  var renderer = L.canvas({padding: 0.5}), layer = null;
  var state = {type: 0, size: 0, opacity: %(opacity)d / 100};
  var fmt = function (v, d) { return v.toLocaleString("en-US", {maximumFractionDigits: d}); };
  var esc = function (t) { var e = document.createElement("span"); e.textContent = t; return e.innerHTML; };

  function color(density) {
    var i = 0;
    while (i < COLORS.length - 1 && density >= BREAKS[i + 1]) i++;
    return COLORS[i];
  }
  function style(f) {
    var p = f.properties;
    var c = color(p.h[state.type] / p.a);   // outline in the fill color: no pale gaps when zoomed out
    return {fillColor: c, fillOpacity: state.opacity, color: c, weight: 0.5, opacity: state.opacity};
  }
  function tip(l) {
    var p = l.feature.properties, t = state.type;
    var rows = [["Customer-hours", fmt(p.h[t], 0)], ["Per km\\u00b2", fmt(p.h[t] / p.a, 1)],
                ["Outages", fmt(p.n[t], 1)], ["Planned share", Math.round(100 * p.h[1] / Math.max(p.h[0], 1e-9)) + "%%"]];
    if (p.c) rows.push(["Top causes", esc(p.c)]);
    return "<table>" + rows.map(function (r) {
      return "<tr><th style='text-align:left;padding-right:8px'>" + r[0] + "</th><td>" + r[1] + "</td></tr>";
    }).join("") + "</table>";
  }
  function rebuild() {
    if (layer) map.removeLayer(layer);
    layer = L.geoJSON(DATA[SIZES[state.size]], {
      renderer: renderer, style: style,
      filter: function (f) { return f.properties.h[state.type] >= MIN; },
      onEachFeature: function (f, l) {
        l.on("mouseover", function () { l.setStyle({color: "%(ink)s", weight: 1.5, opacity: 1}); });
        l.on("mouseout", function () { layer.resetStyle(l); });
      }
    }).bindTooltip(tip, {sticky: true}).addTo(map);
    if (outline && map.hasLayer(outline)) outline.bringToFront();
    document.getElementById("ov-size-label").textContent = "about " + WIDTHS[state.size] + " km across";
  }
  function setOpacity() {
    document.getElementById("ov-opacity-label").textContent = Math.round(state.opacity * 100) + "%%";
    if (layer) layer.setStyle(style);
  }

  document.querySelectorAll("input[name=ov-type]").forEach(function (el) {
    el.addEventListener("change", function () { state.type = +el.value; rebuild(); });
  });
  document.getElementById("ov-size").addEventListener("input", function (e) { state.size = +e.target.value; rebuild(); });
  document.getElementById("ov-opacity").addEventListener("input", function (e) { state.opacity = e.target.value / 100; setOpacity(); });
  if (outline) {
    map.removeLayer(outline);
    document.getElementById("ov-outline").addEventListener("change", function (e) {
      if (e.target.checked) outline.addTo(map); else map.removeLayer(outline);
    });
  } else {
    document.getElementById("ov-outline-row").style.display = "none";
  }
  // Optional starting view from the address, e.g. outage_map.html#type=2&size=1&opacity=40
  location.hash.slice(1).split("&").forEach(function (kv) {
    var k = kv.split("=")[0], v = +kv.split("=")[1];
    if (isNaN(v)) return;
    if (k === "type" && v >= 0 && v <= 2) state.type = v;
    if (k === "size" && v >= 0 && v < SIZES.length) state.size = v;
    if (k === "opacity" && v >= 5 && v <= 100) state.opacity = v / 100;
  });
  document.querySelector("input[name=ov-type][value='" + state.type + "']").checked = true;
  document.getElementById("ov-size").value = state.size;
  document.getElementById("ov-opacity").value = state.opacity * 100;
  rebuild(); setOpacity();
});
"""


def _rollup(table, res):
    """Sum a resolution-8 cell table into larger hexagons."""
    import h3

    if res == hexgrid.DISPLAY_RES[0]:
        return table
    parent = table.index.map(lambda c: h3.cell_to_parent(c, res))
    return table.groupby(parent).sum()


def _hex_features(table, causes):
    """Compact GeoJSON: one feature per cell carrying all three outage types."""
    import h3

    features = []
    for cell, row in table.iterrows():
        ring = [[round(lng, 5), round(lat, 5)] for lat, lng in h3.cell_to_boundary(cell)]
        props = {
            "h": [round(float(row[f"{k}_customer_hours"]), 1) for k in LAYERS],
            "n": [round(float(row[f"{k}_outages"]), 2) for k in LAYERS],
            "a": round(h3.cell_area(cell, unit="km^2"), 3),
        }
        if causes is not None and cell in causes.index:
            props["c"] = causes[cell]
        features.append({"type": "Feature", "properties": props,
                         "geometry": {"type": "Polygon", "coordinates": [ring + ring[:1]]}})
    return {"type": "FeatureCollection", "features": features}


def interactive_map(table, causes=None, outages=None, path=OUTPUTS / "outage_map.html", sizes=SIZES):
    """Hexagon map with controls for outage type, hexagon size and opacity.

    table: resolution-8 cell table from hexgrid.aggregate; larger sizes are summed from it.
    causes: optional {resolution: Series cell -> top causes text} (or one Series for resolution 8).
    outages: optional GeoDataFrame; drawn as an outline layer (off by default).

    Color is customer-hours per square kilometre, so a place keeps its color
    when the hexagon size changes. Tooltips give the hexagon's totals.
    """
    import folium
    import h3

    if causes is None or isinstance(causes, pd.Series):
        causes = {hexgrid.DISPLAY_RES[0]: causes}
    tables = {res: _rollup(table, res) for res in sizes}
    density = max((t["all_customer_hours"] / [h3.cell_area(c, unit="km^2") for c in t.index]).max()
                  for t in tables.values())
    breaks = class_breaks(density)
    colors = RAMP[-(len(breaks) - 1):]
    data = {res: _hex_features(t[t["all_customer_hours"] >= MIN_VALUE], causes.get(res))
            for res, t in tables.items()}
    widths = [f"{h3.average_hexagon_edge_length(res, unit='km') * 3 ** 0.5:.2g}" for res in sizes]

    # Esri's canvas tiles load from a file opened straight off disk. OpenStreetMap's
    # own tile servers refuse such requests (no Referer header) with a 403.
    fmap = folium.Map(location=[33.6, -111.9], zoom_start=8, tiles=None,
                      prefer_canvas=True, control_scale=True)
    folium.TileLayer(ESRI + "World_Light_Gray_Base/MapServer/tile/{z}/{y}/{x}", attr=ESRI_ATTR,
                     name="Basemap", control=False, max_zoom=16).add_to(fmap)
    # Place and road names sit in their own pane so they stay readable above the hexagons.
    folium.map.CustomPane("labels", z_index=450, pointer_events=False).add_to(fmap)
    folium.TileLayer(ESRI + "World_Light_Gray_Reference/MapServer/tile/{z}/{y}/{x}", attr=ESRI_ATTR,
                     name="Labels", control=False, max_zoom=16, pane="labels").add_to(fmap)

    outline_name = "null"
    if outages is not None:
        big = outages[outages["geom_source"] != "point_circle"].nlargest(1500, "customer_hours")
        shapes = big[["geometry", "provider", "geom_source", "label"]].copy()
        shapes["Customer-hours"] = big["customer_hours"].map(lambda v: f"{v:,.0f}")
        shapes["Description"] = big["boundary_text"].fillna("")
        shapes["geometry"] = shapes.geometry.set_precision(1e-5)
        outline = folium.GeoJson(
            json.loads(shapes.to_json()),
            style_function=lambda f: {"fill": False, "color": "#e4572e", "weight": 1},
            tooltip=folium.GeoJsonTooltip(
                fields=["provider", "label", "Customer-hours", "geom_source", "Description"]),
        ).add_to(fmap)
        outline_name = outline.get_name()

    fill = {"surface": SURFACE, "ink": INK, "muted": MUTED, "opacity": int(DEFAULT_OPACITY * 100)}
    root = fmap.get_root()
    root.html.add_child(folium.Element(_legend_html(breaks, "Customer-hours without power")))
    root.html.add_child(folium.Element(CONTROLS_HTML % {**fill, "max_size": len(sizes) - 1}))
    root.script.add_child(folium.Element(CONTROLS_JS % {
        **fill, "map": fmap.get_name(), "outline": outline_name,
        "data": json.dumps(data, separators=(",", ":"), ensure_ascii=False).replace("</", "<\\/"),
        "sizes": json.dumps(list(sizes)), "widths": json.dumps(widths),
        "breaks": json.dumps(breaks), "colors": json.dumps(colors), "min_value": MIN_VALUE,
    }))
    fmap.save(str(path))
    return fmap


LABEL_PLACES = {
    "Arizona": ["Phoenix", "Tucson", "Flagstaff", "Yuma", "Prescott", "Kingman", "Sierra Vista",
                "Show Low", "Lake Havasu City", "Nogales", "Payson", "Casa Grande"],
    "Phoenix metro": ["Phoenix", "Mesa", "Scottsdale", "Glendale", "Chandler", "Buckeye", "Surprise",
                      "Tempe", "Gilbert", "Peoria", "Goodyear", "Queen Creek"],
    "Tucson": ["Tucson", "Marana", "Oro Valley", "Vail", "Sahuarita", "Catalina Foothills"],
}
MAJOR_ROADS = {"Arizona": ("motorway", "trunk"), "Phoenix metro": ("motorway", "trunk", "primary"),
               "Tucson": ("motorway", "trunk", "primary")}


def _places():
    with open(REPO / "dashboard" / "az_places.json", encoding="utf-8") as fh:
        return {name: (lat, lon) for name, lat, lon in json.load(fh)}


def static_figures(tables, roads=None, out_dir=OUTPUTS):
    """One PNG per extent, three panels each (all / planned / unplanned).

    roads: the OSM road table; its major roads are drawn for orientation, so
    the figures need no map-tile service.
    """
    import matplotlib.patheffects as pe
    import matplotlib.pyplot as plt
    from matplotlib.colors import BoundaryNorm, ListedColormap

    places = _places()
    major = None
    if roads is not None:
        major = roads[roads["highway"].isin(("motorway", "trunk", "primary"))][["highway", "geometry"]]
        major = major.drop_duplicates("geometry").to_crs(4326)
    paths = []
    for name, (west, south, east, north) in EXTENTS.items():
        res = 6 if name == "Arizona" else 8
        hexes = hexgrid.to_geodataframe(tables[res]).cx[west:east, south:north]
        breaks = class_breaks(hexes["all_customer_hours"].max() if len(hexes) else 10)
        breaks[0] = max(breaks[0], MIN_VALUE)
        cmap = ListedColormap(RAMP[-(len(breaks) - 1):])
        norm = BoundaryNorm(breaks, cmap.N)
        aspect = 1 / np.cos(np.radians((south + north) / 2))
        panel_w = 5.2
        panel_h = panel_w * (north - south) / (east - west) * aspect
        fig, axes = plt.subplots(1, 3, figsize=(3 * panel_w + 0.6, panel_h + 1.9), facecolor=SURFACE,
                                 constrained_layout=True)
        local_roads = None
        if major is not None:
            local_roads = major[major["highway"].isin(MAJOR_ROADS[name])].cx[west:east, south:north]
        for ax, (key, title) in zip(axes, LAYERS.items()):
            col = f"{key}_customer_hours"
            ax.set_facecolor("#f4f3f0")
            shown = hexes[hexes[col] >= breaks[0]]
            if len(shown):
                shown.plot(ax=ax, column=col, cmap=cmap, norm=norm, linewidth=0, zorder=2)
            if local_roads is not None and len(local_roads):
                local_roads.plot(ax=ax, color="#8a8984", linewidth=0.5, alpha=0.7, zorder=3)
            for place in LABEL_PLACES[name]:
                if place in places and south < places[place][0] < north and west < places[place][1] < east:
                    lat, lon = places[place]
                    ax.text(lon, lat, place, fontsize=7.5, color=INK, ha="center", va="center", zorder=4,
                            path_effects=[pe.withStroke(linewidth=2.2, foreground=SURFACE)])
            ax.set_xlim(west, east)
            ax.set_ylim(south, north)
            ax.set_aspect(aspect)
            ax.set_title(f"{title}\n{hexes[col].sum():,.0f} customer-hours", fontsize=11, color=INK,
                         loc="left")
            ax.set_xlabel("")
            ax.set_ylabel("")
            ax.set_xticks([])
            ax.set_yticks([])
            for spine in ax.spines.values():
                spine.set_color("#d9d8d4")
        bar = fig.colorbar(plt.cm.ScalarMappable(norm=norm, cmap=cmap), ax=axes, orientation="horizontal",
                           fraction=0.035, pad=0.03, aspect=50, ticks=breaks)
        bar.ax.set_xticklabels([_fmt(b) for b in breaks], color=MUTED, fontsize=9)
        bar.outline.set_visible(False)
        bar.set_label(f"Customer-hours without power per hexagon (log scale; under {_fmt(breaks[0])} "
                      "not drawn). Grey lines: major roads.", color=MUTED, fontsize=9)
        fig.suptitle(f"{name}: where outages cost the most customer-hours", fontsize=13, color=INK,
                     fontweight="bold")
        path = out_dir / f"heatmap_{name.lower().replace(' ', '_')}.png"
        fig.savefig(path, dpi=160, facecolor=SURFACE)
        plt.close(fig)
        paths.append(path)
    return paths
