"""Georeference verbatim specimen localities with the gazetteer's tools.

First pass (default): every distinct locality in the input TSV (columns
gbifID, locality) is run through the reconcile_locality canned query, and the
names it found are resolved to GeoNames places inside the unit it suggests.
Clear cases are georeferenced automatically; the rest are written to a review
file, one row per distinct locality, for a georeferencer to decide.

    python scripts/georeference.py data/georef-tests.tsv --extension <spatialite>

Review: add a row to the decisions file (columns key, decision, remarks; key
as in the review file) for each locality decided. Every run applies the
decisions file, so rerun to update the results and shrink the review file.
A decision may also override an automatic georeference.

Decisions:
    unit:<gid>                          the GADM state or district
    feature:<geonameid>[:<extent_m>]    a GeoNames place; extent defaults by feature code
    offset:<geonameid>:<distance_m>:<bearing_deg>[:<extent_m>]
                                        a distance and direction from a place
    none                                not georeferenced (say why in remarks)

The method is point-radius (Chapman & Wieczorek 2020, Georeferencing Best
Practices): uncertainty = extent of the feature + coordinate precision +
offset distance and direction errors. Output columns are Darwin Core terms.
"""

import argparse
import asyncio
import csv
import json
import math
import re
import sys
from datetime import date
from pathlib import Path

from datasette.app import Datasette

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "plugins"))
import locality_reconcile as lr  # noqa: E402

PROTOCOL = "Georeferencing Best Practices (Chapman & Wieczorek 2020), point-radius"
GEOREFERENCED_BY = "Claude (AI), geonomia-gazetteer tools"
STATUS = "requires verification"
NO_DATA = re.compile(r"^\W*(no (additional )?data|no data provided.*|unknown|none|"
                     r"not given|s\.\s*loc\.?|sine loco)\W*$", re.I)

# Default extent (m) of a feature: the distance from its GeoNames point to
# its furthest edge. Codes not listed fall back to their class.
EXTENT_BY_CODE = {
    "PPLC": 15000, "PPLA": 8000, "PPLA2": 5000, "PPLA3": 3000, "PPLA4": 3000,
    "PPL": 2000, "PPLX": 1000, "PPLL": 1000, "PPLF": 1000, "PPLH": 2000,
    "MT": 3000, "MTS": 10000, "HLL": 2000, "HLLS": 4000, "PK": 1500,
    "RDGE": 4000, "PLAT": 5000, "VAL": 4000, "UPLD": 10000, "MESA": 3000,
    "CAVE": 1000, "MN": 1000, "MNAU": 1000, "MNQ": 1000, "ISL": 3000,
    "ISLS": 10000, "PT": 1000, "CAPE": 1000, "BCH": 1000, "FLLS": 500,
    "LK": 2000, "RSV": 2000, "SWMP": 3000, "WTRC": 10000, "STM": 10000,
    "STMM": 1000, "STMC": 1000, "FRST": 5000, "RESF": 5000, "PRK": 5000,
    "RESN": 5000, "RES": 5000, "AREA": 5000, "EST": 2000, "ESTR": 2000,
    "FRM": 1000, "RSTN": 500, "SCH": 500, "HSP": 500, "AIRP": 1500,
    "HTL": 500, "BDG": 500, "PO": 500, "MSQE": 300, "CMP": 1000,
    "RD": 10000, "TRL": 10000, "RDJCT": 500, "BDGQ": 500,
}
EXTENT_BY_CLASS = {"P": 2000, "T": 3000, "H": 5000, "L": 5000, "V": 5000,
                   "S": 500, "R": 10000, "U": 10000}
# Features whose single point badly represents their size
EXTENT_OVERRIDE = {"kinabalu": 10000, "apo duat": 20000, "crocker range": 40000}
# Classes a lone name can be auto-accepted for; streams need a qualifier.
# Of class S (spots, buildings) only features a collector would cite.
AUTO_CLASSES = {"P", "T", "L", "V"}
AUTO_S_CODES = {"EST", "ESTR", "MN", "MNAU", "MNQ", "CAVE", "FRM", "CMP"}
# Road miles and distances need a person to read them
DISTANCE_RE = re.compile(r"\b(mile|miles|mi|km|kms|rd|road|jalan|jln)\b|\d+\s*(th|st|nd|rd)?\s*m\.?\s*s\b", re.I)
STREAM_QUALIFIER = re.compile(r"\b(mouth|kuala|confluence|bridge|crossing|falls?|"
                              r"waterfall|near|at)\b", re.I)
UNIT_WORDS = {"district", "dist", "division", "div", "daerah", "bahagian",
              "province", "residency", "state", "negeri"}
CLUSTER_M = 2000
# Words that may be capitalised on a label without naming a place
NOT_NAMES = lr.GENERIC | lr.CONNECTORS | UNIT_WORDS | set(lr.VARIANTS) | {
    "flora", "borneo", "north", "british", "malaya", "malay", "peninsula", "sabah",
    "sarawak", "malaysia", "f", "fr", "res", "hs", "hutan", "simpan", "nat", "np",
    "ulu", "upper", "lower", "kampung", "kpg", "kg", "sg", "sungai", "bt", "bkt",
    "gn", "g", "mt", "virgin", "jungle", "roadside", "riverside", "hillside",
    "secondary", "primary", "lowland", "montane", "old", "new", "opp", "dari",
    "sekitar", "st", "nd", "th", "first", "1st", "2nd", "3rd", "4th", "5th",
    "nbt", "co", "ltd", "timber", "timbers", "native", "special", "lic", "camp",
}


def key_of(locality):
    return re.sub(r"\s+", " ", (locality or "").strip().strip(".;,: ")).lower()


def distance_m(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * 6371008.8 * math.asin(math.sqrt(a))


def precision_m(lat, lon):
    """Uncertainty from the precision of a gazetteer coordinate: GeoNames
    points copied from older sources are often whole minutes."""
    on_minute = all(abs(v * 60 - round(v * 60)) < 0.02 for v in (lat, lon))
    return 1900 if on_minute else 20


def extent_of(place):
    name = place["name"].lower()
    for word, metres in EXTENT_OVERRIDE.items():
        if word in name:
            return metres
    population = place.get("population") or 0
    if place["feature_class"] == "P" and population >= 100000:
        return 8000
    if place["feature_class"] == "P" and population >= 20000:
        return 4000
    return EXTENT_BY_CODE.get(place["feature_code"],
                              EXTENT_BY_CLASS.get(place["feature_class"], 5000))


class Gazetteer:
    def __init__(self, db_path, extension):
        metadata = json.loads((ROOT / "resources" / "metadata.json").read_text("utf-8"))
        self.ds = Datasette([str(db_path)], plugins_dir=str(ROOT / "plugins"),
                            sqlite_extensions=[extension], metadata=metadata)
        self.db = None

    async def start(self):
        await self.ds.invoke_startup()
        self.db = self.ds.get_database("geonames")

    async def canned(self, query, **params):
        """Run a canned query, as an MCP client would."""
        response = await self.ds.client.get(
            f"/geonames/{query}.json", params={**params, "_shape": "objects"})
        response.raise_for_status()
        return response.json()["rows"]

    async def place(self, geonameid):
        rows = (await self.db.execute(
            """select g.geonameid, g.name, g.latitude, g.longitude, g.feature_class,
                      g.feature_code, coalesce(g.population, 0) as population,
                      pu.gid_1, pu.gid_2
               from geonames g left join place_units pu using (geonameid)
               where geonameid = ?""", [geonameid])).rows
        return dict(rows[0]) if rows else None

    async def unit(self, gid):
        rows = (await self.db.execute(
            "select gid, type, label, lat, lon, uncertainty_m from gadm_units where gid = ?",
            [gid])).rows
        return dict(rows[0]) if rows else None

    async def unit_at(self, lat, lon):
        gid_2, gid_1 = await lr.district_at(self.db, lat, lon)
        return await self.unit(gid_2 or gid_1) if (gid_2 or gid_1) else None

    async def spans(self, text):
        """The names found in the text, as the reconciliation service finds
        them (longest matches only), with their places."""
        tokens = lr.tokenize(text)
        spans = lr.candidate_spans(tokens)
        places, units = await lr.lookup_names(
            self.db, sorted({v for s in spans for v in s["variants"]}, key=str.lower))
        found = []
        for span in spans:
            variants = {v.lower() for v in span["variants"]}
            span["places"] = list({p["geonameid"]: p for p in places
                                   if p["matched"].lower() in variants}.values())
            span["units"] = [u for u in units if u["matched"].lower() in variants]
            if span["places"] or span["units"]:
                span["text"] = text[tokens[span["start"]][1]:tokens[span["end"] - 1][2]]
                # "X District" or "District X", not across punctuation
                before = after = ""
                if span["start"]:
                    prev = tokens[span["start"] - 1]
                    if not text[prev[2]:tokens[span["start"]][1]].strip():
                        before = prev[0].lower()
                if span["end"] < len(tokens):
                    nxt = tokens[span["end"]]
                    if not text[tokens[span["end"] - 1][2]:nxt[1]].strip(" ."):
                        after = nxt[0].lower()
                span["names_unit"] = bool(span["units"]) or after in UNIT_WORDS \
                    or before in UNIT_WORDS
                found.append(span)
        inside = lambda a, b: (b["start"] <= a["start"] and a["end"] <= b["end"]
                               and b["words"] > a["words"])
        found = [s for s in found if not any(inside(s, o) for o in found)]
        offsets = lr.parse_offsets(text, tokens)
        for s in found:
            s["offset"] = offsets.get(s["start"])
        covered = {i for s in found for i in range(s["start"], s["end"])}
        unknown = [t[0] for i, t in enumerate(tokens)
                   if i not in covered and t[0][:1].isupper() and len(t[0]) >= 3
                   and t[0].lower().rstrip(".") not in NOT_NAMES]
        return found, unknown


def georef_row(lat, lon, uncertainty, sources, remarks, unit, level, method):
    return {
        "decimalLatitude": f"{lat:.5f}" if lat is not None else "",
        "decimalLongitude": f"{lon:.5f}" if lon is not None else "",
        "geodeticDatum": "WGS84" if lat is not None else "",
        "coordinateUncertaintyInMeters": str(int(math.ceil(uncertainty))) if lat is not None else "",
        "georeferenceProtocol": PROTOCOL if lat is not None else "",
        "georeferenceSources": sources,
        "georeferenceRemarks": remarks,
        "georeferenceVerificationStatus": STATUS if lat is not None else "",
        "georeferencedBy": GEOREFERENCED_BY,
        "georeferencedDate": date.today().isoformat(),
        "gadm_gid": unit["gid"] if unit else "",
        "gadm_unit": unit["label"] if unit else "",
        "georef_level": level,
        "georef_method": method,
    }


def unit_georef(unit, remarks, method):
    return georef_row(unit["lat"], unit["lon"], unit["uncertainty_m"],
                      f"GADM 4.1 {unit['gid']}",
                      f"{unit['type']} centre, radius to furthest boundary point. {remarks}".strip(),
                      unit, unit["type"], method)


async def feature_georef(gaz, place, extent, remarks, method):
    precision = precision_m(place["latitude"], place["longitude"])
    # A coastal point can fall just outside GADM's coastline: use the
    # district place_units assigned it to (the nearest)
    unit = await gaz.unit_at(place["latitude"], place["longitude"]) \
        or await gaz.unit(place.get("gid_2") or place.get("gid_1") or "")
    note = (f'{place["name"]} ({place["feature_code"]}); extent {extent} m'
            f' + coordinate precision {precision} m. {remarks}').strip()
    return georef_row(place["latitude"], place["longitude"], extent + precision,
                      f"GeoNames {place['geonameid']}; GADM 4.1", note,
                      unit, "feature", method)


async def offset_georef(gaz, place, dist, bearing, extent, remarks, method):
    lat, lon = lr.destination(place["latitude"], place["longitude"], bearing, dist)
    precision = precision_m(place["latitude"], place["longitude"])
    # distance error 10%; direction error +/-22.5 degrees for a 16-point compass
    direction_error = 2 * dist * math.sin(math.radians(22.5) / 2)
    uncertainty = extent + precision + 0.1 * dist + direction_error
    unit = await gaz.unit_at(lat, lon)
    note = (f'{dist / 1000:g} km at {bearing:g} deg from {place["name"]} '
            f'({place["feature_code"]}); extent {extent} m + precision {precision} m '
            f'+ distance 10% + direction 22.5 deg. {remarks}').strip()
    return georef_row(lat, lon, uncertainty, f"GeoNames {place['geonameid']}; GADM 4.1",
                      note, unit, "offset", method)


def in_unit(place, unit):
    return place["gid_2"] == unit["gid"] if unit["type"] == "district" \
        else place["gid_1"] == unit["gid"]


async def first_pass(gaz, locality):
    """(georeference or None, review info)."""
    if not locality.strip() or NO_DATA.match(locality):
        return georef_row(None, None, 0, "", "no locality information", None,
                          "none", "auto"), None
    candidates = await gaz.canned("reconcile_locality", locality=locality,
                                  admin1="", admin2="")
    spans, unknown = await gaz.spans(locality)
    review = {"candidates": candidates[:5], "spans": spans, "unknown": unknown}
    if not candidates:
        review["reason"] = "no names recognised"
        return None, review
    top = candidates[0]
    if not top["is_match"]:
        review["reason"] = "no clear unit"
        return None, review
    if DISTANCE_RE.search(locality):
        review["reason"] = "distance or road"
        return None, review
    if unknown:
        review["reason"] = "name not in gazetteer"
        return None, review
    if any(s["names_unit"] and not s["units"] for s in spans):
        review["reason"] = "district named but not recognised"
        return None, review
    unit = await gaz.unit(top["gid"])
    if unit["type"] == "state" and any(
            u["type"] == "district" for s in spans for u in s["units"]):
        review["reason"] = "state matched but a district is named"
        return None, review

    # Names of places (not units) that resolve inside the matched unit
    resolved = []
    for span in spans:
        if span["names_unit"] or span.get("offset"):
            continue
        here = [p for p in span["places"] if in_unit(p, unit)]
        if here:
            resolved.append((span, here))
    if any(s.get("offset") for s in spans):
        review["reason"] = "offset"
        return None, review
    if not resolved:
        return unit_georef(unit, "Matched unit; no more specific place resolved.",
                           "auto"), None
    if len(resolved) > 1:
        review["reason"] = "several places named"
        return None, review
    span, here = resolved[0]
    first = here[0]
    if any(distance_m(first["latitude"], first["longitude"],
                      p["latitude"], p["longitude"]) > CLUSTER_M for p in here):
        review["reason"] = "name ambiguous within unit"
        return None, review
    classes = {p["feature_class"] if p["feature_code"] not in AUTO_S_CODES else "P"
               for p in here}
    if not classes <= AUTO_CLASSES and not (classes == {"H"} and
                                            STREAM_QUALIFIER.search(locality)):
        review["reason"] = f"feature class {','.join(sorted(classes))} needs judgement"
        return None, review
    # Prefer the most specific of the clustered points: settlement, then terrain
    best = sorted(here, key=lambda p: (extent_of(p), -p["population"]))[0]
    return await feature_georef(gaz, best, extent_of(best),
                                f'Name "{span["text"]}" in matched unit {unit["label"]}.',
                                "auto"), None


def describe_review(info):
    cands = "; ".join(f'{c["gid"]} {c["name"]} {c["score"]}{" MATCH" if c["is_match"] else ""}'
                      for c in info["candidates"])
    evidence = info["candidates"][0]["evidence"] if info["candidates"] else ""
    spans = []
    for s in info["spans"]:
        places = ", ".join(
            f'{p["geonameid"]} {p["name"]} {p["feature_code"]} {p["gid_2"] or p["gid_1"]}'
            for p in s["places"][:6])
        more = f" (+{len(s['places']) - 6})" if len(s["places"]) > 6 else ""
        units = ", ".join(u["gid"] for u in s["units"])
        offset = f" OFFSET {s['offset'][2]}" if s.get("offset") else ""
        spans.append(f'"{s["text"]}"{offset}: {places}{more}'
                     + (f" | units {units}" if units else ""))
    if info.get("unknown"):
        spans.append("NOT FOUND: " + ", ".join(info["unknown"]))
    return {"reason": info["reason"], "candidates": cands, "evidence": evidence,
            "names": " || ".join(spans)}


async def apply_decision(gaz, decision, remarks):
    parts = decision.strip().split(":")
    kind = parts[0].lower()
    if kind == "none":
        return georef_row(None, None, 0, "", remarks or "not georeferenced", None,
                          "none", "reviewed")
    if kind == "unit":
        unit = await gaz.unit(parts[1])
        if not unit:
            raise ValueError(f"unknown unit {parts[1]}")
        return unit_georef(unit, remarks, "reviewed")
    place = await gaz.place(int(parts[1]))
    if not place:
        raise ValueError(f"unknown geonameid {parts[1]}")
    if kind == "feature":
        extent = int(parts[2]) if len(parts) > 2 and parts[2] else extent_of(place)
        return await feature_georef(gaz, place, extent, remarks, "reviewed")
    if kind == "offset":
        extent = int(parts[4]) if len(parts) > 4 and parts[4] else extent_of(place)
        return await offset_georef(gaz, place, float(parts[2]), float(parts[3]),
                                   extent, remarks, "reviewed")
    raise ValueError(f"unknown decision {decision!r}")


OUT_COLUMNS = ["gbifID", "locality", "decimalLatitude", "decimalLongitude",
               "geodeticDatum", "coordinateUncertaintyInMeters", "georeferenceProtocol",
               "georeferenceSources", "georeferenceRemarks",
               "georeferenceVerificationStatus", "georeferencedBy", "georeferencedDate",
               "gadm_gid", "gadm_unit", "georef_level", "georef_method"]
REVIEW_COLUMNS = ["key", "records", "locality", "reason", "candidates", "evidence",
                  "names", "decision", "remarks"]


def read_tsv(path):
    with open(path, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f, delimiter="\t", quoting=csv.QUOTE_NONE,
                                   escapechar="\\"))


def write_tsv(path, columns, rows):
    """Plain tab-separated lines, no quoting: tabs and newlines in values
    become spaces, so quotation marks can be written as they are."""
    clean = lambda v: re.sub(r"[\t\r\n]+", " ", str(v))
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write("\t".join(columns) + "\n")
        for row in rows:
            f.write("\t".join(clean(row.get(c, "")) for c in columns) + "\n")


# --- collecting-trip evidence (optional) ------------------------------------
#
# Records of the same collecting trip collected on the same day were found
# close together. With --cluster-context (from scripts/cluster_context.py),
# a record's same-day and adjacent-day trip neighbours become anchors, once
# the gazetteer has confirmed them, and are used to choose between candidate
# places, to refine district/state results and to flag doubtful points.

SAME_DAY_M = 15000       # how far a collector plausibly ranged in a day
ADJACENT_DAY_M = 40000   # ... and between consecutive days
ANCHOR_FEATURE_M = 10000 # a neighbour's point within this of its own label's place
ANCHOR_SPREAD_M = 5000   # same-day anchors this close together refine a record
DAY_TRAVEL_M = 5000      # added to a refined record's uncertainty


def day_precise(date):
    """An event date to the day, not a range or a year/month placeholder."""
    return bool(date) and "/" not in date and not date.endswith("-01-01T00:00") \
        and len(date) >= 10


def load_context(path):
    context = {}
    for r in read_tsv(path):
        if not (day_precise(r["test_eventdate"]) and day_precise(r["eventdate"])):
            continue
        if not r["recordnumber_mainnumber"]:
            continue     # an unnumbered record could be a duplicate of the test record
        context.setdefault(r["test_gbifid"], []).append(r)
    return context


class Anchors:
    """Gazetteer-checked neighbour locations, cached by neighbour gbifid."""

    def __init__(self, gaz):
        self.gaz = gaz
        self.labels = {}
        self.cache = {}

    async def label(self, locality):
        """(unit gid or None, feature georef or None) for a neighbour's label."""
        key = key_of(locality)
        if key not in self.labels:
            unit, feature = None, None
            if key and not NO_DATA.match(locality):
                georef, info = await first_pass(self.gaz, locality)
                if georef and georef["georef_level"] == "feature":
                    feature = georef
                cands = info["candidates"] if info else []
                if georef and georef["gadm_gid"]:
                    unit = georef["gadm_gid"]
                elif cands and cands[0]["score"] >= 50:
                    unit = cands[0]["gid"]
            self.labels[key] = (unit, feature)
        return self.labels[key]

    async def anchor(self, n):
        """(lat, lon, radius_m, how) for a neighbour, or None if unconfirmed."""
        if n["gbifid"] in self.cache:
            return self.cache[n["gbifid"]]
        unit, feature = await self.label(n["locality"])
        result = None
        lat, lon = number(n["decimallatitude"]), number(n["decimallongitude"])
        if lat is not None and lon is not None:
            if feature and distance_m(lat, lon, float(feature["decimalLatitude"]),
                                      float(feature["decimalLongitude"])) <= ANCHOR_FEATURE_M:
                result = (lat, lon, precision_m(lat, lon), "published, near its label's place")
            elif unit:
                found = await self.gaz.unit_at(lat, lon)
                if found and (found["gid"] == unit or found["gid"].startswith(unit[:-2] + ".")):
                    result = (lat, lon, precision_m(lat, lon), "published, inside its label's unit")
        elif feature:
            result = (float(feature["decimalLatitude"]), float(feature["decimalLongitude"]),
                      float(feature["coordinateUncertaintyInMeters"]), "gazetteer place from its label")
        self.cache[n["gbifid"]] = result
        return result


def number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def spread_m(points):
    return max((distance_m(a[0], a[1], b[0], b[1]) for a in points for b in points), default=0)


def consensus(points, within):
    """The largest group of anchors lying within `within` of one of them;
    empty unless it holds at least two anchors and most of them. A trip
    cluster that mixes separate trips gives scattered anchors and no group."""
    best = []
    for p in points:
        group = [q for q in points if distance_m(p[0], p[1], q[0], q[1]) <= within]
        if len(group) > len(best):
            best = group
    return best if len(best) >= 2 and len(best) * 2 > len(points) else []


def centre(points):
    return (sum(p[0] for p in points) / len(points), sum(p[1] for p in points) / len(points))


async def label_places(gaz, locality):
    """Every gazetteer place named in a label (all candidates of every name)."""
    if not locality.strip():
        return []
    spans, _ = await gaz.spans(locality)
    return [p for s in spans if not s["names_unit"] for p in s["places"]]


def with_note(row, method, note):
    row = dict(row)
    row["georef_method"] = method
    row["georeferenceRemarks"] = f'{row["georeferenceRemarks"]} {note}'.strip()
    return row


async def apply_cluster(gaz, row, neighbours, anchors):
    """The record's georeference, adjusted by its trip neighbours."""
    same, adjacent = [], []
    for n in neighbours:
        a = await anchors.anchor(n)
        if a:
            (same if float(n["day_diff"]) == 0 else adjacent).append((*a, n["gbifid"]))
    if not same and not adjacent:
        return row
    level = row["georef_level"]

    if level in ("district", "state", "none") and same and spread_m(same) <= ANCHOR_SPREAD_M:
        lat, lon = centre(same)
        places = await label_places(gaz, row["locality"])
        unit = await gaz.unit_at(lat, lon)
        agrees = any(distance_m(lat, lon, p["latitude"], p["longitude"]) <= ANCHOR_SPREAD_M
                     for p in places)
        if level != "none" and unit and row["gadm_gid"] and (
                unit["gid"] == row["gadm_gid"] or unit["gid"].startswith(row["gadm_gid"][:-2] + ".")):
            agrees = True
        if agrees:
            radius = spread_m(same) + max(a[2] for a in same) + DAY_TRAVEL_M
            ids = ", ".join(a[4] for a in same)
            refined = georef_row(lat, lon, radius,
                                 f"{row['georeferenceSources']}; same-day trip records "
                                 f"(GBIF {ids})".strip("; "),
                                 f"Refined from {level} level: centre of {len(same)} "
                                 f"gazetteer-checked same-day records of the same trip "
                                 f"(GBIF {ids}); radius = their spread + their largest "
                                 f"uncertainty + {DAY_TRAVEL_M // 1000} km for a day's travel. "
                                 f"Previously: {row['georeferenceRemarks']}",
                                 unit, "cluster", "cluster-refined")
            return refined

    if level in ("feature", "offset"):
        lat, lon = float(row["decimalLatitude"]), float(row["decimalLongitude"])
        near = [a for a in same if distance_m(lat, lon, a[0], a[1]) <= SAME_DAY_M] + \
               [a for a in adjacent if distance_m(lat, lon, a[0], a[1]) <= ADJACENT_DAY_M]
        if near:
            return row
        # Only a coherent group of trip records can contradict the gazetteer
        reference = consensus(same, SAME_DAY_M) or consensus(adjacent, ADJACENT_DAY_M)
        if not reference:
            return row
        limit = SAME_DAY_M if reference[0] in same else ADJACENT_DAY_M
        # Another candidate place of a name in the label may fit the trip, as
        # long as it also fits the label's other names (a mixed-up trip
        # cluster must not override what the label itself says)
        spans, _ = await gaz.spans(row["locality"]) if row["locality"].strip() else ([], [])
        spans = [s for s in spans if not s["names_unit"] and s["places"]]
        fits = []
        for s in spans:
            others = [p for o in spans if o is not s for p in o["places"]]
            for p in s["places"]:
                d = min(distance_m(p["latitude"], p["longitude"], a[0], a[1]) for a in reference)
                consistent = not others or any(
                    distance_m(p["latitude"], p["longitude"], q["latitude"], q["longitude"])
                    <= ADJACENT_DAY_M for q in others)
                if d <= limit and consistent:
                    fits.append((d, p["geonameid"], p))
        fits = [(d, p) for d, _, p in sorted(fits)]
        if fits and level == "feature":
            _, place = fits[0]
            place = await gaz.place(place["geonameid"])
            moved = await feature_georef(
                gaz, place, extent_of(place),
                f"Chosen from the candidates for this name as the one within "
                f"{limit // 1000} km of the same trip's records "
                f"(GBIF {', '.join(a[4] for a in reference)}). Previously: "
                f"{row['georeferenceRemarks']}",
                "cluster-disambiguated")
            return moved
        far = min(distance_m(lat, lon, a[0], a[1]) for a in reference)
        return with_note(row, "cluster-flagged",
                         f"CHECK: {far / 1000:.0f} km from the nearest "
                         f"{'same-day' if same else 'adjacent-day'} record of the same trip "
                         f"(GBIF {', '.join(a[4] for a in reference)}).")
    return row


async def main(args):
    records = read_tsv(args.input)
    by_key = {}
    for r in records:
        by_key.setdefault(key_of(r["locality"]), []).append(r)

    gaz = Gazetteer(args.database, args.extension)
    await gaz.start()

    results, review_rows = {}, []
    decisions = {}
    if Path(args.decisions).exists():
        decisions = {r["key"]: r for r in read_tsv(args.decisions) if r.get("decision")}

    for key, group in by_key.items():
        locality = group[0]["locality"]
        if key in decisions:
            d = decisions[key]
            try:
                results[key] = await apply_decision(gaz, d["decision"], d.get("remarks", ""))
            except (ValueError, IndexError) as e:
                print(f"bad decision for {key!r}: {e}", file=sys.stderr)
                results[key] = None
            continue
        georef, info = await first_pass(gaz, locality)
        results[key] = georef
        if info is not None:
            review_rows.append({"key": key, "records": len(group), "locality": locality,
                                **describe_review(info), "decision": "", "remarks": ""})

    out = []
    for r in records:
        georef = results[key_of(r["locality"])] or georef_row(
            None, None, 0, "", "awaiting review", None, "none", "pending")
        out.append({"gbifID": r["gbifID"], "locality": r["locality"], **georef})
    if args.cluster_context:
        context = load_context(args.cluster_context)
        anchors = Anchors(gaz)
        for i, row in enumerate(out):
            if row["gbifID"] in context:
                adjusted = await apply_cluster(gaz, row, context[row["gbifID"]], anchors)
                out[i] = {**adjusted, "gbifID": row["gbifID"], "locality": row["locality"]}
    write_tsv(args.output, OUT_COLUMNS, out)
    # Related localities together: by the best candidate unit, then text
    review_rows.sort(key=lambda r: (r["candidates"].split(" ")[0], r["key"]))
    write_tsv(args.review, REVIEW_COLUMNS, review_rows)

    counts = {}
    for row in out:
        k = (row["georef_level"], row["georef_method"])
        counts[k] = counts.get(k, 0) + 1
    print(f"{len(out)} records, {len(by_key)} distinct localities")
    for (level, method), n in sorted(counts.items()):
        print(f"  {level:9} {method:9} {n}")
    reasons = {}
    for r in review_rows:
        reasons[r["reason"]] = reasons.get(r["reason"], 0) + 1
    print(f"{len(review_rows)} distinct localities to review: {reasons}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("input")
    parser.add_argument("--database", default=str(ROOT / "data" / "geonames.db"))
    parser.add_argument("--extension", default="spatialite")
    parser.add_argument("--output", default=str(ROOT / "data" / "georef-results.tsv"))
    parser.add_argument("--review", default=str(ROOT / "data" / "georef-review.tsv"))
    parser.add_argument("--decisions", default=str(ROOT / "resources" / "georef-decisions.tsv"),
                        help="reviewed decisions (key, decision, remarks), applied on "
                             "every run; they override the automatic georeference")
    parser.add_argument("--cluster-context",
                        help="trip neighbours from scripts/cluster_context.py; adds the "
                             "collecting-trip step (output defaults to "
                             "data/georef-results-cluster.tsv)")
    args = parser.parse_args()
    if args.cluster_context and args.output == parser.get_default("output"):
        args.output = str(ROOT / "data" / "georef-results-cluster.tsv")
    asyncio.run(main(args))
