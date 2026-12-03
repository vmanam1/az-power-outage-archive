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
import tempfile
from collections import defaultdict

if not __package__:
    # Allow `python path/to/build_static.py` from the repo root as well as
    # `python -m scripts.build_static`.
    sys.path.insert(0, os.getcwd())

from dashboard.archive_reader import archive_fingerprint, scan_archive  # noqa: E402

FORMAT_VERSION = 1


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
