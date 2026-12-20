# Arizona Power Outage Archive

[![On GitHub's Eye View](https://img.shields.io/badge/on-GitHub's_Eye_View-39d0ff)](https://johnnythetank.github.io/githubs-eye-view/#layers=arizona-power-outages)

Utilities show you outages on a live map, but once an outage clears, that information is gone — there's no public record of what happened, where, or for how long. This project keeps one.

Every hour a collector — a Raspberry Pi running on a systemd timer — polls sixteen electric utilities in Arizona, California and New Mexico, normalizes their wildly different data formats into one shape, and commits a timestamped JSON snapshot to this repo. Over time that builds a searchable history of who lost power and when. A bundled Flask dashboard — the **Arizona Power Outage Explorer** — reads those snapshots straight off disk and turns them into a map, charts, a filterable table, and CSV export.

> [!IMPORTANT]
> This is a research and history tool, not an emergency service. Utility feeds can be delayed, incomplete, or down entirely, and this archive inherits all of those gaps. For anything that actually matters — reporting an outage, checking current status, staying safe — go to your utility's own site.

## The utilities

| Provider | Utility | Public map | How it's collected |
| --- | --- | --- | --- |
| `aps` | Arizona Public Service | [APS Outage Center](https://www.aps.com/en/Utility/Outage/Outage-Center) | ArcGIS REST API |
| `srp` | Salt River Project | [SRP Outages](https://www.srpnet.com/customer-service/safety/outages-storm) | JSON API |
| `tep` | Tucson Electric Power | [TEP Outages](https://www.tep.com/outages/) | Map feed API |
| `ues` | UniSource Energy Services | [UES Electric Outage Map](https://www.uesaz.com/electric-outage-map/) | Map feed API (shares TEP's backend) |
| `ssvec` | Sulphur Springs Valley Electric Cooperative | [SSVEC Outage Center](https://www.ssvec.org/outage/) | ArcGIS REST API |
| `trico` | Trico Electric Cooperative | [Trico Outage Map](https://trico.outagemap.coop/) | NISC hosted outage map (JSON) |
| `ed3` | Electrical District No. 3 | [ED3 Outage Map](https://ed3online.outagemap.coop/) | NISC hosted outage map (JSON); was an XML service until Sept 1 2026 |
| `mohave` | Mohave Electric Cooperative | [Mohave Outage Map](https://mohaveelectric.outagemap.coop/) | NISC hosted outage map (JSON) |
| `navopache` | Navopache Electric Cooperative | [Navopache Outage Map](https://navopache.outagemap.coop/) | NISC hosted outage map (JSON) |
| `dixie` | Dixie Power | [Dixie Outage Map](https://dixiepower.outagemap.coop/) | NISC hosted outage map (JSON) — AZ Strip corner (Beaver Dam/Littlefield); UT records filtered |
| `garkane` | Garkane Energy Cooperative | [Garkane Outage Map](https://garkaneenergy.outagemap.coop/) | NISC hosted outage map (JSON) — AZ Strip (Fredonia/Colorado City); UT records filtered |
| `pge` | Pacific Gas and Electric (CA) | [PG&E Outage Map](https://pgealerts.alerts.pge.com/outage-tools/outage-map/) | Esri-hosted ArcGIS MapServer, layers 2–5 (includes PSPS shutoffs) |
| `sce` | Southern California Edison (CA) | [SCE Outage Center](https://www.sce.com/outages-safety/outage-center/check-outage-status) | Esri-hosted ArcGIS MapServer, current outages only (not scheduled work) |
| `sdge` | San Diego Gas & Electric (CA) | [SDG&E Outage Map](https://outage.sdge.com/) | Kubra Storm Center (JSON tiles) |
| `ladwp` | Los Angeles Department of Water and Power (CA) | [LADWP Power Outage Map](https://www.ladwp.com/outages/power-outage-map) | ArcGIS Online FeatureServer (no start times) |
| `pnm` | PNM (NM) | [PNM Outage Map](https://outagemap.pnm.com/) | Kubra Storm Center (JSON tiles) |

Every provider hands out JSON if you ask the right endpoint — including the six utilities on NISC's platform (Trico, ED3, Mohave, Navopache, Dixie, Garkane), whose hosted outage maps read static JSON from `outagemap-data.cloud.coop`. Each outage there carries its coordinates as Web Mercator offsets from the map's configured extent, which the collector converts back to latitude/longitude (the decode matches the utilities' own map markers exactly). Earlier versions drove the legacy NISC maps with headless Chrome + Selenium; that dependency is gone.

## How collection works

Each provider is its own class under `providers/`, and they all share a small contract: fetch the source, shape it into a common outage record, and validate the result before it's allowed anywhere near the archive. Validation is deliberately strict — it checks that the provider name matches, timestamps parse as Arizona time, customer counts are non-negative integers, coordinates are finite and in range, the summary totals actually add up to the individual records, and that a record without coordinates at least carries some other identifier. A malformed value fails that one provider loudly rather than getting quietly coerced to zero and polluting the history.

The runner (`scripts/run.py`) fetches every provider in turn and keeps going if one blows up, so a single flaky endpoint never throws away the good snapshots from the other eight. It does exit non-zero at the end if any provider failed — but the collector commits the snapshots that did succeed first, and treats that exit code separately from whether the run is *healthy* (see [Automation](#automation)).

Each provider's series covers **one state** (`scripts/utils.py: PROVIDER_STATES`): Arizona for the original eleven, California for PG&E, SCE, SDG&E and LADWP, and New Mexico for PNM. Some utilities also serve neighboring states — Navopache's territory extends well into New Mexico, Dixie's and Garkane's into Utah — so the runner drops any outage whose coordinates fall outside its provider's state bounding box before a snapshot is written (`scripts/utils.py: filter_snapshot_to_state`), logging what it excluded. All times are stored in Arizona time (MST, no daylight saving), whatever the utility's own zone. The dashboard applies the same rule when reading, which also hides out-of-state records in snapshots archived before this filter existed; the count of hidden records is reported in `/api/metadata` as `out_of_state_excluded`.

Every run archives one snapshot per provider — even when nothing changed since the last hour — so the archive has a regular, complete hourly cadence you can reason over (a flat line is data too). All providers in a single run share one timestamp, so a given run's files line up to the minute. If you'd rather skip identical snapshots, `save_snapshot(..., dedupe=True)` restores the old skip-unchanged behavior.

## The dashboard

The Explorer reads the archive directly from the filesystem. There's no database and no import step — drop new snapshot files into `data/` and the app picks them up. It polls for changes in the background and reloads when the file count or newest modification time shifts.

### Map

A Leaflet map centered on Arizona, on CARTO basemaps that follow the dashboard's light/dark theme (Positron in light mode, Dark Matter in dark; map data © OpenStreetMap contributors). Markers are colored by utility and sized (on a log scale) by customers affected, clustered when they're dense, and clickable for the full outage detail. Rows in the table below link back to their marker. Records that came in without usable coordinates can't be plotted, but they still count toward the totals and show up in the table so they don't silently vanish.

### Derived regions and boundaries

Only some utilities publish a city or boundary with each outage, so the dashboard fills the gaps from coordinates at read time — entirely offline, and always marked with a leading **≈** so a derived value is never mistaken for a published one (published values are kept verbatim):

- **City** falls back to the nearest Arizona place (US Census 2023 gazetteer — 467 incorporated places and CDPs, committed as `dashboard/az_places.json`) within 50 km.
- **Boundary** falls back first to the co-ops' own named region polygons (board districts, service areas — committed as `dashboard/coop_regions.json`, regenerated with `python -m scripts.build_coop_regions`) via point-in-polygon, which also covers co-op snapshots archived before the collector assigned boundaries at scrape time. Failing that, it falls back to "≈ *place* area". TEP's published "boundary" is a raw coordinate dictionary, so it's discarded in favor of the readable fallbacks.

Together this keeps the boundary and region columns filled for every record with coordinates, while the snapshot files keep exactly what each utility published. Similarly, a missing cause displays as *Not specified* and a missing restoration estimate as *ETR not specified by provider*, so blank cells never leave you guessing whether data was dropped.

### Display modes

The same archive can be sliced four ways, depending on the question you're asking:

| Mode | What it shows | Good for |
| --- | --- | --- |
| **Latest Data** | The newest snapshot for each provider, independently. | A current statewide picture |
| **Snapshot at Selected Time** | For each provider, the newest snapshot at or before a time you pick. | Reconstructing a past moment |
| **Historical Observations** | Every matching record from every snapshot in a date range — the same incident reappears as it evolves. | Watching how outages changed |
| **Unique Outages** | Historical records deduplicated down to one row per incident, keeping the latest observation. | Counting distinct incidents |

Unique-outage matching keys off a real identifier when the provider gives one (`incident_id`, `pole_number`, or `event`), and falls back to provider + rounded coordinates + start time otherwise. It's a reasonable estimate, not a guarantee — two providers describe "the same outage" very differently, and some don't hand out stable IDs at all.

### Filters

You can narrow any mode by provider, snapshot date range, time-of-day window, customer-count range, and a text search across cause and comments. "Active only" hides anything with a restoration time, and there's a toggle for whether unknown/zero-customer records should ignore the count limits. Whatever you pick is written into the URL, so a filtered view is just a link you can bookmark or share.

### Charts, table, and export

Six charts sit below the map, all driven by the current filter selection: customers affected by provider, outage records by provider, top causes (grouped case-insensitively, with every weather/storm spelling folded into one *Weather* bucket), active vs. restored, outage starts by hour of day, and a timeline of outages and customers over the matching snapshots. The table is searched, sorted, and paginated entirely in the browser, and there's a light/dark theme that sticks in local storage. **Export CSV** hands you exactly the filtered set you're looking at — provider, customer count, cause and comments, the outage lifecycle timestamps, coordinates, city/boundary, provider IDs, division, and snapshot time.

## Running it yourself

You'll need Python 3.11+ and `pip`. Live collection and the dashboard's map tiles both need internet; the archived JSON itself is read locally.

```bash
git clone https://github.com/vmanam1/az-power-outage-archive.git
cd az-power-outage-archive
python -m venv venv
```

Activate the virtual environment — PowerShell:

```powershell
.\venv\Scripts\Activate.ps1
```

macOS/Linux:

```bash
source venv/bin/activate
```

Then install and start the dashboard:

```bash
python -m pip install -r requirements.txt
python app.py
```

Open <http://localhost:5000>. The server binds `0.0.0.0` by default, so another machine on the same trusted network can reach it at `http://<server-ip>:5000` if your firewall allows it. On macOS/Linux (or Git Bash on Windows) `./scripts/start_dashboard.sh` does the same thing, plus a couple of sanity checks.

To run a collection pass locally:

```bash
python -m scripts.run
```

And the tests, which is what CI runs:

```bash
python -m unittest discover -s tests -v
```

Dev-only tooling (pytest, black, flake8) lives in `requirements-dev.txt` if you want it.

## Configuration

Config comes from environment variables. `.env.example` documents them, but note that nothing in this project auto-loads a `.env` file — export the variables in your shell or set them in your service manager.

| Variable | Default | Purpose |
| --- | --- | --- |
| `HOST` | `0.0.0.0` | Bind address. Use `127.0.0.1` to keep it local-only. |
| `PORT` | `5000` | HTTP port. |
| `FLASK_DEBUG` | `false` | Flask debug mode. Never turn this on for anything reachable from outside. |
| `DATA_DIR` | `data` | Archive root, one subfolder per provider. Relative paths resolve from the working directory. |
| `AUTO_REFRESH_SECONDS` | `60` | How often the browser checks for new snapshot files. |

```powershell
$env:HOST = "127.0.0.1"; $env:PORT = "8080"; python app.py
```

```bash
HOST=127.0.0.1 PORT=8080 python app.py
```

## HTTP API

Everything reads from `DATA_DIR`. The dashboard is built on these, but they're plain JSON and fine to use on their own.

| Endpoint | Returns |
| --- | --- |
| `GET /api/health` | `{"status": "healthy"}` |
| `GET /api/file-status` | Snapshot file count and newest modification time (drives auto-refresh) |
| `GET /api/metadata` | Providers, date bounds, snapshot count, newest snapshot per provider, known causes, data-quality counts |
| `GET /api/outages` | Normalized outage records plus a summary for the current query |
| `GET /api/timeline` | Per-provider, per-snapshot outage and customer totals for charting |
| `GET /api/export.csv` | The filtered records as a streamed CSV |

`/api/outages`, `/api/timeline`, and `/api/export.csv` take the dashboard's filter parameters:

| Parameter | Format | Meaning |
| --- | --- | --- |
| `providers` | Comma-separated or repeated | e.g. `providers=aps,srp` |
| `display_mode` | `latest`, `snapshot_at_time`, `historical`, `unique_outages` | Which selection strategy to use |
| `snapshot_time` | Date/time | Target for `snapshot_at_time` |
| `start_date` / `end_date` | `YYYY-MM-DD` or full date/time | Snapshot range for the historical modes |
| `time_of_day_start` / `time_of_day_end` | `HH:MM` | Outage start-time window |
| `min_customers` / `max_customers` | Integer | Customer-count range |
| `cause` | Text | Case-insensitive substring match on cause and comments |
| `active_only` | `true` / `false` | Drop records that already have a restoration time |
| `include_unknown_customers` | `true` / `false` | Let zero/unknown counts skip the min/max limits |

```text
/api/outages?providers=aps,srp&display_mode=historical&start_date=2026-07-01&end_date=2026-07-07&min_customers=10&active_only=true
```

One quirk worth knowing: `/api/timeline` always aggregates across the snapshot date range regardless of `display_mode`, because a timeline only makes sense over time. So the chart can show history even while the map is in latest mode.

## Snapshot format

Files land under `data/<provider>/` named with the Arizona-local scrape time:

```text
data/aps/2026-07-18_17-02.json
```

A snapshot is metadata, a summary, and the outage list:

```json
{
  "metadata": {
    "provider": "APS",
    "scraped_at": "2026-07-18 17:02:00 MST",
    "source": "APS ArcGIS REST API",
    "scraper_version": "1.0.0"
  },
  "summary": {
    "outage_count": 2,
    "customers_affected": 447
  },
  "outages": [
    {
      "latitude": 33.45,
      "longitude": -111.95,
      "customers": 42,
      "cause": "Equipment Failure",
      "start_time": "2026-07-18 13:31:00 MST",
      "etr": "2026-07-18 21:00:00 MST"
    }
  ]
}
```

Which fields an outage carries depends on the source. Beyond the ones above you'll see `comments`, `restored_time`, `last_update`, `city`, `boundary`, `incident_id`, `pole_number`, `event`, `division`, and `customers_restored` when a utility provides them, and `summary.total_customers` (the utility's total meter count) where the feed reports it. The files store only what the utility published — the dashboard's derived `≈` regions are computed at read time and never written back.

Most of Arizona doesn't observe daylight saving, so every timestamp is normalized to Arizona time and labeled `MST` (UTC-7), and that's what the dashboard's comparisons and display modes run on.

When the dashboard reads old files it's forgiving: unparseable JSON is skipped and counted in the metadata rather than crashing the request, and missing or invalid coordinates are tracked separately so you can see the data's rough edges. Parsed snapshots are cached by file modification time and the whole scan is memoized against a directory fingerprint, so flipping between filters doesn't re-read the entire archive every time.

## Automation

Collection and CI live in two different places.

**Hourly collection runs on a Raspberry Pi.** A systemd timer (`deploy/systemd/outage-archive.timer`) fires at minute 7 of every hour and runs `scripts/collect.sh`, which scrapes all eleven providers, commits whatever new snapshots came out of the run, and pushes them to GitHub over SSH using a repo deploy key. The snapshots therefore live in two places — on the Pi and in this repo. If a push is rejected because the remote moved, the script rebases and retries so the Pi never ends up diverged, and `Persistent=true` on the timer means a run missed while the Pi was off is picked up as soon as it's back. Because the collector commits before it inspects the exit code, the snapshots from providers that succeeded still get committed even when one provider's upstream failure takes the overall run's exit code non-zero.

**Failure alerting is a dead-man's-switch**, not a per-failure alarm. On each run the collector pings a [healthchecks.io](https://healthchecks.io) check — a success ping when it ran and pushed, a failure ping if the push couldn't complete. The ping is deliberately independent of whether any single utility was reachable, so an upstream outage never raises a false alarm; you only get an email when a ping actually goes *missing*, i.e. the Pi itself stopped collecting (offline, hung, disk full, broken credentials). The ping URL is injected from a private, uncommitted env file on the Pi (`/etc/default/outage-archive`) rather than stored in this public repo.

**GitHub Actions still runs the tests** — `.github/workflows/test.yml` runs the full unittest suite on every push and pull request. The collection workflow (`.github/workflows/scrape.yml`) is kept as a manual fallback: its hourly `schedule` is commented out so it doesn't race the Pi for commits, but it can still be triggered by hand from the Actions tab, and re-enabling the cron restores Actions-based collection. In that mode it opens (or comments on) a GitHub issue titled **Outage archive workflow failure** and closes it on the next healthy run.

## Running on a Raspberry Pi

A Pi (or any small Linux box) is enough to run both the collector and the dashboard — the live setup runs both on one Pi, each as its own systemd unit.

### The collector

This is what actually produces the archive — plain Python and HTTP, no browser required. Clone the repo, create a venv, install `requirements.txt`, and give the Pi push access with a repo **deploy key** — an SSH key added under the repo's Settings → Deploy keys with write access.

Sample units live in `deploy/systemd/`. The service sets the venv interpreter and an optional private env file for the healthchecks ping; edit the `User=` and hard-coded paths to match your layout:

```bash
# point git at the deploy key and use SSH
git remote set-url origin git@github.com:vmanam1/az-power-outage-archive.git
git config core.sshCommand "ssh -i ~/.ssh/id_ed25519_ghdeploy -o IdentitiesOnly=yes"

# optional: dead-man's-switch ping URL, kept out of the repo
echo 'HEALTHCHECK_URL=https://hc-ping.com/<your-uuid>' | sudo tee /etc/default/outage-archive

sudo cp deploy/systemd/outage-archive.service deploy/systemd/outage-archive.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now outage-archive.timer
```

Check on it with `systemctl status outage-archive.service`, `systemctl list-timers outage-archive.timer`, and `journalctl -u outage-archive.service`. While a provider's upstream is down the service will report `failed` (non-zero exit) even though the healthy providers still committed — that's cosmetic; the dead-man's-switch, not the exit code, is the real signal.

### The dashboard

Independent of the collector — it only *reads* the archive, so it can run on the Pi or anywhere else. The unit used in the live setup is `deploy/systemd/outage-dashboard.service` (auto-restarts on failure, starts at boot); edit `User=` and the paths for your layout:

```bash
sudo cp deploy/systemd/outage-dashboard.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now outage-dashboard.service
```

Check on it with `systemctl status outage-dashboard.service` and `journalctl -u outage-dashboard.service -f`. (A generic template also lives at `deployment/az-outage-dashboard.service.example`.)

That said, `app.py` runs Flask's development server, which is fine on a trusted network but not something to expose directly. If you're putting it on the public internet, front it with a real WSGI server behind an HTTPS reverse proxy, add whatever access control makes sense, and — again — leave debug mode off.

## Project layout

```text
az-power-outage-archive/
├── .github/workflows/   # Test CI + fallback collection workflow
├── dashboard/           # Archive scanning, caching, normalization, filters, region lookup
├── data/                # The snapshots, grouped by provider
├── deploy/systemd/      # Pi units: collector service + hourly timer + dashboard service
├── deployment/          # Generic example dashboard unit
├── providers/           # One collector per utility + shared validation
├── scripts/             # Runner, Pi collector (collect.sh), HTTP retry, archive writer, launcher
├── static/              # Dashboard CSS and JavaScript
├── templates/           # Flask HTML
├── tests/               # Collector, validation, archive-reader, and API tests
└── app.py               # Flask dashboard and API
```

## Built with

Python and Flask on the backend; Requests for all eleven collectors. The frontend is vanilla JavaScript with Leaflet (and markercluster) for the map and Chart.js for the charts. A Raspberry Pi on a systemd timer runs the hourly collection (with GitHub Actions as a manual fallback), GitHub Actions runs CI, healthchecks.io watches the collector, and the archive itself is just JSON in Git.

## Known limits

This can only preserve what utilities choose to publish — they routinely round customer counts, generalize locations, or leave small incidents off the map entirely, and none of that is recoverable after the fact. Public endpoints also change without warning and occasionally break a collector until it's fixed. Keep in mind that a historical-mode row is an observation at a snapshot, not necessarily a distinct outage; unique mode does its best to reconcile them but won't be perfect. A zero customer count can mean a genuine zero or just missing source data, since normalization treats both the same way. And a derived `≈` region is a nearest-place estimate from coordinates — near a boundary between two towns it can name the neighbor, which is why it's marked rather than presented as fact.

## Contributing

PRs welcome. If you touch a collector, add or update tests with mocked responses — tests should never hit live utility endpoints. If you touch the dashboard, keep the API tests passing and sanity-check the latest, historical, point-in-time, and unique-outage paths. Run the suite before you open a PR:

```bash
python -m unittest discover -s tests -v
```

## Disclaimer

This is an independent archive of publicly available information, built for research, education, and history. It isn't affiliated with, endorsed by, or operated by any of the utilities listed, and it makes no promises about completeness, accuracy, or timeliness. For current conditions, outage reporting, and anything urgent, use official utility and emergency channels.
