"""Stage 3: label each outage planned / unplanned / unknown / not_an_outage.

The LLM labels the distinct (provider, cause, comments, event) texts, a few
hundred in total. Two signals are trusted without it: the TEP/UES ``event``
field, and causes that literally say "planned". Labels are cached in
derived/cause_labels.csv; rows in derived/cause_overrides.csv win over both.
"""

import json

import pandas as pd
from tqdm import tqdm

from . import DERIVED, llm

LABELS_PATH = DERIVED / "cause_labels.csv"
OVERRIDES_PATH = DERIVED / "cause_overrides.csv"
KEYS = ["provider", "cause", "comments", "event"]
LABELS = ("planned", "unplanned", "unknown", "not_an_outage")
SUBCATEGORIES = ("maintenance", "construction", "customer_requested", "weather", "equipment",
                 "vehicle_or_human", "wildlife_or_vegetation", "under_investigation", "other", "none")
LITERAL_PLANNED = {"planned outage", "ssvec planned outage", "planned maintenance"}
BATCH = 30

SYSTEM = """You classify power-outage records from Arizona electric utilities.

Each record has the utility, its "cause" text, its "comments" text and sometimes an "event" value. Decide:

label:
- "planned": scheduled in advance by the utility or requested by the customer (maintenance, construction, upgrades, scheduled switching, member-requested disconnects).
- "unplanned": a fault or hazard (weather, equipment failure, vehicle accident, animals, trees, downed lines, wildfire, emergency or safety shutoffs, another utility's failure).
- "unknown": the text does not say (e.g. "under investigation", "pending", "other", empty). Do not guess.
- "not_an_outage": the record says no customers lost power (e.g. "NO OUTAGE", "non-outage").

subcategory: one of maintenance, construction, customer_requested, weather, equipment, vehicle_or_human, wildlife_or_vegetation, under_investigation, other, none.

Notes on the sources:
- For the co-ops (trico, mohave, navopache, dixie, garkane) the comments field sometimes begins "Planned outage" or "Planned". For trico this flag is unreliable: it is set on thousands of records whose cause is "Pending Investigation" or an equipment fault. For trico, decide from the cause code and ignore that flag. For the other co-ops the flag is usable.
- Trico and ED3 causes carry numeric codes, e.g. "11 MAINTENANCE", "30 MATERIAL OR EQUIPMENT FAULT", "190 - Other planned".
- For srp, "comments" is SRP's own wording and is more informative than "cause", which is a coarse summary ("Other" hides storms and transformer failures).
- A record investigating an unexpected outage is "unknown" with subcategory "under_investigation" unless the text names the cause.

Return JSON: {"results": [{"id": <id>, "label": ..., "subcategory": ..., "reason": "<max 12 words>"}]}
One result per input id."""


def _blank(val):
    return "" if pd.isna(val) else str(val)


def _key(provider, cause, comments, event):
    return (provider, _blank(cause), _blank(comments), _blank(event))


def structural_label(provider, cause, comments, event):
    """Labels that need no model. Returns (label, subcategory) or None."""
    if _blank(event) == "Planned" or _blank(cause).strip().lower() in LITERAL_PLANNED:
        return "planned", "maintenance"
    return None


def _read(path):
    if not path.exists():
        return pd.DataFrame(columns=KEYS + ["label", "subcategory"])
    return pd.read_csv(path, dtype=str, keep_default_na=False)


def _llm_batch(batch):
    lines = [json.dumps({"id": i, "utility": k[0], "cause": k[1], "comments": k[2], "event": k[3]},
                        ensure_ascii=False) for i, k in enumerate(batch)]
    reply = llm.chat_json(SYSTEM, "Records:\n" + "\n".join(lines))
    out = {}
    for item in reply.get("results", []):
        idx = item.get("id")
        if isinstance(idx, int) and 0 <= idx < len(batch) and item.get("label") in LABELS:
            sub = item.get("subcategory")
            out[batch[idx]] = (item["label"], sub if sub in SUBCATEGORIES else "other",
                               str(item.get("reason") or ""))
    return out


def classify_combos(combos, use_llm=True, progress=True):
    """Label every distinct combination. Returns the label table (also saved)."""
    distinct = (combos.groupby(KEYS, dropna=False)
                .agg(n_outages=("outage_id", "nunique")).reset_index())
    cached = {_key(*r[:4]): r for r in _read(LABELS_PATH)[KEYS + ["label", "subcategory", "source", "reason"]]
              .itertuples(index=False)} if LABELS_PATH.exists() else {}

    rows = {}
    for r in distinct.itertuples(index=False):
        key = _key(r.provider, r.cause, r.comments, r.event)
        prev = cached.get(key)
        structural = structural_label(*key)
        if prev is not None and prev.source in ("llm", "structural+llm"):
            rows[key] = [prev.label, prev.subcategory, "llm", prev.reason]
        else:
            rows[key] = ["unknown", "none", "unlabelled", ""]
        # An explicit "Unplanned" event settles the label but not the kind.
        if structural:
            rows[key][:3] = [*structural, "structural"]
        elif key[3] == "Unplanned":
            rows[key][0], rows[key][2] = "unplanned", "structural" if rows[key][2] != "llm" else "structural+llm"

    if use_llm and llm.available():
        pending = [k for k, v in rows.items() if v[2] in ("unlabelled",) or
                   (v[2] == "structural" and k[3] == "Unplanned" and v[1] == "none")]
        chunks = list(llm.batches(pending, BATCH))
        for batch in tqdm(chunks, desc="LLM cause labels", disable=not progress):
            for key, (label, sub, reason) in _llm_batch(batch).items():
                if rows[key][2] == "structural":      # keep the event's verdict, take the kind
                    rows[key][1], rows[key][2], rows[key][3] = sub, "structural+llm", reason
                else:
                    rows[key] = [label, sub, "llm", reason]

    table = pd.DataFrame(
        [[*k, *v] for k, v in rows.items()], columns=KEYS + ["label", "subcategory", "source", "reason"]
    )
    counts = distinct.assign(**{c: distinct[c].map(_blank) for c in KEYS[1:]})
    table = table.merge(counts, on=KEYS, how="left").sort_values(["provider", "n_outages"], ascending=[True, False])
    table.to_csv(LABELS_PATH, index=False)
    if not OVERRIDES_PATH.exists():
        pd.DataFrame(columns=KEYS + ["label", "subcategory"]).to_csv(OVERRIDES_PATH, index=False)
    return apply_overrides(table)


def apply_overrides(table):
    overrides = _read(OVERRIDES_PATH)
    if overrides.empty:
        return table
    merged = table.merge(overrides, on=KEYS, how="left", suffixes=("", "_override"))
    hit = merged["label_override"].notna() & (merged["label_override"] != "")
    merged.loc[hit, "label"] = merged.loc[hit, "label_override"]
    has_sub = hit & merged["subcategory_override"].notna() & (merged["subcategory_override"] != "")
    merged.loc[has_sub, "subcategory"] = merged.loc[has_sub, "subcategory_override"]
    merged.loc[hit, "source"] = "override"
    return merged.drop(columns=["label_override", "subcategory_override"])


def label_outages(combos, table):
    """One label per outage.

    An outage can show several texts over its life ("Being Investigated", then
    "Vehicle accident"). A decisive label beats "unknown"; among decisive
    labels the most recently seen wins.
    """
    combos = combos.assign(**{c: combos[c].map(_blank) for c in KEYS[1:]})
    joined = combos.merge(table[KEYS + ["label", "subcategory"]], on=KEYS, how="left")
    joined["label"] = joined["label"].fillna("unknown")
    joined["subcategory"] = joined["subcategory"].fillna("none")
    rank = {"planned": 0, "unplanned": 0, "not_an_outage": 1, "unknown": 2}
    joined["rank"] = joined["label"].map(rank)
    best = (joined.sort_values(["outage_id", "rank", "last_seen"], ascending=[True, True, False])
            .drop_duplicates("outage_id").set_index("outage_id"))
    return best[["label", "subcategory"]]
