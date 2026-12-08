#!/usr/bin/env python3
"""
GBIF API probe: compare legacy and new GBIF name-matching responses.

Read-only diagnostic. It does not modify any pipeline file. Its purpose is to
show how the data returned by GBIF changes between:

  v1_backbone  GET /v1/species/match (legacy, flat format, GBIF Backbone 2023).
               This is what pygbif <= 0.6.5 name_backbone() called, i.e. what
               02_gbif_backbone_search.py and 05_gbif_ver_check.py were built on.
  v2_col       pygbif >= 0.7.0 species.name_backbone() -> GET /v2/species/match
               against COL Extended Release (pygbif 0.7.0's default checklist).
  v2_backbone  The same v2 endpoint, but against the GBIF Backbone checklist,
               to separate "format change" from "taxonomy change".

For a small fixed set of probe names it also runs v2_col with verbose=True and
with phylum/order/family constraints (as the pipeline does for disambiguation
and fuzzy fallback), calls species.gbif_to_col() on a legacy Backbone key, and
fetches /v2/species/match/metadata.

Usage:
    python gbif_api_probe.py --outdir gbif_probe_out
    python gbif_api_probe.py --outdir gbif_probe_out --input previous_02_output.csv

--input may be a CSV, TSV or XLSX with a 'scientificName' column (and
optionally phylum/order/family, plus the gbif_* columns of a previous run,
which are copied into the comparison as prev_* for reference).

Outputs (in --outdir):
    env.json            Python / pygbif versions and run settings
    metadata.json       /v2/species/match/metadata response
    raw/*.json          Raw response for every probe-name call
    comparison.csv      One row per name: key fields from each mode side by side
    vocab.json          Every distinct key and value seen per mode (top-level
                        keys, usage keys, diagnostics keys, matchType, status,
                        rank, issues...). This is the main input for redesigning
                        the parsing in 02/05 and the rules in gbif_rules.csv.

Requires: pygbif >= 0.7.0, requests, pandas (+ openpyxl for .xlsx input).
"""

import argparse
import json
import os
import platform
import re
import sys
import time
from collections import defaultdict

import pandas as pd
import requests

try:
    import pygbif
    from pygbif import species
except ImportError:
    sys.exit("pygbif is not installed in this environment.")

COL_XR_KEY = "7ddf754f-d193-4cc9-b351-99906754a03b"        # COL Extended Release
GBIF_BACKBONE_KEY = "d7dddbf4-2cf0-4f39-9b2a-bb099caae36c"  # legacy GBIF Backbone
V1_MATCH_URL = "https://api.gbif.org/v1/species/match"
V2_METADATA_URL = "https://api.gbif.org/v2/species/match/metadata"
HEADERS = {"User-Agent": "taxid-minting-gbif-api-probe"}
DELAY = 0.2  # seconds between calls

# Probe names chosen to hit each branch of the pipeline's decision logic.
PROBES = [
    # name, phylum, order, family, why
    ("Imogine mediterranea", "Platyhelminthes", "Polycladida", "Stylochidae",
     "ACCEPTED in 2023 Backbone, synonym of Stylochus mediterraneus on gbif.org"),
    ("Calopteryx splendens", "Arthropoda", "Odonata", "Calopterygidae",
     "plain accepted species (baseline)"),
    ("Felis concolor", "Chordata", "Carnivora", "Felidae",
     "well-known synonym (of Puma concolor)"),
    ("Etone flava", "Annelida", "Phyllodocida", "Phyllodocidae",
     "misspelling of Eteone flava (fuzzy path in 02)"),
    ("Cantharis", "Arthropoda", "Coleoptera", "Cantharidae",
     "genus homonym across families (disambiguation path in 02)"),
    ("Solieria", "Arthropoda", None, None,
     "genus homonym across kingdoms (homonym path in 02)"),
    ("Imogine notarealname", "Platyhelminthes", "Polycladida", "Stylochidae",
     "unknown epithet in a known genus (expect HIGHERRANK)"),
    ("Xyzzyx plughia", None, None, None,
     "nonsense name (expect NONE)"),
]
LEGACY_KEY_FOR_GBIF_TO_COL = 8033416  # Imogine mediterranea in the 2023 Backbone


# --------------------------------------------------------------------------
# API calls (each returns the parsed JSON, or {"_error": "..."})
# --------------------------------------------------------------------------

def _clean(params):
    return {k: v for k, v in params.items() if v is not None and not (isinstance(v, float) and pd.isna(v)) and str(v).strip() != ""}


def call_v1(name, verbose=False, **constraints):
    params = _clean({"name": name, "strict": "false",
                     "verbose": "true" if verbose else None, **constraints})
    try:
        r = requests.get(V1_MATCH_URL, params=params, headers=HEADERS, timeout=60)
        r.raise_for_status()
        return r.json()
    except Exception as e:
        return {"_error": f"{type(e).__name__}: {e}"}


def call_v2(name, checklist_key, verbose=False, **constraints):
    kwargs = _clean(constraints)
    if "class" in kwargs:
        kwargs["class_"] = kwargs.pop("class")
    try:
        return species.name_backbone(scientificName=name, strict=False,
                                     verbose=verbose or None,
                                     checklistKey=checklist_key, **kwargs)
    except Exception as e:
        return {"_error": f"{type(e).__name__}: {e}"}


def get_json(url):
    try:
        r = requests.get(url, headers=HEADERS, timeout=60)
        r.raise_for_status()
        return r.json()
    except Exception as e:
        return {"_error": f"{type(e).__name__}: {e}"}


# --------------------------------------------------------------------------
# Flattening for the comparison table (format-agnostic, uses .get throughout)
# --------------------------------------------------------------------------

def flatten_v1(res):
    if "_error" in res:
        return {"error": res["_error"]}
    return {
        "key": res.get("usageKey"),
        "name": res.get("scientificName"),
        "canonical": res.get("canonicalName"),
        "rank": res.get("rank"),
        "status": res.get("status"),
        "matchType": res.get("matchType"),
        "confidence": res.get("confidence"),
        "acceptedKey": res.get("acceptedUsageKey"),
        "acceptedName": None,  # not returned by v1 match
        "phylum": res.get("phylum"),
        "family": res.get("family"),
        "genus": res.get("genus"),
        "species": res.get("species"),
        "n_alternatives": len(res.get("alternatives") or []),
    }


def _classification_map(res):
    out = {}
    cl = res.get("classification")
    if isinstance(cl, list):
        for item in cl:
            if isinstance(item, dict) and item.get("rank"):
                out[str(item["rank"]).lower()] = item.get("name")
    return out


def flatten_v2(res):
    if "_error" in res:
        return {"error": res["_error"]}
    usage = res.get("usage") or {}
    accepted = res.get("acceptedUsage") or {}
    diag = res.get("diagnostics") or {}
    cl = _classification_map(res)
    return {
        "key": usage.get("key"),
        "name": usage.get("name"),
        "canonical": usage.get("canonicalName"),
        "rank": usage.get("rank"),
        "status": usage.get("status"),
        "matchType": diag.get("matchType"),
        "confidence": diag.get("confidence"),
        "synonym": res.get("synonym"),
        "acceptedKey": accepted.get("key"),
        "acceptedName": accepted.get("name"),
        "phylum": cl.get("phylum"),
        "family": cl.get("family"),
        "genus": cl.get("genus"),
        "species": cl.get("species"),
        "issues": ";".join(map(str, diag.get("issues") or [])) or None,
        "note": diag.get("note"),
        "n_alternatives": len(diag.get("alternatives") or []),
    }


# --------------------------------------------------------------------------
# Vocabulary collection: every key and categorical value seen, per mode
# --------------------------------------------------------------------------

def collect_vocab(vocab, mode, res):
    v = vocab[mode]
    if "_error" in res:
        v["errors"].add(res["_error"][:200])
        return
    v["top_level_keys"].update(res.keys())
    if mode.startswith("v1"):
        for f in ("matchType", "status", "rank"):
            if res.get(f) is not None:
                v[f].add(str(res[f]))
        for alt in res.get("alternatives") or []:
            v["alternative_keys"].update(alt.keys())
        return
    usage = res.get("usage") or {}
    v["usage_keys"].update(usage.keys())
    v["acceptedUsage_keys"].update((res.get("acceptedUsage") or {}).keys())
    diag = res.get("diagnostics") or {}
    v["diagnostics_keys"].update(diag.keys())
    for f, src in (("matchType", diag), ("status", usage), ("rank", usage)):
        if src.get(f) is not None:
            v[f].add(str(src[f]))
    for issue in diag.get("issues") or []:
        v["issues"].add(str(issue))
    if diag.get("note"):
        v["notes"].add(str(diag["note"]))
    v["synonym_values"].add(str(res.get("synonym")))
    for item in res.get("classification") or []:
        if isinstance(item, dict):
            v["classification_item_keys"].update(item.keys())
            if item.get("rank"):
                v["classification_ranks"].add(str(item["rank"]))
    for alt in diag.get("alternatives") or []:
        if isinstance(alt, dict):
            v["alternative_keys"].update(alt.keys())
            for f in ("usage", "diagnostics"):
                if isinstance(alt.get(f), dict):
                    v[f"alternative_{f}_keys"].update(alt[f].keys())


# --------------------------------------------------------------------------

def slug(text):
    return re.sub(r"[^A-Za-z0-9]+", "_", str(text)).strip("_")[:60]


def save(path, obj):
    with open(path, "w") as fh:
        json.dump(obj, fh, indent=2, ensure_ascii=False, default=str)


def read_input(path):
    ext = os.path.splitext(path)[1].lower()
    if ext in (".xlsx", ".xls"):
        df = pd.read_excel(path)
    elif ext in (".tsv", ".txt"):
        df = pd.read_csv(path, sep="\t")
    else:
        df = pd.read_csv(path)
    if "scientificName" not in df.columns:
        sys.exit(f"{path} has no 'scientificName' column")
    return df


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("--outdir", default="gbif_probe_out")
    ap.add_argument("--input", help="optional CSV/TSV/XLSX with scientificName (+ phylum/order/family)")
    ap.add_argument("--limit", type=int, default=None, help="max distinct names to take from --input")
    ap.add_argument("--no-probes", action="store_true", help="skip the built-in probe names")
    args = ap.parse_args()

    ver = getattr(pygbif, "__version__", "unknown")
    try:
        ver_tuple = tuple(int(x) for x in re.findall(r"\d+", ver)[:3])
    except ValueError:
        ver_tuple = (0, 0, 0)
    if ver_tuple < (0, 7, 0):
        sys.exit(f"pygbif {ver} found; this probe needs >= 0.7.0 (v2 name_backbone, gbif_to_col).")

    os.makedirs(os.path.join(args.outdir, "raw"), exist_ok=True)
    save(os.path.join(args.outdir, "env.json"), {
        "python": sys.version, "executable": sys.executable,
        "platform": platform.platform(), "pygbif_version": ver,
        "pygbif_file": pygbif.__file__, "requests_version": requests.__version__,
        "pandas_version": pd.__version__,
        "run_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "col_xr_key": COL_XR_KEY, "gbif_backbone_key": GBIF_BACKBONE_KEY,
    })
    print(f"pygbif {ver} at {pygbif.__file__}")

    save(os.path.join(args.outdir, "metadata.json"), get_json(V2_METADATA_URL))

    vocab = defaultdict(lambda: defaultdict(set))
    rows = []

    def run_name(i, name, phylum, order, family, why, prev, save_raw):
        cons = {"phylum": phylum, "order": order, "family": family}
        calls = {
            "v1_backbone": lambda: call_v1(name),
            "v2_col": lambda: call_v2(name, COL_XR_KEY),
            "v2_backbone": lambda: call_v2(name, GBIF_BACKBONE_KEY),
        }
        if save_raw:
            calls.update({
                "v1_backbone_verbose": lambda: call_v1(name, verbose=True),
                "v1_backbone_constrained": lambda: call_v1(name, **cons),
                "v2_col_verbose": lambda: call_v2(name, COL_XR_KEY, verbose=True),
                "v2_col_constrained": lambda: call_v2(name, COL_XR_KEY, **cons),
                "v2_backbone_verbose": lambda: call_v2(name, GBIF_BACKBONE_KEY, verbose=True),
            })
        row = {"source": "probe" if save_raw else "input", "scientificName": name,
               "phylum_in": phylum, "order_in": order, "family_in": family, "why": why}
        row.update(prev)
        for mode, fn in calls.items():
            res = fn()
            time.sleep(DELAY)
            collect_vocab(vocab, mode, res)
            if save_raw:
                save(os.path.join(args.outdir, "raw", f"{i:02d}_{slug(name)}__{mode}.json"), res)
            if mode in ("v1_backbone", "v2_col", "v2_backbone"):
                flat = flatten_v1(res) if mode.startswith("v1") else flatten_v2(res)
                row.update({f"{mode}__{k}": v for k, v in flat.items()})
        rows.append(row)
        print(f"  {name}: v1={row.get('v1_backbone__status')}/{row.get('v1_backbone__matchType')} "
              f"| v2_col={row.get('v2_col__status')}/{row.get('v2_col__matchType')} "
              f"-> {row.get('v2_col__acceptedName') or row.get('v2_col__name')}")

    if not args.no_probes:
        print("Probe names:")
        for i, (name, ph, od, fa, why) in enumerate(PROBES, 1):
            run_name(i, name, ph, od, fa, why, {}, save_raw=True)
        res = species.gbif_to_col(LEGACY_KEY_FOR_GBIF_TO_COL)
        save(os.path.join(args.outdir, "raw", f"gbif_to_col_{LEGACY_KEY_FOR_GBIF_TO_COL}.json"), res)
        collect_vocab(vocab, "gbif_to_col", res)

    if args.input:
        df = read_input(args.input)
        df = df.drop_duplicates(subset="scientificName")
        if args.limit:
            df = df.head(args.limit)
        prev_cols = [c for c in ("gbif_usageKey", "gbif_scientificName", "gbif_rank", "gbif_status",
                                 "gbif_matchType", "gbif_notes", "name_to_use") if c in df.columns]
        print(f"Input names ({len(df)}):")
        for _, r in df.iterrows():
            prev = {f"prev_{c}": r[c] for c in prev_cols}
            run_name(0, r["scientificName"], r.get("phylum"), r.get("order"), r.get("family"),
                     "", prev, save_raw=False)

    comp = pd.DataFrame(rows)
    comp.to_csv(os.path.join(args.outdir, "comparison.csv"), index=False)
    save(os.path.join(args.outdir, "vocab.json"),
         {mode: {k: sorted(v) for k, v in d.items()} for mode, d in vocab.items()})
    print(f"\nWrote {len(comp)} rows to {args.outdir}/comparison.csv; "
          f"vocabulary in {args.outdir}/vocab.json; raw JSON in {args.outdir}/raw/")


if __name__ == "__main__":
    main()
