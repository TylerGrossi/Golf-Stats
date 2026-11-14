# Golf Stats — agent orientation

Personal golf performance analytics for **Tyler** (with comparison golfers Rich and Ryan).
Three surfaces over one Excel-based dataset: a Jupyter notebook that computes derived
metrics, an MCP server that exposes ~65 analysis tools to Claude, and a Power BI dashboard.

There is no application, no test suite, and no build. "Running the project" means either
executing notebook cells or starting the MCP server.

## Layout

```
paths.py                    Single source of truth for data locations — import it, never hardcode
golf_mcp.py                 MCP server, ~65 @mcp.tool() functions
notebooks/
  Golf Analytics.ipynb      Builds everything in data/derived/
data/
  raw/Golf Stats.xlsx       The one hand-maintained input. Everything derives from it
  derived/                  Notebook output — regenerate, don't hand-edit
dashboards/                 Power BI (.pbix), opened manually
docs/                       DATA_DICTIONARY.md + images
eval/                       Local Ollama models on the MCP tools: run_eval.py scores tool choice, chat.py is interactive
scripts/
  build_course_geometry.py  OpenStreetMap -> data/derived/course_holes.csv + course_hazards.csv
  export_course_strategy.py golf_mcp map strategy -> data/derived/course_strategy.csv (Power BI
                            On Course Tool); log_round.py reruns it after the notebook
  log_round.py              Scorecard JSON -> every round sheet of Golf Stats.xlsx, written through
                            Excel (pywin32), never openpyxl, then reruns the notebook.
                            Workflow: .claude/skills/log-round/
charts/                     PNGs from chart_* tools (gitignored)
archive/                    Retired inputs, read by nothing in the live pipeline
```

**`data/raw/Golf Stats.xlsx` is the single source of truth.** The MCP server, the notebook,
and Power BI all trace back to it. Anything in `archive/` is retired — don't reintroduce it.

## The pipeline

```
data/raw/Golf Stats.xlsx        ← hand-maintained source of truth
      │
      ├─ notebooks/Golf Analytics.ipynb   (run top to bottom)
      │        ↓
      │   data/derived/strokes_gained_summary.xlsx
      │   data/derived/round_profiles.xlsx
      │   data/derived/clutch_score_analysis.xlsx
      │   data/derived/club_ranges.xlsx
      │   data/derived/club_selector.xlsx
      │   data/derived/golf_recommendations.xlsx
      │        ↓
      └─ golf_mcp.py  → ~65 tools Claude can call
```

`dashboards/Golf Dashboard 2.0.pbip` reads six of these files independently. Every query loads
them as `File.Contents(GolfRoot & "data\raw\Golf Stats.xlsx")`, where `GolfRoot` is a Power
Query text parameter (`SemanticModel/definition/expressions.tmdl`) set to the desktop's
`C:\Users\Owner\Desktop\Tyler\OneDrive\Projects\Golf Stats\`. It replaced a function that tried
each machine's folder in turn: the Power BI service can't refresh a data source found that way,
but it can refresh a parameter joined to a fixed path. Keep that shape (parameter & literal) in
every partition. On the laptop, set `GolfRoot` via Transform data > Edit parameters and don't
publish from there.

The model is published to the Stevens Power BI service (My workspace) and refreshed through
the on-premises data gateway (personal mode) on the desktop. `scripts/log_round.py` triggers
that refresh after the notebook via the Fabric CLI (`fab api -A powerbi ...`; sign in once
with `fab auth login`). After editing anything under `dashboards/`, run
`python scripts/log_round.py --publish`: it backs up the online model and report to
`data/raw/backups/powerbi/`, publishes both in place (same ids and links; the report goes up
from a temp copy whose `definition.pbir` points at the model id, since the service rejects
`byPath`), then refreshes. A new file source needs its credentials set once in the model's
settings online, with privacy level Organizational like the others, or refresh fails.
The legacy `.pbix` still uses absolute paths. Files read:
`Golf Stats.xlsx`, `strokes_gained_summary.xlsx`, `round_profiles.xlsx`,
`clutch_score_analysis.xlsx`, `club_ranges.xlsx`, `golf_recommendations.xlsx`, and
`course_strategy.csv`, which the `Recommendations` query left-joins on Course + Tees + Hole to
add `Map Tee Club`, `Strategy`, `Strategy Detail`, `Layout` and `Tee Club` (map pick, else the
notebook's). Measures `Hole Strategy` / `Hole Strategy Detail` feed the On Course Tool's top
cards and fall back to the notebook `Recommendation` on unmapped holes.
It does **not** use `club_selector.xlsx` — that file feeds the MCP server only.

### Paths

`paths.py` exports a constant per file (`GOLF_STATS`, `STROKES_GAINED`, `CLUB_RANGES`, …) as
`pathlib.Path` objects resolved relative to the repo root. **Use these — never write a bare
filename literal.** `golf_mcp.py` does `import paths`; the notebook's first cell walks up from
the working directory to find the repo root, adds it to `sys.path`, and imports the constants
by name.

`GOLF_DATA_DIR` overrides the data root. Note the semantics changed in the restructure: it now
points at a directory containing `raw/` and `derived/`, not at a flat directory of workbooks.

### Notebook cell order matters

Cells are not independent. Sections run top to bottom; `idx` is the 0-based cell index in the
`.ipynb` JSON, for when you need to edit a specific cell programmatically.

| Section heading | idx | Reads | Writes |
|---|---|---|---|
| *(path bootstrap)* | 0 | — | — |
| Feature Importances | 2, 3 | `DATA_CSV` *(archived)* | *(nothing — exploratory RF classifier / regressor)* |
| Shots Gained | 5 | `GOLF_STATS` | `STROKES_GAINED` |
| Round Profiling | 7 | `GOLF_STATS` | `ROUND_PROFILES` |
| Clutch Score | 9 | `GOLF_STATS` | `CLUTCH_SCORES` |
| Club Recommendations | 11 | `GOLF_STATS` | `CLUB_SELECTOR` |
| Club Recommendations | 12 | `GOLF_STATS` | `CLUB_RANGES` |
| Golf Recommendations | 14 | `GOLF_STATS`, `CLUB_RANGES` | `RECOMMENDATIONS` |

**Cell 0 must run first** (nothing else resolves without it), and the `CLUB_RANGES` cell must
run **before** Golf Recommendations. Every other section reads only `GOLF_STATS`, so order is
otherwise free; running top to bottom satisfies everything. After adding rounds, run the whole
notebook, then restart the MCP server (it loads all data once at import).

Note the Club Recommendations cell that writes `CLUB_RANGES` ends with an `input()` prompt, so
"run all" in Jupyter waits there for an answer. Headless runs (`scripts/log_round.py`, which
reruns the notebook after `--write`, or `--notebook-only` alone) have no stdin, so the cell
catches that and skips the lookup.

Feature Importances is exploratory only — it writes nothing, reads an archived one-course
CSV, and can be skipped.

### Course geometry (OpenStreetMap)

`scripts/build_course_geometry.py` downloads mapped holes, greens, bunkers and water inside each
course boundary listed in its `COURSES` dict, caches the raw Overpass JSON in `data/osm_cache/`
(gitignored), and writes `course_holes.csv` (green depth / width, front and back of green from
its center, doglegs) and `course_hazards.csv`. `golf_mcp.hole_layout()` shifts the mapped
distances (which start at the back tee) to the tees played using `Course Yardages`, treating
the scorecard yardage as the green's center, and refuses holes whose mapped length is 40+ yds
shorter than the card. Elevation comes from the USGS 3DEP `getSamples` service (1 m lidar on
Long Island, no key, batched 100 points per request, cached in `data/osm_cache/elevation.json`):
`Elev0Ft`…`Elev150Ft` along the line from the back tee, plus `GreenFront/GreenElev/GreenBackElevFt`.
`hole_layout()` interpolates the tee elevation at the tees played and, on par 3s, converts the
rise or fall into a "plays like" yardage (1 yd per 3 ft rule of thumb), which `get_par3_plan`
uses to pick clubs. `tee_shot_plan()` scores each tee club (D, 3W, 3H, 5i range shots) on
par 4s / 5s against the mapped hazards and the first dogleg in reach, weighting side hazards
by Tyler's course miss rates (right / left from `Hole Log` Fairways, scaled by each club's
range side-carry spread) and using approximate stroke costs (bunker 0.45, water 1.3, through
the dogleg 0.25, 0.0045 per yard left). Its output is appended to `get_hole_recommendations`
and `get_hole_history`. A dogleg is a bend in the mapped hole line, which mappers often put at
the landing area, so "through the dogleg" is approximate. Run with `--refresh` to re-download. Map data is © OpenStreetMap
contributors (ODbL); keep that credit wherever the data is shown. Not mapped: Wailea Emerald /
Gold, Ka'anapali, Cherry Creek, Crystal Springs; Middle Island's holes have no numbers.

## Known issues — read before trusting any number

1. **Strokes gained is heuristic, not tour-baseline.** The Shots Gained cell assigns SG_OTT as
   a flat ±0.15 on fairway hit/miss and SG_Approach as ±0.3/−0.2 on GIR, with SG_ARG as the
   leftover residual. These are invented constants, not PGA Tour expected-strokes tables.
   Treat SG values as an internal consistency index, not a figure comparable to published
   strokes-gained numbers. This is why `get_strokes_gained_summary` reports large negative
   totals (≈ −19 over 10 rounds) — the baseline is not a real scratch golfer.

2. **Round profile ratings are relative, not absolute.** Each area is z-scored against that
   golfer's *own* history, so `On` means "good for you," not "good." Cross-golfer comparison
   of ratings is meaningless — compare the raw `Fairway%` / `GIR%` / `UpDown%` / `TotalPutts`
   columns instead. Ryan has only 9 rounds behind his baseline (`BaselineRounds` records this),
   so his ratings move a lot as rounds are added.

3. **Everything in `archive/` is retired**, kept for reference only: `Golf Stats Multiple
   Users.xlsx` (superseded by `Golf Stats.xlsx`), `clutch_scores_advanced.xlsx` and
   `profiled_rounds_clustered.xlsx` (single-golfer predecessors, no `Golfer` column), and
   `data.csv` (a Bethpage-Blue-only fragment, 36 rows, read only by the exploratory
   Feature Importances cells). Don't wire new work to any of them.

## golf_mcp.py

Single ~2,600-line module. Structure, top to bottom:

- **Server config.** `FastMCP(..., instructions=...)` carries server-wide guidance every client
  sees (call a tool before answering, lead with a direct answer, chart_* only when asked).
- **Load & slice.** All workbooks are read at *import time* into module globals,
  then filtered to `Golfer == "Tyler"` into `tyler`, `tyler_sg`, `tyler_clutch`, `tyler_range`,
  `tyler_putts`, `tyler_holes`, `tyler_hcap`, `tyler_raps`. Data changes require a restart.
  `tyler_range` drops `1i` (other people hitting on Tyler's Rapsodo); `tyler_hcap` drops
  rounds `Golf Scores` marks as 9 holes. `_club()` normalises names like "driver" / "7 iron".
- **Chart helpers.** `save_chart()` writes PNGs to `paths.CHARTS` (`charts/`, gitignored);
  `chart_result()` returns `[text, Image]` so the chart shows inline in Claude (mobile too),
  with the local path in the text unless `GOLF_MCP_REMOTE` is set. `style_ax()` applies the dark theme
  (`#1a1a2e` figure, `#16213e` axes).
- **Tools**, grouped by banner comment: scoring, handicap, range/launch-monitor
  stats, club gapping, strokes gained, putting, course breakdowns, clutch, charts, ball-flight
  simulation, and club fitting.

Conventions to match when adding a tool:

- Run `python -X utf8 eval/run_eval.py` (and `--questions eval/questions_hard.jsonl`) before
  and after; a docstring change can shift which tool a model picks for other questions.
- When the answer needs a judgement (better/worse, which club), have the tool state it in an
  `ANSWER:` or `VERDICT:` line instead of leaving it to the model.
- Decorate with `@mcp.tool()`, return `str`, and give it a docstring — the docstring is what
  Claude sees when choosing tools.
- Return pandas frames via `.to_string(index=False)`, not `.to_markdown()` or raw repr.
- Chart tools use `@mcp.tool(structured_output=False)`, `-> list`, and end with
  `return chart_result(fig, 'name')`.
- Club identifiers are lowercase and follow `CLUB_ORDER`
  (`lw - 30`, `lw - 50`, `lw`, `sw`, `gw`, `pw`, `9i`…`4i`, `3h`, `3w`, `d`).
- Read from the `tyler_*` slices, not the raw frames, unless the tool is explicitly a
  multi-golfer comparison (see `compare_with_partner`).

### Running it

```powershell
python golf_mcp.py                       # stdio (Claude Code via .mcp.json, eval harness)
```

Setting `PORT` switches to Streamable HTTP on `0.0.0.0:$PORT` (stateless, JSON responses) at
`/<GOLF_MCP_SECRET>/mcp`; it refuses to start without a 20+ character secret.
`FASTMCP_HOST` overrides the bind address (use `127.0.0.1` to test locally).

### Remote connector (Claude mobile / claude.ai)

The server is deployed to Google Cloud Run (service `golf-mcp`, region `us-east1`) by
`scripts/deploy_cloud_run.py`: Cloud Build builds the `Dockerfile` from the files whitelisted
in `.gcloudignore` (server, `paths.py`, `Golf Stats.xlsx`, `data/derived/`), so the cloud copy
answers from the data as of the last deploy. `log_round.py` redeploys after the notebook
whenever `.mcp_secret` exists (`--no-cloud` skips it). The service allows unauthenticated
requests because Claude's connector can't send Google credentials; the secret path in
`.mcp_secret` (gitignored, never commit or paste it anywhere public) is the access control.
`deploy_cloud_run.py --url` prints the connector URL, which is added once at claude.ai >
Customize > Connectors > Add custom connector with "No sign in". To rotate the secret, delete
`.mcp_secret`, redeploy and update the connector. Scale-to-zero means the first request after
idle waits a few seconds for a cold start.

## Data

Column-by-column reference for every sheet: [docs/DATA_DICTIONARY.md](docs/DATA_DICTIONARY.md).

Quick orientation — `Golf Stats.xlsx` holds 12 sheets. `Golf Scores` (one row per round) and
`Hole Log` (one row per hole, the basis for strokes gained) are the two that matter most.
`Range Stats` is launch-monitor data keyed by `Club Type`.

## Conventions

- Dates are coerced with `pd.to_datetime(..., errors="coerce")` on load; expect NaT rather
  than exceptions on bad rows.
- The `Golfer` column is the primary filter everywhere. `Tyler` is the subject; `Rich` and
  `Ryan` exist for comparison only.
- `data/derived/` files are build artifacts but **are committed** — they're what the MCP server
  and Power BI consume, and neither runs the notebook. Regenerate and commit together.
- Excel files are binary: git can't diff or merge them. Don't edit one while another process
  has it open, and never resolve a conflict on them by hand.
