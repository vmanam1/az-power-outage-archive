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
    months/YYYY-MM.json  every Arizona snapshot scraped in that month, with
                     its normalized outages
    months/YYYY-MM.<state>.json  the same for each other published state,
                     e.g. months/2026-12.nm.json, so a visitor only downloads
                     the states they look at
    months/YYYY-MM.<state>.wN.json  states with a lot of data (California)
                     are split into four parts a month: w1 = days 1-7,
                     w2 = 8-14, w3 = 15-21, w4 = 22 to the month's end
    collection.json  for the admin page (/admin/): per utility, its state,
                     first and last snapshot, how many snapshots, how many
                     unique outages, and the archive's size on disk in bytes
    public-summary.json  aggregate numbers for the public landing page (live
                     counts, 90-day trend, outage length and size shares).
                     The only file the site serves without the dashboard
                     password, so it holds totals across all utilities and
                     never names a utility.

When any state other than Arizona is published, index.json and
metadata.json also carry "provider_states" (provider -> state), and
index.json carries "weekly_states" if any published state is split into
parts. With several states, public-summary.json also carries a "states" block
with the same numbers for each state. With Arizona alone the output is as
before apart from collection.json, so the site's older code keeps working.

Only providers in the published states are included: ``--states`` or the
PUBLISHED_STATES environment variable, a comma-separated list such as
"AZ,CA,NM" (default "AZ"). The collector archives every state, so this lets
new states accumulate history before the website is ready to show them.

Records are normalized with the dashboard's own code (dashboard/), so the
derived "≈" regions, the per-state filter and the data-quality counts are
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
from scripts.utils import STATE_BOUNDS, state_for  # noqa: E402

FORMAT_VERSION = 1
DEFAULT_PUBLISHED_STATES = "AZ"
# Month files for this state keep the original name (months/YYYY-MM.json);
# other states get a suffix. data.js applies the same rule.
UNSUFFIXED_STATE = "AZ"
# These states' months are split into four parts (see week_of_month), so the
# dashboard's default ten-day view downloads a few small files instead of
# whole months: a calm California month is about 16 MB, and a storm month
# several times that. data.js reads the list from index.json "weekly_states".
WEEKLY_STATES = ("CA",)
STATE_NAMES = {"AZ": "Arizona", "CA": "California", "NM": "New Mexico"}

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


def week_of_month(day):
    """Part of the month a day falls in: 1-7 -> 1, 8-14 -> 2, 15-21 -> 3, 22+ -> 4."""
    return min(4, (day - 1) // 7 + 1)


def month_file(month, state, week=None):
    base = f"months/{month}" if state == UNSUFFIXED_STATE else f"months/{month}.{state.lower()}"
    return f"{base}.w{week}.json" if week else f"{base}.json"


def file_key(scraped_at, state):
    """(month, state, week) of the file a snapshot goes in; week is None
    unless the state is split. data.js monthFile() applies the same rule."""
    month = scraped_at[:7]
    week = week_of_month(int(scraped_at[8:10])) if state in WEEKLY_STATES else None
    return month, state, week


def build_public_summary(snapshots, first_day=None):
    """Totals across all utilities for the public landing page.

    Outages are deduplicated with the dashboard's own key (get_outage_key), so
    "outages" means what the dashboard's "Unique Outages" mode counts. An
    outage's length is from its reported start to its last hourly sighting
    plus half an hour, so it is approximate and outages that start and end
    between two hourly checks are never seen. The trend and the shares use
    whole days ending the day before the newest snapshot, which keeps
    partial days and collection start dates out of them. ``first_day``, if
    given, moves the start of that window later (a state collected for less
    than 90 days); the trend can then be shorter than 90 days, or empty.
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
    if first_day is not None and first_day > start:
        start = first_day
    daily = [0] * max(0, (end - start).days + 1)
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


def build_collection(snapshots, provider_states):
    """collection.json: what the admin page shows for each utility.

    "outages" counts unique outages the way the dashboard's Unique Outages
    mode does (get_outage_key). "bytes" is the size of the utility's
    snapshot files in the archive, i.e. what the collector has stored.
    """
    providers = {}
    keys = defaultdict(set)
    for s in snapshots:
        p, t = s["provider"], s["scraped_at"]
        rec = providers.get(p)
        if rec is None:
            rec = providers[p] = {
                "state": provider_states[p], "first": t, "last": t,
                "snapshots": 0, "outages": 0, "bytes": 0,
            }
        rec["first"] = min(rec["first"], t)
        rec["last"] = max(rec["last"], t)
        rec["snapshots"] += 1
        try:
            rec["bytes"] += os.path.getsize(s["file_path"])
        except OSError:
            pass
        for out in s["outages"]:
            keys[p].add(get_outage_key(out))
    for p, rec in providers.items():
        rec["outages"] = len(keys[p])
    return {"v": FORMAT_VERSION, "providers": {p: providers[p] for p in sorted(providers)}}


class PublishedStats:
    """Data-quality counts for the published providers only."""

    def __init__(self, snapshots, archive_stats):
        self.total_snapshots = len(snapshots)
        # Unreadable files can't be tied to a provider; report them all.
        self.malformed_files = archive_stats.malformed_files
        self.missing_coords = sum(s["stats"]["missing_coords"] for s in snapshots)
        self.invalid_coords = sum(s["stats"]["invalid_coords"] for s in snapshots)
        self.out_of_state = sum(s["stats"].get("out_of_state", 0) for s in snapshots)


def parse_states(value):
    states = [s.strip().upper() for s in str(value or "").split(",") if s.strip()]
    unknown = [s for s in states if s not in STATE_BOUNDS]
    if not states or unknown:
        raise SystemExit(
            f"invalid published states {value!r}; use a comma-separated list "
            f"of {', '.join(sorted(STATE_BOUNDS))}"
        )
    return states


def build(data_dir, out_dir, states=(DEFAULT_PUBLISHED_STATES,)):
    if not os.path.isdir(data_dir):
        raise SystemExit(f"data directory not found: {data_dir}")

    file_count, max_mtime = archive_fingerprint(data_dir)
    snapshots, archive_stats = scan_archive(data_dir)
    snapshots = [s for s in snapshots if state_for(s["provider"]) in states]
    stats = PublishedStats(snapshots, archive_stats)
    if not snapshots:
        raise SystemExit(f"no readable snapshots under {data_dir} for {','.join(states)}")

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

    provider_states = {p: state_for(p) for p in providers}
    published = set(provider_states.values())
    multi_state = len(published) > 1
    weekly_states = sorted(published & set(WEEKLY_STATES))

    months = defaultdict(list)       # (month, state, week) -> entries
    index_rows = []
    latest = {}
    for s in snapshots:
        entry = snapshot_entry(s)
        months[file_key(s["scraped_at"], provider_states[s["provider"]])].append(entry)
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

    month_files = {}
    for (month, state, week), entries in sorted(months.items(), key=lambda kv: (kv[0][0], kv[0][1], kv[0][2] or 0)):
        rel = month_file(month, state, week)
        month_files[rel] = True
        body = {"v": FORMAT_VERSION, "month": month}
        if week:
            body["week"] = week
        body["snapshots"] = entries
        put(rel, body)

    # Remove month files for months (or states) no longer published.
    for name in os.listdir(months_dir):
        if name.endswith(".json") and f"months/{name}" not in month_files:
            os.unlink(os.path.join(months_dir, name))
            changed.append(f"months/{name} (removed)")

    index = {
        "v": FORMAT_VERSION,
        "providers": providers,
        "fields": fields,
        "months": sorted({key[0] for key in months}),
        "snapshots": index_rows,
    }
    metadata = build_metadata(snapshots, stats)
    summary = build_public_summary(snapshots)
    if published != {UNSUFFIXED_STATE}:
        index["provider_states"] = provider_states
        metadata["provider_states"] = provider_states
        if weekly_states:
            index["weekly_states"] = weekly_states
    if multi_state:
        summary["states"] = build_state_summaries(snapshots, provider_states)
    put("index.json", index)
    put("latest.json", {
        "v": FORMAT_VERSION,
        "snapshots": [latest[p] for p in providers],
    })
    put("metadata.json", metadata)
    put("public-summary.json", summary)
    put("collection.json", build_collection(snapshots, provider_states))
    # Written last: a status change tells open pages to reload, so everything
    # it points at must already be in place.
    put("status.json", {
        "v": FORMAT_VERSION,
        "file_count": file_count,
        "max_mtime": max_mtime,
    })

    return len(snapshots), len(month_files), changed


def build_state_summaries(snapshots, provider_states):
    """public-summary.json's "states" block: each state's own numbers.

    A state's trend starts on its first whole day of collection, so a newly
    added state shows only the days it has actually been collected.
    """
    out = {}
    for state in sorted(set(provider_states.values()), key=_state_order):
        mine = [s for s in snapshots if provider_states[s["provider"]] == state]
        days = [t.date() for t in (_parse_time(s.get("scraped_at")) for s in mine) if t]
        if not days:
            continue
        summary = build_public_summary(mine, first_day=min(days) + timedelta(days=1))
        if summary is None:
            continue
        del summary["v"], summary["as_of"]
        out[state] = {"name": STATE_NAMES.get(state, state), **summary}
    return out


def _state_order(state):
    order = list(STATE_NAMES)
    return (order.index(state) if state in order else len(order), state)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--data", default="data", help="snapshot archive root (default: data)")
    parser.add_argument("--out", default="build/site-data", help="output folder (default: build/site-data)")
    parser.add_argument(
        "--states",
        default=os.environ.get("PUBLISHED_STATES") or DEFAULT_PUBLISHED_STATES,
        help="comma-separated states to publish, e.g. AZ,CA,NM "
             "(default: $PUBLISHED_STATES, else AZ)",
    )
    args = parser.parse_args(argv)
    states = parse_states(args.states)

    os.makedirs(args.out, exist_ok=True)
    count, month_count, changed = build(args.data, args.out, states)
    print(
        f"build_static: {','.join(states)}: {count} snapshots, {month_count} month files; "
        f"{len(changed)} file(s) updated: {', '.join(changed) if changed else 'none'}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
