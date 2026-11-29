"""Fetch collecting-trip context for georeferencing from a geonomia Datasette.

The geonomia instance clusters specimen records into collecting trips
(occ.cluster_stage1_id). For each record in the input TSV (column gbifID)
this fetches the other records of its trip collected within --days days:
their localities and any published coordinates. Records with the same
collection number (duplicates of the same gathering held by other herbaria)
are left out, so that a record's own published coordinates never count as
evidence for it.

    python scripts/cluster_context.py data/georef-tests.tsv

writes data/cluster-context.tsv (one row per test record and neighbour) and
data/georef-reference.tsv (the test records' own published coordinates,
for scoring only: see scripts/evaluate_georef.py).
"""

import argparse
import csv
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_BASE = "https://nickynicolson-geonomia-my-07cd456.hf.space/geonomia.json"
BATCH = 100


def query(base, sql, attempts=5):
    url = base + "?" + urllib.parse.urlencode({"sql": sql, "_shape": "objects"})
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(url, timeout=180) as response:
                body = json.load(response)
            break
        except (urllib.error.URLError, ConnectionError, TimeoutError) as e:
            if attempt == attempts - 1:
                raise
            print(f"retrying after {e}", file=sys.stderr)
            time.sleep(5 * (attempt + 1))
    if not body.get("ok", True):
        raise RuntimeError(body.get("error"))
    return body["rows"], body.get("truncated", False)


def number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def records(base, ids):
    """The test records' trip, date, collection number and coordinates."""
    out = []
    for i in range(0, len(ids), BATCH):
        rows, truncated = query(base, f"""
            select gbifid, cluster_stage1_id, eventdate_day_offset, eventdate,
                   recordedby_first_familyname, recordnumber_mainnumber,
                   decimallatitude, decimallongitude
            from occ where gbifid in ({','.join(ids[i:i + BATCH])})""")
        assert not truncated
        out += rows
    return out


def neighbours(base, tests, days):
    """Other records of each test record's trip within `days` days."""
    tests = [t for t in tests if number(t["cluster_stage1_id"]) is not None
             and number(t["eventdate_day_offset"]) is not None]
    out, pending = [], [tests[i:i + 20] for i in range(0, len(tests), 20)]
    while pending:
        chunk = pending.pop()
        values = ",".join(
            f"({t['gbifid']},{int(number(t['cluster_stage1_id']))},"
            f"{number(t['eventdate_day_offset'])},"
            f"{number(t['recordnumber_mainnumber']) if number(t['recordnumber_mainnumber']) is not None else -1})"
            for t in chunk)
        rows, truncated = query(base, f"""
            with t(g, c, d, rn) as (values {values})
            select t.g as test_gbifid, o.gbifid as gbifid,
                   o.eventdate_day_offset - t.d as day_diff, o.eventdate,
                   o.recordnumber_mainnumber, o.locality,
                   o.decimallatitude, o.decimallongitude
            from t join occ as o
              on o.cluster_stage1_id = t.c
             and abs(o.eventdate_day_offset - t.d) <= {days}
             and o.gbifid <> t.g
             and coalesce(o.recordnumber_mainnumber, -2) <> t.rn""")
        if truncated:
            if len(chunk) == 1:
                print(f"warning: neighbours of {chunk[0]['gbifid']} truncated",
                      file=sys.stderr)
                out += rows
            else:
                half = len(chunk) // 2
                pending += [chunk[:half], chunk[half:]]
            continue
        out += rows
    return out


def write(path, columns, rows):
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write("\t".join(columns) + "\n")
        for r in rows:
            f.write("\t".join(" ".join(str(r.get(c) if r.get(c) is not None else "").split())
                              for c in columns) + "\n")


def main(args):
    with open(args.input, encoding="utf-8", newline="") as f:
        ids = [r["gbifID"] for r in csv.DictReader(f, delimiter="\t", quoting=csv.QUOTE_NONE)]
    tests = records(args.base, ids)
    print(f"{len(tests)} of {len(ids)} records found; "
          f"{sum(1 for t in tests if number(t['cluster_stage1_id']) is not None)} in a trip")
    write(args.reference, ["gbifid", "decimallatitude", "decimallongitude"],
          [t for t in tests if number(t["decimallatitude"]) is not None])
    rows = neighbours(args.base, tests, args.days)
    dates = {str(t["gbifid"]): t["eventdate"] for t in tests}
    for r in rows:
        r["test_eventdate"] = dates[str(r["test_gbifid"])]
    # Never let a test record's own gathering into its evidence
    rn = {str(t["gbifid"]): number(t["recordnumber_mainnumber"]) for t in tests}
    for r in rows:
        assert str(r["gbifid"]) != str(r["test_gbifid"])
        own = rn[str(r["test_gbifid"])]
        assert own is None or number(r["recordnumber_mainnumber"]) != own
    write(args.output, ["test_gbifid", "test_eventdate", "gbifid", "day_diff", "eventdate",
                        "recordnumber_mainnumber", "locality",
                        "decimallatitude", "decimallongitude"], rows)
    print(f"{len(rows)} neighbour rows for "
          f"{len({r['test_gbifid'] for r in rows})} records written to {args.output}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("input")
    parser.add_argument("--base", default=DEFAULT_BASE,
                        help="the geonomia database's JSON endpoint")
    parser.add_argument("--days", type=int, default=2)
    parser.add_argument("--output", default=str(ROOT / "data" / "cluster-context.tsv"))
    parser.add_argument("--reference", default=str(ROOT / "data" / "georef-reference.tsv"))
    main(parser.parse_args())
