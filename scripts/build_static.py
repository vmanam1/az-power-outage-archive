"""
Build the static data files for the public outage website.

DreamHost shared hosting cannot run the Flask dashboard, so the website is a
static copy of it: this script turns the snapshot archive into a handful of
JSON files, and the site's browser code (static/js/data.js) loads them and
applies the same filters the Flask API applies.

Usage, from the repository root:

    python -m scripts.build_static --data data --out build/site-data

Output (all JSON, written into --out):

    status.json      archive fingerprint; the page polls it to spot new data
    metadata.json    same content as GET /api/metadata
    index.json       one row per snapshot: provider, time, file name, and the
                     unfiltered outage/customer totals (drives the timeline
                     and tells the browser which month files to load)
    latest.json      the newest snapshot of each provider (the default view)
    months/YYYY-MM.json  every snapshot scraped in that month, with its
                     normalized outages
    public-summary.json  aggregate numbers for the public landing page (live
                     counts, 90-day trend, outage length and size shares).
                     The only file the site serves without the dashboard
                     password, so it holds totals across all utilities and
                     never names a utility.

Records are normalized with the dashboard's own code (dashboard/), so the
derived "≈" regions, the Arizona-only filter and the data-quality counts are
identical to the Flask dashboard. A file is only rewritten when its content
changes, so its timestamp stays put and rsync skips it. Exits non-zero on
failure. Uses only the standard library plus this repository's modules.
"""

import argparse
import json
import os
import sys
import statistics
import tempfile
from collections import defaultdict
from datetime import datetime, timedelta

if not __package__:
    # Allow `python path/to/build_static.py` from the repo root as well as
    # `python -m scripts.build_static`.
    sys.path.insert(0, os.getcwd())

from dashboard.archive_reader import archive_fingerprint, scan_archive  # noqa: E402
from dashboard.filters import get_outage_key  # noqa: E402

FORMAT_VERSION = 1

# Public landing-page summary (public-summary.json).
LIVE_WINDOW = timedelta(hours=2)   # a utility counts as reporting if its newest
                                   # snapshot is this close to the newest overall
RECENT_DAYS = 30                   # "last 30 days" numbers
TREND_DAYS = 90                    # daily trend and the length/size shares
SIZE_BINS = (10, 100, 1000)        # customers: <10, 10-99, 100-999, 1000+
DURATION_BINS = (1, 4)             # hours: <1, 1-4, 4+


def dumps(obj):
    return json.dumps(
        obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


def write_if_changed(path, payload):
    """Write bytes atomically, skipping the write when content is identical."""
    try:
        with open(path, "rb") as f:
            if f.read() == payload:
                return False
    except FileNotFoundError:
        pass
    directory = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(payload)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return True


def compact_outage(outage):
    # Null fields and the provider (it is on the snapshot) are dropped to
    # shrink the files; data.js restores both.
    return {k: v for k, v in outage.items() if v is not None and k != "provider"}


def snapshot_entry(snap):
    provider = snap["provider"]
    for out in snap["outages"]:
        if out.get("provider") != provider:
            raise ValueError(
                f"{snap['file_path']}: outage provider {out.get('provider')!r} "
                f"does not match folder {provider!r}"
            )
    return {
        "p": provider,
        "t": snap["scraped_at"],
        "f": os.path.basename(snap["file_path"]),
        "o": [compact_outage(o) for o in snap["outages"]],
    }


def build_metadata(snapshots, stats):
    """Mirror of app.py's /api/metadata response."""
    providers = sorted({s["provider"] for s in snapshots})
    times = [s["scraped_at"] for s in snapshots if s.get("scraped_at")]
    latest_by_provider = {}
    for s in snapshots:
        prov = s["provider"]
        if prov not in latest_by_provider or s["scraped_at"] > latest_by_provider[prov]:
            latest_by_provider[prov] = s["scraped_at"]
    causes = set()
    for s in snapshots:
        for out in s["outages"]:
            cause = out.get("cause")
            if cause:
                causes.add(str(cause).strip())
    return {
        "providers": providers,
        "date_bounds": {
            "earliest": min(times) if times else None,
            "latest": max(times) if times else None,
        },
        "snapshot_count": stats.total_snapshots,
        "latest_snapshot_by_provider": latest_by_provider,
        "available_causes": sorted(causes),
        "data_quality_counts": {
            "malformed_files": stats.malformed_files,
            "missing_coords": stats.missing_coords,
            "invalid_coords": stats.invalid_coords,
            "out_of_state_excluded": stats.out_of_state,
        },
    }


def _parse_time(value):
    """'2026-07-02 14:36:33 MST' -> naive datetime (the archive is all MST)."""
    try:
        return datetime.strptime(str(value)[:19], "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return None


def _bin(value, edges):
    for i, edge in enumerate(edges):
        if value < edge:
            return i
    return len(edges)


def build_public_summary(snapshots):
    """Totals across all utilities for the public landing page.

    Outages are deduplicated with the dashboard's own key (get_outage_key), so
    "outages" means what the dashboard's "Unique Outages" mode counts. An
    outage's length is from its reported start to its last hourly sighting
    plus half an hour, so it is approximate and outages that start and end
    between two hourly checks are never seen. The trend and the shares use
    whole days ending the day before the newest snapshot, which keeps
    partial days and collection start dates out of them.
    """
    newest = None
    newest_label = None
    latest_by_provider = {}
    seen = {}  # outage key -> [first_seen, last_seen, start, max_customers]
    for snap in snapshots:
        t = _parse_time(snap.get("scraped_at"))
        if t is None:
            continue
        if newest is None or t > newest:
            newest, newest_label = t, snap["scraped_at"]
        prev = latest_by_provider.get(snap["provider"])
        if prev is None or t >= prev[0]:
            latest_by_provider[snap["provider"]] = (t, snap)
        for out in snap["outages"]:
            key = get_outage_key(out)
            customers = out.get("customers") or 0
            rec = seen.get(key)
            if rec is None:
                start = _parse_time(out.get("start_time")) or t
                seen[key] = [t, t, start, customers]
            else:
                rec[1] = t
                rec[3] = max(rec[3], customers)
    if newest is None:
        return None

    live = [snap for t, snap in latest_by_provider.values() if newest - t <= LIVE_WINDOW]
    active = {get_outage_key(o) for snap in live for o in snap["outages"]}

    def hours(rec):
        return (rec[1] + timedelta(minutes=30) - rec[2]).total_seconds() / 3600

    recent_cutoff = newest - timedelta(days=RECENT_DAYS)
    recent = [rec for rec in seen.values() if rec[1] > recent_cutoff]
    recent_hours = [
        h for key, rec in seen.items()
        if rec[1] > recent_cutoff and key not in active
        for h in [hours(rec)] if h > 0
    ]

    end = newest.date() - timedelta(days=1)
    start = end - timedelta(days=TREND_DAYS - 1)
    daily = [0] * TREND_DAYS
    duration = [0] * (len(DURATION_BINS) + 1)
    size = [0] * (len(SIZE_BINS) + 1)
    for key, rec in seen.items():
        day = rec[2].date()
        if not start <= day <= end:
            continue
        daily[(day - start).days] += 1
        size[_bin(rec[3], SIZE_BINS)] += 1
        if key not in active:
            h = hours(rec)
            if h > 0:
                duration[_bin(h, DURATION_BINS)] += 1

    return {
        "v": FORMAT_VERSION,
        "as_of": newest_label,
        "utilities_reporting": len(live),
        "now": {
            "outages": sum(len(snap["outages"]) for snap in live),
            "customers": sum(o.get("customers") or 0 for snap in live for o in snap["outages"]),
        },
        "last_30_days": {
            "outages": len(recent),
            "median_hours": round(statistics.median(recent_hours), 2) if recent_hours else None,
        },
        "trend": {"start": start.isoformat(), "end": end.isoformat(), "daily": daily},
        "duration": {"edges_hours": list(DURATION_BINS), "counts": duration},
        "size": {"edges_customers": list(SIZE_BINS), "counts": size},
    }


def build(data_dir, out_dir):
    if not os.path.isdir(data_dir):
        raise SystemExit(f"data directory not found: {data_dir}")

    file_count, max_mtime = archive_fingerprint(data_dir)
    snapshots, stats = scan_archive(data_dir)
    if not snapshots:
        raise SystemExit(f"no readable snapshots under {data_dir}")

    # Deterministic order regardless of filesystem listing order.
    snapshots = sorted(
        snapshots,
        key=lambda s: (s["scraped_at"], s["provider"], os.path.basename(s["file_path"])),
    )

    providers = sorted({s["provider"] for s in snapshots})
    provider_index = {p: i for i, p in enumerate(providers)}
    # Every normalized outage carries the same keys (dashboard/normalizer.py);
    # data.js uses this list to restore the null fields compact_outage drops.
    fields = next((list(s["outages"][0].keys()) for s in snapshots if s["outages"]), [])

    months = defaultdict(list)
    index_rows = []
    latest = {}
    for s in snapshots:
        entry = snapshot_entry(s)
        months[s["scraped_at"][:7]].append(entry)
        index_rows.append([
            provider_index[s["provider"]],
            s["scraped_at"],
            len(s["outages"]),
            sum(o.get("customers", 0) for o in s["outages"]),
            entry["f"],
        ])
        prev = latest.get(s["provider"])
        if prev is None or s["scraped_at"] > prev["t"]:
            latest[s["provider"]] = entry

    months_dir = os.path.join(out_dir, "months")
    os.makedirs(months_dir, exist_ok=True)

    changed = []

    def put(rel, obj):
        if write_if_changed(os.path.join(out_dir, rel), dumps(obj)):
            changed.append(rel)

    for month, entries in sorted(months.items()):
        put(f"months/{month}.json", {"v": FORMAT_VERSION, "month": month, "snapshots": entries})

    # Remove month files for months no longer in the archive.
    wanted = {f"{m}.json" for m in months}
    for name in os.listdir(months_dir):
        if name.endswith(".json") and name not in wanted:
            os.unlink(os.path.join(months_dir, name))
            changed.append(f"months/{name} (removed)")

    put("index.json", {
        "v": FORMAT_VERSION,
        "providers": providers,
        "fields": fields,
        "months": sorted(months),
        "snapshots": index_rows,
    })
    put("latest.json", {
        "v": FORMAT_VERSION,
        "snapshots": [latest[p] for p in providers],
    })
    put("metadata.json", build_metadata(snapshots, stats))
    put("public-summary.json", build_public_summary(snapshots))
    # Written last: a status change tells open pages to reload, so everything
    # it points at must already be in place.
    put("status.json", {
        "v": FORMAT_VERSION,
        "file_count": file_count,
        "max_mtime": max_mtime,
    })

    return len(snapshots), len(months), changed


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--data", default="data", help="snapshot archive root (default: data)")
    parser.add_argument("--out", default="build/site-data", help="output folder (default: build/site-data)")
    args = parser.parse_args(argv)

    os.makedirs(args.out, exist_ok=True)
    count, month_count, changed = build(args.data, args.out)
    print(
        f"build_static: {count} snapshots, {month_count} month files; "
        f"{len(changed)} file(s) updated: {', '.join(changed) if changed else 'none'}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
