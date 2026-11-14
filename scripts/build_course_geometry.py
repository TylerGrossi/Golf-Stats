"""Build per-hole course geometry from OpenStreetMap.

For every course in COURSES, downloads the mapped holes, greens and hazards inside
the course boundary and writes two derived files:

    data/derived/course_holes.csv    one row per hole: mapped length, doglegs,
                                     green depth / width, front and back of green
                                     relative to its center
    data/derived/course_hazards.csv  one row per bunker or water hazard near a hole:
                                     side, distance range from the mapped tee,
                                     and greenside position

Elevation (feet) comes from the USGS 3DEP elevation service (1 m lidar where available; US only, no key):
sampled 0 / 50 / 100 / 150 yds along the hole line from the back tee, and at the green's
front, center and back. Lookups are cached in data/osm_cache/elevation.json.

Distances along a hole are measured from the start of the OSM hole line, which is
usually the back tee; golf_mcp.py shifts them to the tees Tyler plays using the
scorecard yardage. Scorecard yardage is taken as the distance to the green's center.

Map data (c) OpenStreetMap contributors, ODbL 1.0, https://www.openstreetmap.org/copyright

    python -X utf8 scripts/build_course_geometry.py            # uses cached downloads
    python -X utf8 scripts/build_course_geometry.py --refresh  # re-download from OSM
"""
import argparse
import json
import math
import sys
import time
from pathlib import Path

import httpx
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import paths  # noqa: E402

OVERPASS = "https://overpass-api.de/api/interpreter"
HEADERS = {"User-Agent": "golf-stats-personal-project/0.1"}
YDS = 1.09361  # yards per meter
EPQS = "https://elevation.nationalmap.gov/arcgis/rest/services/3DEPElevation/ImageServer/getSamples"
TEE_SAMPLES = (0, 50, 100, 150)  # yds along the hole line where tee elevation is sampled

# Tyler's course name -> (OSM boundary "way/<id>" or "relation/<id>", hole ref prefix).
# Bethpage maps all five courses inside one boundary, told apart by "Red - 5" style refs.
COURSES = {
    "Bethpage Black":  ("way/29468839", "Black - "),
    "Bethpage Blue":   ("way/29468839", "Blue - "),
    "Bethpage Green":  ("way/29468839", "Green - "),
    "Bethpage Red":    ("way/29468839", "Red - "),
    "Bethpage Yellow": ("way/29468839", "Yellow - "),
    "Sebonack Golf Club":         ("way/28452574", ""),
    "Baiting Hollow":             ("way/29270704", ""),
    "Brentwood Country Club":     ("way/48997214", ""),
    "Spring Lake Thunderbird":    ("way/49533760", ""),
    "Pine Hollow":                ("way/88424064", ""),
    "Swan Lake":                  ("way/149473527", ""),
    "Black Bear":                 ("way/220048565", ""),
    "Mill Pond":                  ("way/403984983", ""),
    "Willow Creek Hamlet Course": ("relation/21365942", ""),
    "Wind Watch Hamlet Course":   ("relation/18238165", ""),
}
HAZARDS = {"bunker": "bunker", "water_hazard": "water", "lateral_water_hazard": "water"}


def fetch(boundary: str, cache: Path, refresh: bool) -> list:
    """Golf features inside a course boundary, cached as raw Overpass JSON."""
    if cache.exists() and not refresh:
        return json.loads(cache.read_text(encoding="utf-8"))
    kind, osm_id = boundary.split("/")
    q = (f'[out:json][timeout:120];{kind}({osm_id});map_to_area->.a;'
         f'(way["golf"~"^(hole|green|bunker|water_hazard|lateral_water_hazard)$"](area.a);'
         f'way["natural"="water"](area.a););out geom;')
    for attempt in range(5):
        try:
            r = httpx.post(OVERPASS, data={"data": q}, headers=HEADERS, timeout=180)
            r.raise_for_status()
            els = r.json()["elements"]
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(json.dumps(els), encoding="utf-8")
            time.sleep(5)  # stay well inside Overpass's fair-use limits
            return els
        except (httpx.HTTPError, ValueError):
            time.sleep(15 * (attempt + 1))
    raise RuntimeError(f"Overpass failed for {boundary}")


class Projector:
    """Lat/lon to local meters (equirectangular; fine at golf-course scale)."""
    def __init__(self, lat0, lon0):
        self.lat0, self.lon0, self.k = lat0, lon0, math.cos(math.radians(lat0))

    def __call__(self, pt):
        return ((pt["lon"] - self.lon0) * 111320 * self.k, (pt["lat"] - self.lat0) * 110540)

    def inverse(self, xy):
        return (round(self.lat0 + xy[1] / 110540, 6), round(self.lon0 + xy[0] / (111320 * self.k), 6))


class Elevation:
    """USGS 3DEP elevations in feet, fetched in batches and cached on disk ("lat,lon" keys).
    None where there is no data (outside the US)."""
    BATCH = 100

    def __init__(self, cache: Path, refresh: bool):
        self.cache = cache
        self.data = {} if refresh or not cache.exists() else json.loads(cache.read_text(encoding="utf-8"))

    def _batch(self, keys):
        pts = [[float(k.split(",")[1]), float(k.split(",")[0])] for k in keys]
        params = {"geometry": json.dumps({"points": pts, "spatialReference": {"wkid": 4326}}),
                  "geometryType": "esriGeometryMultipoint", "returnFirstValueOnly": "true", "f": "json"}
        for attempt in range(4):
            try:
                r = httpx.post(EPQS, data=params, headers=HEADERS, timeout=120)
                r.raise_for_status()
                out = [None] * len(keys)
                for smp in r.json()["samples"]:
                    try:
                        out[smp["locationId"]] = round(float(smp["value"]) * 3.28084, 1)
                    except (TypeError, ValueError):  # "NoData"
                        pass
                return out
            except (httpx.HTTPError, ValueError, KeyError):
                time.sleep(5 * (attempt + 1))
        raise RuntimeError("USGS elevation service failed")

    def fetch(self, keys):
        todo = sorted({k for k in keys if k not in self.data})
        for i in range(0, len(todo), self.BATCH):
            chunk = todo[i:i + self.BATCH]
            self.data.update(zip(chunk, self._batch(chunk)))
            self.cache.write_text(json.dumps(self.data), encoding="utf-8")
            print(f"  elevation: {min(i + self.BATCH, len(todo))}/{len(todo)} points", flush=True)

    def __getitem__(self, key):
        return self.data.get(key)


def point_at(line, d):
    """Point d meters along a polyline (clamped to its ends)."""
    for a, b in zip(line, line[1:]):
        L = math.dist(a, b)
        if d <= L:
            t = d / L if L else 0
            return (a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1]))
        d -= L
    return line[-1]


def seg_lengths(line):
    return [math.dist(a, b) for a, b in zip(line, line[1:])]


def locate(line, p):
    """Closest point on a polyline: (distance along line, signed offset; + = left)."""
    best, along = (math.inf, 0.0, 0.0), 0.0
    for (ax, ay), (bx, by) in zip(line, line[1:]):
        dx, dy = bx - ax, by - ay
        L2 = dx * dx + dy * dy or 1e-9
        t = max(0.0, min(1.0, ((p[0] - ax) * dx + (p[1] - ay) * dy) / L2))
        cx, cy = ax + t * dx, ay + t * dy
        d = math.dist(p, (cx, cy))
        if d < best[0]:
            side = 1 if dx * (p[1] - ay) - dy * (p[0] - ax) > 0 else -1
            best = (d, along + t * math.sqrt(L2), side * d)
        along += math.sqrt(L2)
    return best[1], best[2]


def centroid(poly):
    xs, ys = zip(*poly)
    return sum(xs) / len(xs), sum(ys) / len(ys)


def inside(poly, p):
    x, y, hit = p[0], p[1], False
    for (x1, y1), (x2, y2) in zip(poly, poly[1:] + poly[:1]):
        if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / (y2 - y1) + x1:
            hit = not hit
    return hit


def doglegs(line):
    """Bends over 15 degrees: list of (yards from tee, 'L'/'R', degrees)."""
    out, along = [], 0.0
    lens = seg_lengths(line)
    for i in range(1, len(line) - 1):
        along += lens[i - 1]
        a = math.atan2(line[i][1] - line[i - 1][1], line[i][0] - line[i - 1][0])
        b = math.atan2(line[i + 1][1] - line[i][1], line[i + 1][0] - line[i][0])
        turn = math.degrees((b - a + math.pi) % (2 * math.pi) - math.pi)
        if abs(turn) >= 15:
            out.append((round(along * YDS), "L" if turn > 0 else "R", round(abs(turn))))
    return out


def card_yardage():
    """Longest scorecard yardage per (course, hole), to pick between duplicate refs."""
    yds = pd.read_excel(paths.GOLF_STATS, sheet_name="Course Yardages")
    long = yds.melt(id_vars=["Course", "Tees"], var_name="Hole", value_name="Yds").dropna()
    long["Hole"] = long["Hole"].str.replace("Hole ", "").astype(int)
    return long.groupby(["Course", "Hole"])["Yds"].max().to_dict()


def build_course(name, els, prefix, cards):
    pts = [p for e in els for p in e.get("geometry", [])]
    proj = Projector(sum(p["lat"] for p in pts) / len(pts), sum(p["lon"] for p in pts) / len(pts))
    shape = lambda e: [proj(p) for p in e["geometry"]]
    greens = [shape(e) for e in els if e["tags"].get("golf") == "green"]
    hazards = [(HAZARDS.get(e["tags"].get("golf"), "water"), shape(e)) for e in els
               if e["tags"].get("golf") in HAZARDS or e["tags"].get("natural") == "water"]

    # Hole lines for this course, keyed by number; duplicates resolved by scorecard length.
    cands = {}
    for e in els:
        t = e["tags"]
        if t.get("golf") != "hole" or not t.get("ref", "").startswith(prefix):
            continue
        num = t["ref"][len(prefix):].strip()
        if num.isdigit():
            cands.setdefault(int(num), []).append(e)
    holes, haz_rows = [], []
    for num, options in sorted(cands.items()):
        card = cards.get((name, num))
        line_of = lambda e: shape(e)
        if card and len(options) > 1:
            options.sort(key=lambda e: abs(sum(seg_lengths(line_of(e))) * YDS - card))
        e = options[0]
        line = line_of(e)
        length = sum(seg_lengths(line))
        end = line[-1]
        # Green: the polygon containing the end of the hole line, else the nearest one.
        green = next((g for g in greens if inside(g, end)), None)
        if green is None and greens:
            g = min(greens, key=lambda g: math.dist(centroid(g), end))
            green = g if math.dist(centroid(g), end) < 50 else None
        row = {"Course": name, "Hole": num, "Par": e["tags"].get("par"),
               "MappedYds": round(length * YDS),
               "Doglegs": "; ".join(f"{d} at {at} yds ({deg} deg)" for at, d, deg in doglegs(line)),
               "GreenFound": green is not None}
        if green is not None:
            # Depth along the approach direction (last segment), width across it.
            (ax, ay), (bx, by) = line[-2], line[-1]
            L = math.dist((ax, ay), (bx, by)) or 1e-9
            ux, uy = (bx - ax) / L, (by - ay) / L
            cx, cy = centroid(green)
            along = [(x - cx) * ux + (y - cy) * uy for x, y in green]
            across = [-(x - cx) * uy + (y - cy) * ux for x, y in green]
            row.update({"GreenDepthYds": round((max(along) - min(along)) * YDS, 1),
                        "GreenWidthYds": round((max(across) - min(across)) * YDS, 1),
                        "FrontFromCenterYds": round(-min(along) * YDS, 1),
                        "BackFromCenterYds": round(max(along) * YDS, 1),
                        # Mapped distance from the line start to the green's center.
                        "MappedToCenterYds": round((length + (cx - bx) * ux + (cy - by) * uy) * YDS)})
        # Elevation: tee area along the line, and the green's front / center / back.
        pts = [point_at(line, y / YDS) for y in TEE_SAMPLES]
        if green is not None:
            pts += [(cx - row["FrontFromCenterYds"] / YDS * ux, cy - row["FrontFromCenterYds"] / YDS * uy),
                    (cx, cy),
                    (cx + row["BackFromCenterYds"] / YDS * ux, cy + row["BackFromCenterYds"] / YDS * uy)]
        # "lat,lon" keys; main() fetches them all in batches, then fills the Elev columns.
        row["_elev"] = [",".join(map(str, proj.inverse(p))) for p in pts]
        holes.append(row)

        for kind, poly in hazards:
            c = centroid(poly)
            s, off = locate(line, c)
            near_green = green is not None and min(math.dist(p, q) for p in poly for q in green) < 25
            if abs(off) > 45 and not near_green:
                continue
            spans = [locate(line, p)[0] for p in poly]
            pos = ""
            if near_green:
                gx, gy = centroid(green)
                f = (c[0] - gx) * ux + (c[1] - gy) * uy
                lr = -(c[0] - gx) * uy + (c[1] - gy) * ux
                pos = ("back" if f > 0 else "front") if abs(f) > abs(lr) else ("left" if lr > 0 else "right")
            haz_rows.append({"Course": name, "Hole": num, "Kind": kind,
                             "Side": "left" if off > 0 else "right",
                             "StartYds": round(min(spans) * YDS), "EndYds": round(max(spans) * YDS),
                             "OffsetYds": round(abs(off) * YDS), "Greenside": pos})
    return holes, haz_rows


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--refresh", action="store_true", help="re-download instead of using the cache")
    a = ap.parse_args()
    cards = card_yardage()
    elev = Elevation(paths.OSM_CACHE / "elevation.json", a.refresh)
    all_holes, all_haz = [], []
    for name, (boundary, prefix) in COURSES.items():
        cache = paths.OSM_CACHE / f"{boundary.replace('/', '_')}.json"
        els = fetch(boundary, cache, a.refresh)
        holes, haz = build_course(name, els, prefix, cards)
        all_holes += holes
        all_haz += haz
        greens = sum(h["GreenFound"] for h in holes)
        print(f"{name:<28} {len(holes):>2} holes, {greens:>2} greens, {len(haz):>3} hazards")
    elev.fetch([k for h in all_holes for k in h["_elev"]])
    for h in all_holes:
        z = [elev[k] for k in h.pop("_elev")]
        h.update({f"Elev{y}Ft": v for y, v in zip(TEE_SAMPLES, z)})
        if h["GreenFound"]:
            h.update({"GreenFrontElevFt": z[-3], "GreenElevFt": z[-2], "GreenBackElevFt": z[-1]})
    pd.DataFrame(all_holes).to_csv(paths.COURSE_HOLES, index=False)
    pd.DataFrame(all_haz).to_csv(paths.COURSE_HAZARDS, index=False)
    print(f"\nWrote {paths.COURSE_HOLES.name} and {paths.COURSE_HAZARDS.name}")


if __name__ == "__main__":
    main()
