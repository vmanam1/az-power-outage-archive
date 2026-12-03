"""Stage 2: collapse hourly observations into one row per outage with customer-hours.

Identity
  * SSVEC and the co-ops publish an incident id; that is the key.
  * APS, SRP, ED3 and the older co-op files have none: provider + coordinates
    rounded to 5 decimals + start time.
  * TEP and UES move the reported point as an outage shrinks and is restored,
    so coordinates cannot be the key. Rows sharing a division and start time
    are grouped when they lie within ``TEP_LINK_KM`` of each other.

Customer-hours
  Each snapshot in which an outage is active contributes customers x the time
  until that provider's next snapshot (capped, so archive gaps do not inflate
  totals). Time before ``start_time`` is not counted: co-ops list planned
  outages ahead of time. The stretch between ``start_time`` and the first
  sighting is added at the first observed count, also capped.
"""

import numpy as np
import pandas as pd

CAP_HOURS = 2.0
LAST_SNAPSHOT_HOURS = 1.0
TEP_LINK_KM = 8.0
SHIFTING_PROVIDERS = ("tep", "ues")


def _hours(delta):
    return delta / pd.Timedelta(hours=1)


def _cluster(lat, lon, link_km):
    """Single-link clusters of points; returns an integer label per point."""
    n = len(lat)
    parent = list(range(n))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i in range(n):
        for j in range(i + 1, n):
            dy = (lat[i] - lat[j]) * 111.0
            dx = (lon[i] - lon[j]) * 111.0 * np.cos(np.radians(lat[i]))
            if dx * dx + dy * dy <= link_km * link_km:
                parent[find(i)] = find(j)
    return [find(i) for i in range(n)]


def assign_outage_ids(obs):
    """Return a Series of outage ids aligned with ``obs``."""
    start = obs["start_time"].dt.strftime("%Y%m%dT%H%M%S")
    coords = obs["lat"].round(5).astype(str) + "," + obs["lon"].round(5).astype(str)
    ids = obs["provider"] + "|" + coords + "|" + start
    has_id = obs["incident_id"].notna()
    ids = ids.where(~has_id, obs["provider"] + "|id|" + obs["incident_id"].astype(str))

    shifting = obs["provider"].isin(SHIFTING_PROVIDERS)
    group_cols = ["provider", "division", "start_time"]
    for (provider, division, _), grp in obs[shifting].groupby(group_cols, dropna=False):
        pts = grp[["lat", "lon"]].round(5).drop_duplicates()
        labels = _cluster(pts["lat"].to_numpy(), pts["lon"].to_numpy(), TEP_LINK_KM)
        pts = pts.assign(label=labels)
        # Name each cluster after its south-west-most point so ids are stable.
        names = pts.sort_values(["lat", "lon"]).groupby("label").head(1).set_index("label")
        lookup = {
            (r.lat, r.lon): f"{provider}|{division}|{start[grp.index[0]]}|"
            f"{names.loc[r.label, 'lat']},{names.loc[r.label, 'lon']}"
            for r in pts.itertuples()
        }
        keys = zip(grp["lat"].round(5), grp["lon"].round(5))
        ids.loc[grp.index] = [lookup[k] for k in keys]
    return ids.rename("outage_id")


def _snapshot_steps(snapshots):
    """Hours until each provider's next snapshot, capped."""
    snaps = snapshots.sort_values(["provider", "scraped_at"]).copy()
    nxt = snaps.groupby("provider")["scraped_at"].shift(-1)
    step = _hours(nxt - snaps["scraped_at"]).fillna(LAST_SNAPSHOT_HOURS).clip(upper=CAP_HOURS)
    return snaps.assign(step_hours=step)


def _last_valid(series):
    series = series.dropna()
    return series.iloc[-1] if len(series) else None


def _summarise(grp):
    """One outage. ``grp`` holds its observation rows sorted by time."""
    provider = grp["provider"].iloc[0]
    # A "Restored" row that still counts customers is a partial restoration.
    is_active = (grp["event"] != "Restored") | (grp["customers"] > 0)
    restored_rows = grp[grp["event"] == "Restored"]
    active = grp[is_active]
    start = grp["start_time"].iloc[0]

    # Restoration time as stated by the utility (TEP/UES only): on a restored
    # row ``etr`` holds the actual restoration time.
    restore = pd.NaT
    if len(restored_rows):
        stated = restored_rows["etr"].where(restored_rows["etr"] >= start, restored_rows["last_update"])
        restore = stated.max()

    restored_total = grp.groupby("scraped_at")["customers_restored"].sum(min_count=1)
    per_snap = active.groupby("scraped_at").agg(
        customers=("customers", "sum"), step_hours=("step_hours", "first"), start=("start_time", "min")
    )
    live = per_snap[per_snap.index + pd.to_timedelta(per_snap["step_hours"], unit="h") > per_snap["start"]]

    if len(live):
        t0 = live.index.to_series()
        t1 = t0 + pd.to_timedelta(live["step_hours"], unit="h")
        if pd.notna(restore):
            # Stop the clock at the stated restoration time when it falls
            # inside an interval.
            t1 = t1.where(~((restore > t0) & (restore < t1)), restore)
        hours = _hours(t1 - np.maximum(t0, live["start"])).clip(lower=0)
        first_t, first_start = t0.iloc[0], live["start"].iloc[0]
        lead = float(np.clip(_hours(first_t - first_start), 0, CAP_HOURS))
        customer_hours = float((live["customers"] * hours).sum() + live["customers"].iloc[0] * lead)
        duration = float(hours.sum() + lead)
        first_seen, last_seen = t0.iloc[0], t0.iloc[-1]
    elif len(restored_rows) and pd.notna(restore) and restore > start:
        # Only ever seen after restoration: the utility's own start, end and
        # customers-restored figures are all we have.
        duration = float(_hours(restore - start))
        customer_hours = float((restored_total.max() or 0) * duration)
        first_seen = last_seen = restored_rows["scraped_at"].iloc[0]
    else:
        duration = customer_hours = 0.0
        first_seen = last_seen = grp["scraped_at"].iloc[0]

    both = grp.groupby("scraped_at")[["customers", "customers_restored"]].sum().sum(axis=1)
    peak = int(both.max())

    # Representative row: the active sighting with the most customers.
    rep = (active if len(active) else grp).sort_values("customers", ascending=False).iloc[0]
    boxes = (active if len(active) else grp).dropna(subset=["bbox_s", "bbox_n"])
    boxes = boxes[(boxes["bbox_n"] > boxes["bbox_s"]) & (boxes["bbox_e"] > boxes["bbox_w"])]

    return {
        "provider": provider,
        "start_time": start,
        "first_seen": first_seen,
        "last_seen": last_seen,
        "restore_time": restore,
        "n_snapshots": int(per_snap.shape[0]),
        "peak_customers": peak,
        "duration_hours": duration,
        "customer_hours": customer_hours,
        "lat": float(rep["lat"]),
        "lon": float(rep["lon"]),
        "bbox_s": boxes["bbox_s"].min() if len(boxes) else np.nan,
        "bbox_w": boxes["bbox_w"].min() if len(boxes) else np.nan,
        "bbox_n": boxes["bbox_n"].max() if len(boxes) else np.nan,
        "bbox_e": boxes["bbox_e"].max() if len(boxes) else np.nan,
        "boundary_text": rep["boundary_text"],
        "city": rep["city"],
        "division": rep["division"],
        "cause_last": _last_valid(grp["cause"]),
        "comments_last": _last_valid(grp["comments"]),
        "event_active": _last_valid(active["event"].where(active["event"] != "Restored")) if len(active) else None,
    }


def build_outages(obs, snapshots):
    """Return (outages, combos).

    outages: one row per outage.
    combos: the distinct (cause, comments, event) texts each outage showed,
    used by the classifier. "Restored" is a status, not a type, so it is
    blanked there.
    """
    obs = obs.drop_duplicates().copy()
    obs["outage_id"] = assign_outage_ids(obs)
    steps = _snapshot_steps(snapshots)
    obs = obs.merge(steps, on=["provider", "scraped_at"], how="left")
    obs["step_hours"] = obs["step_hours"].fillna(LAST_SNAPSHOT_HOURS)
    obs = obs.sort_values(["outage_id", "scraped_at"])

    records = []
    for outage_id, grp in obs.groupby("outage_id", sort=False):
        rec = _summarise(grp)
        rec["outage_id"] = outage_id
        records.append(rec)
    outages = pd.DataFrame(records).set_index("outage_id").sort_values(["provider", "start_time"])

    combos = obs.assign(event=obs["event"].where(obs["event"] != "Restored"))
    combos = (
        combos.groupby(["outage_id", "provider", "cause", "comments", "event"], dropna=False)
        .agg(last_seen=("scraped_at", "max"), n_rows=("scraped_at", "size"))
        .reset_index()
    )
    return outages, combos
