"""Export the MCP server's course-map strategy for Power BI.

One row per (Course, Tees, Hole) in golf_recommendations.xlsx:

    Map Tee Club   par 4 / 5: tee club from golf_mcp.tee_shot_plan (bunkers, water, doglegs);
                   par 3: the club whose range carries land on the mapped green most often,
                   at the "plays like" yardage. Blank where the hole isn't mapped.
    Strategy       short headline (club and aim) for the On Course Tool page, and
    Strategy Detail  the reason; both filled only for the tees from Tyler's most recent
                   round at that course, so a card can show them with MAX().
    Layout         green front / middle / back, elevation, green slope, doglegs, hazards.

Map data (c) OpenStreetMap contributors (ODbL); elevation USGS 3DEP.

    python -X utf8 scripts/export_course_strategy.py
"""
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import paths  # noqa: E402
import golf_mcp as g  # noqa: E402  (loads all data at import)


def par3_pick(front, back, adj):
    """Club with the most range carries landing between front and back at plays-like distance."""
    best = None
    for club, s in g.tyler_range.dropna(subset=["Carry Distance"]).groupby("Club Type")["Carry Distance"]:
        if len(s) < 10:
            continue
        on = ((s >= front + adj) & (s <= back + adj)).mean()
        if best is None or on > best[1]:
            best = (club, on)
    return best


def row_for(course, hole, tees, par, usual):
    out = {"Course": course, "Tees": tees, "Hole": hole,
           "Map Tee Club": None, "Strategy": None, "Strategy Detail": None, "Layout": None}
    layout, front, back, adj = g.hole_layout(course, hole, tees)
    if not layout or front is None and par == 3:
        return out
    out["Layout"] = " | ".join(l.strip() for l in layout)
    if par == 3 and front is not None:
        pick = par3_pick(front, back, adj)
        if pick:
            club, on = pick
            mid = g._card_yards(course, tees, hole)
            plays = f"plays like {mid + adj:.0f}" if abs(adj) >= 1 else f"{mid:.0f} yds"
            greenside = next((l.split(": ", 1)[1] for l in layout if "Greenside" in l), "")
            # "bunker back, bunker front, water front" -> "bunker back/front, water front"
            kinds = {}
            for item in filter(None, greenside.split(", ")):
                kind, _, where = item.partition(" ")
                kinds.setdefault(kind, []).append(where)
            greenside = ", ".join(f"{k} {'/'.join(v)}" for k, v in kinds.items())
            out["Map Tee Club"] = club.upper()
            out["Strategy"] = f"{club.upper()} · {plays}"
            out["Strategy Detail"] = (f"green {front:.0f}-{back:.0f}, {on:.0%} of your {club.upper()}s land on it"
                                      + (f" · {greenside}" if greenside else ""))
    elif par in (4, 5):
        p = g.tee_shot_plan(course, hole, tees)
        if p:
            best = p["rows"][0]
            club = p["pick"].upper()
            if p["margin"] is not None and p["margin"] < 0.05:
                club += f" or {p['rows'][1]['club'].upper()}"
            if p["corner"] and best["through"] >= 25:
                why = f"{best['through']:.0f}% of your {p['pick'].upper()}s run through the dogleg at {p['corner'][1]:.0f}"
            elif best["risk"] >= 3 and p["in_play"]:
                why = f"{best['risk']:.0f}% hazard risk ({', '.join(p['in_play'][:2])})"
            elif p["in_play"]:
                why = f"in play: {', '.join(p['in_play'][:2])}"
            else:
                why = "no bunkers or water in reach"
            aim = p["aim"].split(" (")[0]
            out["Map Tee Club"] = p["pick"].upper()
            out["Strategy"] = f"{club} · {aim}"
            out["Strategy Detail"] = f"{why} · leaves ~{best['left']:.0f}"
    if out["Strategy"] and usual:
        out["Strategy Detail"] = f"{tees} tees · {out['Strategy Detail']}"
    elif not usual:
        out["Strategy"] = out["Strategy Detail"] = None
    return out


def main():
    recs = g.recs_df.dropna(subset=["Course", "Hole", "Tees"])
    usual = {c: g._usual_tees(c) for c in recs["Course"].unique()}
    rows = [row_for(r["Course"], int(r["Hole"]), r["Tees"], int(r["Par"]) if pd.notna(r["Par"]) else 0,
                    str(r["Tees"]).lower() == str(usual[r["Course"]]).lower())
            for _, r in recs.iterrows()]
    df = pd.DataFrame(rows)
    df.to_csv(paths.COURSE_STRATEGY, index=False)
    print(f"Wrote {paths.COURSE_STRATEGY.name}: {len(df)} rows, "
          f"{df['Map Tee Club'].notna().sum()} with a map club, {df['Strategy'].notna().sum()} headlines")


if __name__ == "__main__":
    main()
