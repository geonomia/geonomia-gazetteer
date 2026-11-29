"""Score georeference results against reference coordinates.

    python scripts/evaluate_georef.py data/georef-results.tsv [data/georef-results-cluster.tsv ...]

For each results file (Darwin Core columns, as written by georeference.py):
the distance from each point to the reference point, and whether the
reference falls within the stated uncertainty radius, overall and by
georef_level and georef_method. With two or more files, also counts the
records whose point changed and whether they got closer.

The reference (data/georef-reference.tsv, from cluster_context.py) holds the
records' published coordinates, which are themselves sometimes wrong: the
largest misses are listed for checking rather than taken on trust.
"""

import argparse
import csv
import math
import statistics
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def distance_m(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * 6371008.8 * math.asin(math.sqrt(a))


def read(path):
    with open(path, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f, delimiter="\t", quoting=csv.QUOTE_NONE))


def scored(results, reference):
    out = {}
    for r in results:
        ref = reference.get(r["gbifID"])
        if not ref or not r["decimalLatitude"]:
            continue
        err = distance_m(float(r["decimalLatitude"]), float(r["decimalLongitude"]), *ref)
        radius = float(r["coordinateUncertaintyInMeters"])
        out[r["gbifID"]] = {**r, "error_m": err, "radius_m": radius, "inside": err <= radius}
    return out


def summary(rows):
    if not rows:
        return "        -"
    errs = sorted(r["error_m"] for r in rows)
    radii = [r["radius_m"] for r in rows]
    p90 = errs[min(len(errs) - 1, int(len(errs) * 0.9))]
    inside = sum(r["inside"] for r in rows) / len(rows)
    return (f"{len(rows):5d}  median error {statistics.median(errs) / 1000:7.1f} km  "
            f"p90 {p90 / 1000:7.1f} km  within radius {inside:6.1%}  "
            f"median radius {statistics.median(radii) / 1000:6.1f} km")


def report(name, rows, total):
    print(f"\n== {name}: {len(rows)} of {total} reference records have a point")
    print("  all        " + summary(list(rows.values())))
    for key in ("georef_level", "georef_method"):
        for value in sorted({r[key] for r in rows.values()}):
            print(f"  {value:10.10} " + summary([r for r in rows.values() if r[key] == value]))


def main(args):
    reference = {r["gbifid"]: (float(r["decimallatitude"]), float(r["decimallongitude"]))
                 for r in read(args.reference)}
    runs = [(Path(p).name, scored(read(p), reference)) for p in args.results]
    for name, rows in runs:
        report(name, rows, len(reference))
    if len(runs) > 1:
        (base_name, base), (name, other) = runs[0], runs[-1]
        changed = [g for g in other if g in base and
                   (base[g]["decimalLatitude"], base[g]["decimalLongitude"],
                    base[g]["coordinateUncertaintyInMeters"]) !=
                   (other[g]["decimalLatitude"], other[g]["decimalLongitude"],
                    other[g]["coordinateUncertaintyInMeters"])]
        better = sum(other[g]["error_m"] < base[g]["error_m"] for g in changed)
        print(f"\n== {name} against {base_name}: {len(changed)} reference records changed; "
              f"{better} closer, {len(changed) - better} further")
        for g in changed:
            b, o = base[g], other[g]
            print(f"  {g}  {b['error_m'] / 1000:6.1f} -> {o['error_m'] / 1000:6.1f} km  "
                  f"(radius {b['radius_m'] / 1000:.1f} -> {o['radius_m'] / 1000:.1f})  "
                  f"{o['georef_method']:22} {o['locality'][:60]}")
        newly = [g for g in other if g not in base]
        if newly:
            print(f"  {len(newly)} records newly georeferenced")
    name, rows = runs[-1]
    print(f"\n== Largest misses in {name} (reference outside the radius)")
    misses = sorted((r for r in rows.values() if not r["inside"]),
                    key=lambda r: r["error_m"] - r["radius_m"], reverse=True)
    for r in misses[:args.misses]:
        print(f"  {r['gbifID']}  error {r['error_m'] / 1000:6.1f} km, radius "
              f"{r['radius_m'] / 1000:5.1f}  {r['georef_level']:8} {r['locality'][:70]}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("results", nargs="+")
    parser.add_argument("--reference", default=str(ROOT / "data" / "georef-reference.tsv"))
    parser.add_argument("--misses", type=int, default=25)
    main(parser.parse_args())
