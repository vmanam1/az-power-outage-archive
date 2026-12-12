from datetime import datetime, timedelta, timezone
import hashlib
import json


ARIZONA_TZ = timezone(timedelta(hours=-7), name="MST")

# Each tracked utility belongs to one state. The archive began Arizona-only
# and now also covers California and New Mexico. A provider not listed here
# is treated as Arizona, which matches every provider written before the
# expansion. Keep this table in step with scripts/run.py; tests check that.
PROVIDER_STATES = {
    "aps": "AZ", "srp": "AZ", "tep": "AZ", "ues": "AZ", "ssvec": "AZ",
    "trico": "AZ", "ed3": "AZ", "mohave": "AZ", "navopache": "AZ",
    "dixie": "AZ", "garkane": "AZ",
    "pge": "CA", "sce": "CA", "sdge": "CA", "ladwp": "CA",
    "pnm": "NM",
}
DEFAULT_STATE = "AZ"

# Bounding boxes used to drop records outside a provider's own state (for
# example Navopache's New Mexico territory, or Dixie's and Garkane's Utah
# customers, which belong to an Arizona-only series).
#
# Arizona's border is almost exactly a lat/lon rectangle. The other two
# boxes are loose: California's also covers western Nevada and a strip of
# Arizona along the Colorado River, and New Mexico's includes El Paso, Texas
# (south of Las Cruces the border runs along 32 degrees, while the bootheel
# reaches 31.33). That is harmless because none of the tracked utilities
# serve those areas, so these boxes are a sanity check against bad
# coordinates rather than exact borders.
STATE_BOUNDS = {
    "AZ": {
        "min_latitude": 31.325,     # Mexico border
        "max_latitude": 37.005,     # Utah border
        "min_longitude": -114.82,   # California/Nevada border
        "max_longitude": -109.045,  # New Mexico border
    },
    "CA": {
        "min_latitude": 32.52,      # Mexico border
        "max_latitude": 42.01,      # Oregon border
        "min_longitude": -124.49,   # Pacific coast (Cape Mendocino)
        "max_longitude": -114.13,   # Colorado River
    },
    "NM": {
        "min_latitude": 31.33,      # Mexico border (bootheel)
        "max_latitude": 37.005,     # Colorado border
        "min_longitude": -109.055,  # Arizona border
        "max_longitude": -103.0,    # Texas/Oklahoma border
    },
}

# Kept for existing callers and tests.
ARIZONA_BOUNDS = STATE_BOUNDS["AZ"]


def state_for(provider_name):
    """Two-letter state of a provider, by its archive name (e.g. "pge")."""
    return PROVIDER_STATES.get(str(provider_name or "").lower(), DEFAULT_STATE)


def is_in_state(latitude, longitude, state):
    """True when the coordinates fall inside the state's bounding box."""
    bounds = STATE_BOUNDS.get(state)
    if bounds is None:
        return False
    if not isinstance(latitude, (int, float)) or isinstance(latitude, bool):
        return False
    if not isinstance(longitude, (int, float)) or isinstance(longitude, bool):
        return False
    return (
        bounds["min_latitude"] <= latitude <= bounds["max_latitude"]
        and bounds["min_longitude"] <= longitude <= bounds["max_longitude"]
    )


def is_in_arizona(latitude, longitude):
    """True when the coordinates fall inside Arizona's bounding box."""
    return is_in_state(latitude, longitude, "AZ")


def filter_snapshot_to_state(data, state):
    """
    Drops outages whose coordinates fall outside the given state and
    recomputes the summary counts. Records without coordinates are kept --
    they cannot be judged, and validation guarantees they carry another
    identifier.

    Returns ``(data, dropped_count, dropped_customers)``; when nothing is
    dropped the original object is returned untouched.
    """
    outages = data.get("outages")
    if not isinstance(outages, list):
        return data, 0, 0

    kept, dropped_count, dropped_customers = [], 0, 0
    for outage in outages:
        latitude = outage.get("latitude") if isinstance(outage, dict) else None
        longitude = outage.get("longitude") if isinstance(outage, dict) else None
        if latitude is not None and longitude is not None and not is_in_state(
            latitude, longitude, state
        ):
            dropped_count += 1
            customers = outage.get("customers")
            if isinstance(customers, int) and not isinstance(customers, bool):
                dropped_customers += customers
            continue
        kept.append(outage)

    if dropped_count == 0:
        return data, 0, 0

    filtered = dict(data)
    filtered["outages"] = kept
    summary = dict(data.get("summary") or {})
    summary["outage_count"] = len(kept)
    if isinstance(summary.get("customers_affected"), int):
        summary["customers_affected"] = max(
            0, summary["customers_affected"] - dropped_customers
        )
    filtered["summary"] = summary
    return filtered, dropped_count, dropped_customers


def filter_snapshot_to_arizona(data):
    """Arizona form of filter_snapshot_to_state, kept for existing callers."""
    return filter_snapshot_to_state(data, "AZ")


def format_epoch(epoch_ms):
    """
    Convert ArcGIS epoch milliseconds to Arizona time.
    """

    if not epoch_ms:
        return None

    return datetime.fromtimestamp(
        epoch_ms / 1000,
        tz=timezone.utc
    ).astimezone(ARIZONA_TZ).strftime("%Y-%m-%d %H:%M:%S %Z")


def format_iso_utc(value):
    """
    Convert an ISO-8601 UTC string (e.g. Kubra's "2026-12-04T16:46Z" or
    "2026-12-04T20:00:00Z") to Arizona time. Returns None for empty or
    unrecognized values rather than guessing.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+0000"
    elif len(text) > 6 and text[-6] in "+-" and text[-3] == ":":
        text = text[:-3] + text[-2:]
    for date_format in (
        "%Y-%m-%dT%H:%M:%S.%f%z",
        "%Y-%m-%dT%H:%M:%S%z",
        "%Y-%m-%dT%H:%M%z",
    ):
        try:
            parsed = datetime.strptime(text, date_format)
        except ValueError:
            continue
        return parsed.astimezone(ARIZONA_TZ).strftime("%Y-%m-%d %H:%M:%S %Z")
    return None


def format_local_time(value, date_format, tz_name):
    """
    Convert a text time in a utility's local zone (e.g. LADWP's
    "12/04/2026 15:00", Pacific time with daylight saving) to Arizona time.
    Returns None for empty or unparseable values rather than guessing.
    """
    from zoneinfo import ZoneInfo

    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.strptime(value.strip(), date_format)
    except ValueError:
        return None
    return parsed.replace(tzinfo=ZoneInfo(tz_name)).astimezone(
        ARIZONA_TZ
    ).strftime("%Y-%m-%d %H:%M:%S %Z")


def format_local_epoch(epoch_ms, tz_name):
    """
    Some utility layers (SCE's, LADWP's) store local wall-clock time in an
    epoch field as if it were UTC. Read the epoch's UTC wall-clock reading,
    treat it as local time in tz_name, and convert to Arizona time.
    """
    from zoneinfo import ZoneInfo

    if not isinstance(epoch_ms, (int, float)) or isinstance(epoch_ms, bool) or not epoch_ms:
        return None
    wall = datetime.fromtimestamp(epoch_ms / 1000, tz=timezone.utc).replace(tzinfo=None)
    return wall.replace(tzinfo=ZoneInfo(tz_name)).astimezone(
        ARIZONA_TZ
    ).strftime("%Y-%m-%d %H:%M:%S %Z")


def current_time():
    """
    Returns the current Arizona time.
    """

    return datetime.now(ARIZONA_TZ).strftime(
        "%Y-%m-%d %H:%M:%S %Z"
    )

def calculate_hash(data) -> str:
    """
    Returns a SHA-256 hash of any JSON-serializable value.
    """

    json_string = json.dumps(
        data,
        sort_keys=True,
        separators=(",", ":")
    )

    return hashlib.sha256(
        json_string.encode("utf-8")
    ).hexdigest()


def snapshot_content_hash(data: dict) -> str:
    """
    Returns a hash of the parts of a snapshot that represent a real change.

    Only the outage payload is hashed. Volatile metadata such as
    ``metadata.scraped_at`` (a fresh wall-clock timestamp every run) and feed
    refresh markers like ``summary.map_last_refreshed`` are intentionally
    excluded, so two scrapes with identical outages are recognised as
    unchanged and are not re-archived. ``summary`` counts are derived from the
    outages, so hashing the outages alone is sufficient.
    """

    return calculate_hash(data.get("outages") or [])
