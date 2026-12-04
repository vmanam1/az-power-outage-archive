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
        f'<div style="color:{MUTED}">per hexagon, log scale</div>{swatches}'
        f'<div style="color:{MUTED};margin-top:4px">under {_fmt(breaks[0])} not drawn</div></div>'
    )


ESRI = "https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/"
ESRI_ATTR = "Tiles &copy; Esri &mdash; Esri, HERE, Garmin, &copy; OpenStreetMap contributors"


def interactive_map(table, causes=None, outages=None, path=OUTPUTS / "outage_map.html"):
    """Hexagon map with a radio choice of All / Planned / Unplanned.

    table: resolution-8 cell table from hexgrid.aggregate.
    causes: optional Series cell -> top causes text.
    outages: optional GeoDataFrame; drawn as an outline layer (off by default).
    """
    import folium
    from folium.plugins import GroupedLayerControl

    breaks = class_breaks(table["all_customer_hours"].max())
    breaks[0] = max(breaks[0], MIN_VALUE)
    colors = RAMP[-(len(breaks) - 1):]
    hexes = hexgrid.to_geodataframe(table)
    hexes["causes"] = hexes["cell"].map(causes).fillna("") if causes is not None else ""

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
    groups = []
    for key, title in LAYERS.items():
        value = hexes[f"{key}_customer_hours"]
        sub = hexes.loc[value >= breaks[0], ["geometry", "causes"]].copy()
        sub["fill"] = [colors[i] for i in _class_index(value[sub.index].to_numpy(), breaks)]
        sub["Customer-hours"] = value[sub.index].map(lambda v: f"{v:,.0f}")
        sub["Outages"] = hexes.loc[sub.index, f"{key}_outages"].map(lambda v: f"{v:,.1f}")
        sub["Planned share"] = (hexes.loc[sub.index, "planned_customer_hours"]
                                / hexes.loc[sub.index, "all_customer_hours"].clip(lower=1e-9)
                                ).map(lambda v: f"{v:.0%}")
        sub = sub.rename(columns={"causes": "Top causes"})
        sub["geometry"] = sub.geometry.set_precision(1e-5)
        group = folium.FeatureGroup(name=title, show=(key == "all"))
        folium.GeoJson(
            json.loads(sub.to_json()),
            style_function=lambda f: {"fillColor": f["properties"]["fill"], "fillOpacity": 0.78,
                                      "color": SURFACE, "weight": 0.4},
            highlight_function=lambda f: {"color": INK, "weight": 1.5},
            tooltip=folium.GeoJsonTooltip(
                fields=["Customer-hours", "Outages", "Planned share", "Top causes"], sticky=True),
        ).add_to(group)
        group.add_to(fmap)
        groups.append(group)

    GroupedLayerControl({"Outage type": groups}, exclusive_groups=True, collapsed=False).add_to(fmap)

    if outages is not None:
        big = outages[outages["geom_source"] != "point_circle"].nlargest(1500, "customer_hours")
        shapes = big[["geometry", "provider", "geom_source", "label"]].copy()
        shapes["Customer-hours"] = big["customer_hours"].map(lambda v: f"{v:,.0f}")
        shapes["Description"] = big["boundary_text"].fillna("")
        shapes["geometry"] = shapes.geometry.set_precision(1e-5)
        outline = folium.FeatureGroup(name="Outage polygons (largest 1,500)", show=False)
        folium.GeoJson(
            json.loads(shapes.to_json()),
            style_function=lambda f: {"fill": False, "color": "#e4572e", "weight": 1},
            tooltip=folium.GeoJsonTooltip(
                fields=["provider", "label", "Customer-hours", "geom_source", "Description"]),
        ).add_to(outline)
        outline.add_to(fmap)
        folium.LayerControl(collapsed=False, position="topright").add_to(fmap)

    fmap.get_root().html.add_child(folium.Element(_legend_html(breaks, "Customer-hours without power")))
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
