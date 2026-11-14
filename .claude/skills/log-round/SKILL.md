---
name: log-round
description: Log a golf round from a scorecard photo into data/raw/Golf Stats.xlsx. Use when Tyler shares a scorecard image or asks to log, add or enter a round.
---

# Log a round from a scorecard photo

1. **Read the photo(s).** For each golfer on the card, transcribe per hole: score, putts,
   fairway mark, GIR mark. Get course, tees, date and playing partners from the card; ask
   only for what isn't there (date usually defaults to today).
2. **Map marks to workbook codes.** Fairway: `1` hit, or the miss direction `←` `→` `↑` `↓`;
   leave it null on par 3s. GIR: `1` hit, `←` `→` `↑` (long) `↓` (short), or `NC` (no
   chance, i.e. the drive left no shot at the green). If a mark is unreadable, ask; never guess.
3. **Match names to the workbook.** Course names must match `Course Stats` exactly (e.g.
   "Mill Pond", "Wind Watch Hamlet Course"). Golfers are `Tyler`, `Rich`, `Ryan`.
   If the course/tees combo is missing, stop and ask Tyler to add it in Excel
   (Course Stats, Course Yardages, Course Handicaps).
4. **Write the JSON** to `data/raw/scorecards/<date> <course>.json` (format in the docstring
   of `scripts/log_round.py`; one entry in `rounds` per golfer). Save the photo next to it.
5. **Dry run and show it:** `python -X utf8 scripts/log_round.py "<json>"`. Show Tyler the
   printed card and totals, and get a yes before writing.
6. **Write:** add `--write`. It backs up the workbook to `data/raw/backups/`, writes through
   hidden Excel, then re-reads the file and checks Excel's lookups found every hole.
   Excel must not have `Golf Stats.xlsx` open (the script checks for the lock file). It stops
   if Excel opens the file read-only, and fails if the file on disk didn't change after saving.
   On success it then reruns `notebooks/Golf Analytics.ipynb` in place (rebuilds
   `data/derived/`) and refreshes the published Power BI model through the Fabric CLI,
   waiting for the result. `--no-notebook` / `--no-powerbi` skip those; `--notebook-only`
   and `--powerbi-only` rerun them without a new round (use these if one step failed).
7. **Afterward:** remind Tyler to restart the MCP server (it loads data once at import).
   If the Power BI step says `fab` isn't signed in, Tyler runs `fab auth login` once
   (browser sign-in, Stevens account); the gateway on the desktop must be running.

Python: `C:\Users\jrtgr\anaconda3\python.exe` on the laptop, `C:\Users\Owner\anaconda3\python.exe`
on the desktop (the default `python` has no pandas).
