"""Stage 4: turn APS/SRP boundary text into structured street names.

The LLM does the reading; it never produces coordinates. Results are cached
in derived/boundary_parse.jsonl, one line per distinct string. A small rule
parser covers the regular "A to B and C to D" shape so the pipeline can run
before the endpoint is configured; LLM results replace rule results.
"""

import json
import re
from concurrent.futures import ThreadPoolExecutor

import pandas as pd
from tqdm import tqdm

from . import DERIVED, llm

CACHE = DERIVED / "boundary_parse.jsonl"
BATCH = 20
WORKERS = 8
TYPES = ("box", "intersection", "partial", "relative", "unparseable")

SYSTEM = """You convert electric-utility outage boundary descriptions from Arizona into structured street names.

Each description names the streets that bound an outage area. Return JSON:
{"results": [{"id": <id>, "type": ..., "pair_1": [a, b], "pair_2": [c, d]}]}
Keep the reply compact: no other fields, no commentary.

type is one of:
- "box": four bounding streets, written "A to B and C to D". pair_1 = [A, B] (two roughly parallel streets), pair_2 = [C, D] (the two streets crossing them).
- "partial": a box with one or more sides missing or unknown, e.g. "A to B and C" or "UNKNOWN to B and C to D". Put null for each missing side.
- "intersection": just two crossing streets, "A and B". pair_1 = [A, null], pair_2 = [B, null].
- "relative": the area is given by distances or directions from a place ("2 Mi. N/O Salome"), not by street names.
- "unparseable": anything else.

Rules:
- Clean each street name for lookup in OpenStreetMap: single spaces, title case, keep the direction prefix (N, S, E, W) and street type (St, Ave, Rd, Dr, Blvd, Ln, Hwy, Pkwy, Trl ...). Fix obvious typos. Write numbered highways as "Hwy 188", "I-17", "US 60", "Loop 101".
- "UNKNOWN", "NON-DEDICATED", "bounds of service territory" and similar placeholders are not streets: use null.
- Never invent a street that is not in the text. Never output coordinates.
- Return one result per input id, in the same order."""

EXAMPLES = """Examples:
"S 55TH  AVE TO S 43RD  AVE AND W BUCKEYE  RD TO W BROADWAY  RD" -> {"type":"box","pair_1":["S 55th Ave","S 43rd Ave"],"pair_2":["W Buckeye Rd","W Broadway Rd"]}
"UNKNOWN TO N BEELINE  HWY AND E JOMAX  RD TO E SHEA  BLVD" -> {"type":"partial","pair_1":[null,"N Beeline Hwy"],"pair_2":["E Jomax Rd","E Shea Blvd"]}
"Alvey Ln. to Cornville Rd. and Schwab Ln." -> {"type":"partial","pair_1":["Alvey Ln","Cornville Rd"],"pair_2":["Schwab Ln",null]}
"Hidden Valley Rd. and Echo Canyon Rd." -> {"type":"intersection","pair_1":["Hidden Valley Rd",null],"pair_2":["Echo Canyon Rd",null]}
"2 Mi. N/O Salome To 19 Mi. S/E/O Salome Rd. And 7 Mi. W/O Salome To 17 Mi. E/O Salome Rd." -> {"type":"relative","pair_1":[null,null],"pair_2":[null,null]}"""

PLACEHOLDER = re.compile(r"^(unknown|non-dedicated|.*bounds of service territory.*)$", re.I)
RELATIVE = re.compile(r"\b\d+\s*mi\b\.?|\b[nsew]/o\b", re.I)


def _clean(name):
    name = re.sub(r"\s+", " ", name or "").strip(" .,")
    return None if not name or PLACEHOLDER.match(name) else name


def rule_parse(text):
    """Parse the regular shapes without an LLM. Conservative: gives up early."""
    result = {"type": "unparseable", "pair_1": [None, None], "pair_2": [None, None], "streets": [], "note": ""}
    if RELATIVE.search(text):
        return {**result, "type": "relative"}
    halves = re.split(r"\s+and\s+", text.strip(), flags=re.I)
    if len(halves) != 2:
        return result
    pairs = []
    for half in halves:
        sides = [_clean(s) for s in re.split(r"\s+to\s+", half, flags=re.I)]
        if len(sides) > 2:
            return result
        pairs.append(sides + [None] * (2 - len(sides)))
    streets = [s for pair in pairs for s in pair if s]
    counts = [sum(s is not None for s in pair) for pair in pairs]
    if counts == [2, 2]:
        kind = "box"
    elif counts == [1, 1] and all(len(re.split(r"\s+to\s+", h, flags=re.I)) == 1 for h in halves):
        kind = "intersection"
    elif len(streets) >= 2:
        kind = "partial"
    else:
        return result
    return {"type": kind, "pair_1": pairs[0], "pair_2": pairs[1], "streets": streets, "note": ""}


def _valid(item):
    pair = lambda p: isinstance(p, list) and len(p) == 2 and all(s is None or isinstance(s, str) for s in p)
    return item.get("type") in TYPES and pair(item.get("pair_1")) and pair(item.get("pair_2"))


def load_cache():
    if not CACHE.exists():
        return {}
    with open(CACHE, encoding="utf-8") as fh:
        return {rec["text"]: rec for rec in map(json.loads, fh)}


def _save_cache(cache):
    with open(CACHE, "w", encoding="utf-8") as fh:
        for text in sorted(cache):
            fh.write(json.dumps(cache[text], ensure_ascii=False) + "\n")


def _llm_batch(batch):
    """batch: list of (text, city). Returns {text: parsed dict}."""
    lines = [
        json.dumps({"id": i, "text": text, **({"city": city} if city else {})}, ensure_ascii=False)
        for i, (text, city) in enumerate(batch)
    ]
    reply = llm.chat_json(SYSTEM, EXAMPLES + "\n\nDescriptions:\n" + "\n".join(lines), reasoning_effort="low")
    out = {}
    for item in reply.get("results", []):
        idx = item.get("id")
        if isinstance(idx, int) and 0 <= idx < len(batch) and _valid(item):
            out[batch[idx][0]] = {
                "type": item["type"], "pair_1": item["pair_1"], "pair_2": item["pair_2"],
                "streets": [s for s in item["pair_1"] + item["pair_2"] if s],
                "note": "",
            }
    return out


def parse_boundaries(texts, use_llm=True, limit=None, progress=True):
    """Parse every distinct boundary string.

    texts: DataFrame with columns boundary_text and city (city may be null).
    limit: only send this many not-yet-parsed strings to the LLM (pilot runs).
    Returns a DataFrame indexed by text with the parse and its source.
    """
    todo = texts.dropna(subset=["boundary_text"]).drop_duplicates("boundary_text")
    cache = load_cache()
    for text in todo["boundary_text"]:
        if text not in cache:
            cache[text] = {"text": text, "source": "rule", **rule_parse(text)}

    if use_llm and llm.available():
        pending = [(r.boundary_text, r.city if isinstance(r.city, str) else None)
                   for r in todo.itertuples() if cache[r.boundary_text]["source"] != "llm"]
        if limit is not None:
            pending = pending[:limit]
        chunks = list(llm.batches(pending, BATCH))

        def work(batch):
            found = {}
            for attempt in range(2):  # one retry picks up items the reply skipped
                missing = [b for b in batch if b[0] not in found]
                if not missing:
                    break
                try:
                    found.update(_llm_batch(missing))
                except RuntimeError:  # endpoint failure: these keep their rule parse
                    break
            return found

        # A few requests at a time: the reasoning models take about a minute per batch.
        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            done = 0
            for found in tqdm(pool.map(work, chunks), total=len(chunks),
                              desc="LLM boundary parse", disable=not progress):
                for text, parsed in found.items():
                    cache[text] = {"text": text, "source": "llm", **parsed}
                done += 1
                if done % 5 == 0:
                    _save_cache(cache)
    _save_cache(cache)
    return pd.DataFrame([cache[t] for t in todo["boundary_text"]]).set_index("text")
