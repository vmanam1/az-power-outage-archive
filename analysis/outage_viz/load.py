"""Stage 1: read every snapshot file into one table of hourly observations."""

import json
from datetime import datetime
from pathlib import Path

import pandas as pd

from . import COOPS, DATA_DIR
from dashboard.normalizer import normalize_time
from scripts.utils import is_in_arizona

TIME_FIELDS = ("start_time", "etr", "last_update")
OLD_COOP_SOURCE = "NISC Outage Web Map"
UTC_OFFSET = pd.Timedelta(hours=7)


def _ts(val):
    """Arizona has no daylight saving, so naive timestamps are unambiguous."""
    norm = normalize_time(val)
    return pd.Timestamp(norm[:-4]) if norm else pd.NaT


def _filename_time(path):
    try:
        return pd.Timestamp(datetime.strptime(path.stem, "%Y-%m-%d_%H-%M"))
    except ValueError:
        return pd.NaT


def _float(val):
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _int(val):
    if isinstance(val, bool) or val is None:
        return None
    try:
        return max(int(str(val).replace(",", "")), 0)
    except (TypeError, ValueError):
        return None


def _row(provider, scraped_at, source, out):
    lat, lon = _float(out.get("latitude")), _float(out.get("longitude"))
    if lat is None or lon is None or not is_in_arizona(lat, lon):
        return None
    boundary = out.get("boundary")
    bbox = (None, None, None, None)
    text = None
    if isinstance(boundary, dict):
        bbox = tuple(
            _float(boundary.get(k))
            for k in ("coordLatSW", "coordLngSW", "coordLatNE", "coordLngNE")
        )
    elif boundary:
        text = str(boundary).strip() or None
    incident = out.get("incident_id")
    row = {
        "provider": provider,
        "scraped_at": scraped_at,
        "source": source,
        "lat": lat,
        "lon": lon,
        "customers": _int(out.get("customers")) or 0,
        "customers_restored": _int(out.get("customers_restored")),
        "cause": out.get("cause") or None,
        "comments": out.get("comments") or None,
        "event": out.get("event") or None,
        "division": out.get("division") or None,
        "city": out.get("city") or None,
        "boundary_text": text,
        "bbox_s": bbox[0],
        "bbox_w": bbox[1],
        "bbox_n": bbox[2],
        "bbox_e": bbox[3],
        "incident_id": str(incident) if incident not in (None, "") else None,
        "pole_number": out.get("pole_number") or None,
    }
    for field in TIME_FIELDS:
        row[field] = _ts(out.get(field))
        # The co-op scraper used before July 26 stored these times in UTC
        # (they run exactly seven hours ahead of the scrape time).
        if source and source.endswith(OLD_COOP_SOURCE) and pd.notna(row[field]):
            row[field] -= UTC_OFFSET
    return row


def load_observations(data_dir=DATA_DIR):
    """Return (observations, snapshots).

    observations: one row per outage per snapshot.
    snapshots: one row per snapshot file, including empty ones. Needed to
    know when a provider was next observed, i.e. when an outage disappeared.
    """
    rows, snaps, skipped = [], [], {"unreadable": 0, "out_of_state_or_no_coords": 0, "fake_zero": 0}
    for provider_dir in sorted(Path(data_dir).iterdir()):
        if not provider_dir.is_dir() or provider_dir.name.startswith("."):
            continue
        provider = provider_dir.name.lower()
        for path in sorted(provider_dir.glob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                meta = data.get("metadata") or {}
            except (OSError, ValueError, AttributeError):
                skipped["unreadable"] += 1
                continue
            scraped_at = _ts(meta.get("scraped_at"))
            if pd.isna(scraped_at):
                scraped_at = _filename_time(path)
            if pd.isna(scraped_at):
                skipped["unreadable"] += 1
                continue
            source = meta.get("source")
            snaps.append({"provider": provider, "scraped_at": scraped_at})
            for out in data.get("outages") or []:
                if not isinstance(out, dict):
                    continue
                row = _row(provider, scraped_at, source, out)
                if row is None:
                    skipped["out_of_state_or_no_coords"] += 1
                    continue
                # The pre-July-26 co-op scraper wrote placeholder rows with no
                # incident id and a customer count of zero.
                if provider in COOPS and row["incident_id"] is None and row["customers"] == 0:
                    skipped["fake_zero"] += 1
                    continue
                rows.append(row)
    obs = pd.DataFrame(rows)
    snapshots = (
        pd.DataFrame(snaps).drop_duplicates().sort_values(["provider", "scraped_at"]).reset_index(drop=True)
    )
    obs.attrs["skipped"] = skipped
    return obs, snapshots
