"""Log rounds from a parsed scorecard into data/raw/Golf Stats.xlsx.

Input is a JSON file (usually written by Claude after reading a scorecard photo, see
.claude/skills/log-round/SKILL.md):

    {"rounds": [
      {"golfer": "Tyler", "date": "2026-11-08", "course": "Mill Pond", "tees": "White",
       "played_with": "Rich, Ryan",
       "holes": [{"score": 5, "putts": 2, "fairway": "→", "gir": "↓"}, ...]}   # 9 or 18
    ]}

Optional per round: "nine": "back" for a back-nine-only round (default front),
"short_course" for a course that has never been logged in Hole Log before.

Codes match the workbook: fairway 1 (hit) or ← → ↑ ↓ (miss direction), null on par 3s;
gir 1 or ← → ↑ ↓ or NC (no chance).

    python scripts/log_round.py round.json            # dry run: validate + preview only
    python scripts/log_round.py round.json --write    # back up, write through Excel, rerun
                                                      # notebooks/Golf Analytics.ipynb, then
                                                      # refresh the published Power BI model
    python scripts/log_round.py round.json --write --no-notebook --no-powerbi
    python scripts/log_round.py --notebook-only       # notebook + Power BI, no new round
    python scripts/log_round.py --powerbi-only        # just the Power BI refresh
    python scripts/log_round.py --publish             # publish dashboards/ edits, then refresh

Power BI refresh uses the Fabric CLI (`pip install ms-fabric-cli`, then `fab auth login`
once) against the model named POWERBI_MODEL in My workspace, or in the workspace whose id
is in GOLF_PBI_WORKSPACE_ID. The service reads the local files through the on-premises
data gateway (personal mode) on this PC, so the PC must be on.

Why Excel and not openpyxl: the workbook is built on Excel Tables and array formulas, and
Hole Log looks rounds up in fixed ranges ('Golf Log'!$E$2:$V$91). openpyxl would drop
or break those. This script drives Excel itself (pywin32), and inserts the wide-log rows
*inside* their tables so Excel stretches every fixed range to include the new round.
"""

import argparse
import datetime as dt
import json
import os
import shutil
import sys
import warnings
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import paths  # noqa: E402

warnings.filterwarnings("ignore", category=UserWarning, module="openpyxl")

FAIRWAY_CODES = {"1", "←", "→", "↑", "↓"}
GIR_CODES = {"1", "←", "→", "↑", "↓", "NC"}
WIDE_TABLES = [("Golf Log", "GolfLog"), ("Putt Log", "PuttLog"),
               ("Fairway Log", "FairwayLog"), ("GIR Log", "GIRLog")]
HOLE_LOG_COLS = 17  # A:Q
XL_UP = -4162
XL_CALC_MANUAL, XL_CALC_AUTOMATIC = -4135, -4105
NOTEBOOK = paths.ROOT / "notebooks" / "Golf Analytics.ipynb"
NOTEBOOK_TIMEOUT = 900  # seconds per cell
POWERBI_MODEL = "Golf Dashboard 2.0"  # semantic model name after publishing the .pbip
POWERBI_TIMEOUT = 600  # seconds to wait for the service refresh
POWERBI_WORKSPACE = "My workspace.Personal"  # Fabric CLI path of the workspace (--publish)
POWERBI_DIR = paths.ROOT / "dashboards"  # holds <POWERBI_MODEL>.SemanticModel / .Report


class RoundError(ValueError):
    pass


# ── Build the rows ────────────────────────────────────────────────────────────

def load_reference(workbook):
    # Close the file when done: pandas' openpyxl reader otherwise keeps it open, so Excel
    # opens the workbook read-only and silently saves to Documents instead.
    with pd.ExcelFile(workbook) as x:
        return {
            "stats": pd.read_excel(x, "Course Stats"),
            "yards": pd.read_excel(x, "Course Yardages"),
            "scores": pd.read_excel(x, "Golf Scores"),
            "short": (pd.read_excel(x, "Hole Log").dropna(subset=["Course"])
                      .drop_duplicates("Course").set_index("Course")["Short Course"].to_dict()),
        }


def _code(value, allowed, what, hole):
    if value is None or value == "":
        return None
    s = str(value).strip().upper() if str(value).strip().lower() == "nc" else str(value).strip()
    if s in ("1", "1.0"):
        s = "1"
    if s not in allowed:
        raise RoundError(f"hole {hole}: {what} code {value!r} not one of {sorted(allowed)}")
    return 1 if s == "1" else s


def build_round(r, ref):
    """Validate one round and return the values for every sheet, keyed by column header."""
    for key in ("golfer", "date", "course", "tees", "holes"):
        if key not in r:
            raise RoundError(f"missing '{key}'")
    golfer, course, tees = r["golfer"].strip(), r["course"].strip(), r["tees"].strip()
    date = pd.Timestamp(r["date"]).normalize()
    holes = r["holes"]
    if len(holes) not in (9, 18):
        raise RoundError(f"{len(holes)} holes given; need 9 or 18")
    first = 10 if (len(holes) == 9 and r.get("nine", "front") == "back") else 1
    numbers = list(range(first, first + len(holes)))

    stats = ref["stats"][(ref["stats"]["Course"] == course) & (ref["stats"]["Tees"] == tees)]
    yards = ref["yards"][(ref["yards"]["Course"] == course) & (ref["yards"]["Tees"] == tees)]
    if stats.empty or yards.empty:
        known = sorted(ref["stats"]["Course"] + " / " + ref["stats"]["Tees"])
        raise RoundError(f"'{course}' / '{tees}' is not in Course Stats + Course Yardages. "
                         f"Add it in Excel first. Known: {known}")
    stats, yards = stats.iloc[0], yards.iloc[0]

    short = r.get("short_course") or ref["short"].get(course)
    if not short:
        raise RoundError(f"'{course}' has never been logged; give 'short_course' in the JSON")

    s = ref["scores"]
    dup = s[(s["Golfer"] == golfer) & (pd.to_datetime(s["Date"], errors="coerce") == date)
            & (s["Course"] == course)]
    if not dup.empty:
        raise RoundError(f"{golfer} {date:%Y-%m-%d} {course} is already in Golf Scores")

    rows = []
    for n, h in zip(numbers, holes):
        par = int(stats[f"Hole {n}"])
        score, putts = int(h["score"]), int(h["putts"])
        if not 1 <= score <= 15 or not 0 <= putts <= score:
            raise RoundError(f"hole {n}: score {score} / putts {putts} look wrong")
        fw = _code(h.get("fairway"), FAIRWAY_CODES, "fairway", n)
        if par == 3:
            fw = None  # the workbook leaves par 3 fairways blank
        gir = _code(h.get("gir"), GIR_CODES, "gir", n)
        if gir is None:
            raise RoundError(f"hole {n}: gir is required (1, arrow, or NC)")
        rows.append(dict(n=n, par=par, yards=int(yards[f"Hole {n}"]),
                         score=score, putts=putts, fw=fw, gir=gir))

    total = sum(x["score"] for x in rows)
    putts = sum(x["putts"] for x in rows)
    fairways = sum(1 for x in rows if x["fw"] == 1)
    greens = sum(1 for x in rows if x["gir"] == 1)
    diffs = [x["score"] - x["par"] for x in rows]
    front = sum(x["score"] for x in rows if x["n"] <= 9)
    back = sum(x["score"] for x in rows if x["n"] >= 10)
    base = {"Golfer": golfer, "Date": date, "Course": course}
    per_hole = lambda key: {f"Hole {x['n']}": x[key] for x in rows}  # noqa: E731

    out = {
        "summary": dict(golfer=golfer, date=date, course=course, tees=tees, rows=rows,
                        total=total, par=sum(x["par"] for x in rows), putts=putts,
                        fairways=fairways, fw_opps=sum(1 for x in rows if x["par"] != 3),
                        greens=greens),
        "Golf Scores": {
            **base, "Score": total, "Over Par": total - sum(x["par"] for x in rows),
            "Played With": r.get("played_with") or None, "Tees": tees,
            "Yardage": int(stats["Yardage"]) if len(rows) == 18 else sum(x["yards"] for x in rows),
            "Front 9": front or None, "Back 9": back or None,
            "Eagles": sum(d <= -2 for d in diffs), "Birdies": sum(d == -1 for d in diffs),
            "Pars": sum(d == 0 for d in diffs), "Bogeys": sum(d == 1 for d in diffs),
            "Double Bogeys": sum(d >= 2 for d in diffs),
            "Putts": putts, "Fairways": fairways, "Greens": greens,
        },
        # 9-hole rounds have never been posted to Handicap; keep it that way.
        "Handicap": ({**base, "Tees": tees, "Score": total} if len(rows) == 18 else None),
        "Golf Log": {**base, **per_hole("score"), "Putts": putts, "Fairways": fairways, "GIR": greens},
        "Putt Log": {**base, **per_hole("putts"), "Putts2": putts, "Fairways": fairways, "GIR": greens},
        "Fairway Log": {**base, **per_hole("fw")},
        "GIR Log": {**base, **per_hole("gir")},
        "Hole Log": [{**base, "Short Course": short, "Tees": tees, "Score": total,
                      "Holes": f"Hole {x['n']}"} for x in rows],
    }
    return out


def preview(b):
    s = b["summary"]
    print(f"\n{s['golfer']}  {s['date']:%Y-%m-%d}  {s['course']} ({s['tees']})")
    print(f"{'Hole':>4} {'Par':>3} {'Yds':>4} {'Score':>5} {'Putts':>5} {'FW':>3} {'GIR':>3}")
    for x in s["rows"]:
        fw = "" if x["fw"] is None else ("hit" if x["fw"] == 1 else x["fw"])
        gir = "hit" if x["gir"] == 1 else x["gir"]
        print(f"{x['n']:>4} {x['par']:>3} {x['yards']:>4} {x['score']:>5} {x['putts']:>5} {fw:>3} {gir:>3}")
    gs = b["Golf Scores"]
    print(f"Total {s['total']} ({gs['Over Par']:+d})  putts {s['putts']}  "
          f"fairways {s['fairways']}/{s['fw_opps']}  GIR {s['greens']}/{len(s['rows'])}  "
          f"birdies {gs['Birdies']}  pars {gs['Pars']}  bogeys {gs['Bogeys']}  doubles+ {gs['Double Bogeys']}")


# ── Write through Excel ───────────────────────────────────────────────────────

def _excel_value(v):
    if isinstance(v, (pd.Timestamp, dt.datetime, dt.date)):
        return (pd.Timestamp(v).normalize() - pd.Timestamp("1899-12-30")).days  # serial date
    return v


def _headers(ws, row, first_col, ncols):
    return {ws.Cells(row, first_col + i).Value: first_col + i for i in range(ncols)}


def _fill(ws, row, headers, values, sheet):
    """Overwrite the typed cells of `row`; formula cells (already copied in) are kept."""
    unknown = set(values) - set(headers)
    if unknown:
        raise RoundError(f"{sheet}: no column for {sorted(unknown)}")
    for header, col in headers.items():
        cell = ws.Cells(row, col)
        if header in values:
            cell.Value = _excel_value(values[header])
        elif not cell.HasFormula:
            cell.Value = None


def _step(msg):
    print(f"  [{dt.datetime.now():%H:%M:%S}] {msg}", flush=True)


def write_rounds(workbook, built, show=False):
    import win32com.client  # pywin32; Windows + Excel only

    lock = workbook.with_name("~$" + workbook.name)
    if lock.exists():
        raise RoundError(f"{workbook.name} is open in Excel. Close it and rerun.")

    paths.BACKUPS.mkdir(parents=True, exist_ok=True)
    backup = paths.BACKUPS / f"{workbook.stem} {dt.datetime.now():%Y%m%d-%H%M%S}{workbook.suffix}"
    shutil.copy2(workbook, backup)
    print(f"\nBackup: {backup}")
    before = workbook.stat().st_mtime_ns

    excel =win32com.client.DispatchEx("Excel.Application")
    excel.Visible = show
    excel.DisplayAlerts = False
    excel.AskToUpdateLinks = False
    wb = None
    try:
        _step("opening workbook in Excel")
        wb = excel.Workbooks.Open(str(workbook), UpdateLinks=0)
        if wb.ReadOnly:
            # Saving now would write a copy to Excel's default folder, not this file.
            raise RoundError(f"Excel opened {workbook.name} read-only (another program has it "
                             "open, or OneDrive is syncing it). Nothing was written; try again.")
        # Every cell write would otherwise recalculate ~10k array formulas (~20 s/round).
        excel.ScreenUpdating = False
        excel.Calculation = XL_CALC_MANUAL
        for b in built:
            _step(f"writing {b['summary']['golfer']}")
            # 1. Wide logs: insert above the table's last row so every fixed range that ends
            #    at the last row ($91) stretches, then shift the old last round down into
            #    the new row's place so the new round still ends up last.
            for sheet, table in WIDE_TABLES:
                ws = wb.Worksheets(sheet)
                lo = ws.ListObjects(table)
                n = lo.ListRows.Count
                lo.ListRows.Add(n)
                lo.ListRows(n + 1).Range.Copy(lo.ListRows(n).Range)
                head = lo.HeaderRowRange
                headers = _headers(ws, head.Row, head.Column, head.Columns.Count)
                _fill(ws, lo.ListRows(n + 1).Range.Row, headers, b[sheet], sheet)

            # 2. Golf Scores / Handicap: append; copy the previous row so formulas and
            #    formats come along, then overwrite the typed cells.
            for sheet, table in (("Golf Scores", "Table7"), ("Handicap", "Table8")):
                if b[sheet] is None:
                    continue
                ws = wb.Worksheets(sheet)
                lo = ws.ListObjects(table)
                lo.ListRows.Add()
                n = lo.ListRows.Count
                lo.ListRows(n - 1).Range.Copy(lo.ListRows(n).Range)
                head = lo.HeaderRowRange
                headers = _headers(ws, head.Row, head.Column, head.Columns.Count)
                _fill(ws, lo.ListRows(n).Range.Row, headers, b[sheet], sheet)

            # 3. Hole Log (plain range): copy the last row down once per hole. Its fixed
            #    ranges into the wide logs were stretched in step 1.
            ws = wb.Worksheets("Hole Log")
            headers = _headers(ws, 1, 1, HOLE_LOG_COLS)
            last = ws.Cells(ws.Rows.Count, 1).End(XL_UP).Row
            src = ws.Range(ws.Cells(last, 1), ws.Cells(last, HOLE_LOG_COLS))
            for i, values in enumerate(b["Hole Log"], start=1):
                r = last + i
                src.Copy(ws.Range(ws.Cells(r, 1), ws.Cells(r, HOLE_LOG_COLS)))
                _fill(ws, r, headers, values, "Hole Log")

        _step("recalculating")
        excel.Calculation = XL_CALC_AUTOMATIC  # saved with the file; keep it automatic
        excel.CalculateFull()
        _step("saving")
        wb.Save()
        saved_to = wb.FullName
        wb.Close(SaveChanges=False)
        wb = None
        if workbook.stat().st_mtime_ns == before:
            raise RoundError(f"Excel reported a save, but {workbook} did not change "
                             f"(Excel saved to: {saved_to}). The original is untouched and "
                             "matches the backup.")
        _step("saved")
    finally:
        if wb is not None:  # failed midway: discard every change, the file stays as it was
            try:
                wb.Close(SaveChanges=False)
            except Exception:
                pass
        try:
            excel.Quit()
        except Exception:
            pass
    return backup


def verify(workbook, built):
    """Re-read the saved file and check Excel's lookups found every new hole."""
    with pd.ExcelFile(workbook) as x:
        hl = pd.read_excel(x, "Hole Log")
        hc = pd.read_excel(x, "Handicap")
    problems = []
    for b in built:
        s = b["summary"]
        got = hl[(hl["Golfer"] == s["golfer"]) & (pd.to_datetime(hl["Date"]) == s["date"])
                 & (hl["Course"] == s["course"])].set_index("Hole")
        for x_ in s["rows"]:
            if x_["n"] not in got.index:
                problems.append(f"Hole Log missing hole {x_['n']}")
                continue
            g = got.loc[x_["n"]]
            for col, want in (("Par", x_["par"]), ("Hole Score", x_["score"]), ("Putts", x_["putts"])):
                if pd.isna(g[col]) or int(g[col]) != want:
                    problems.append(f"{s['golfer']} hole {x_['n']} {col}: got {g[col]!r}, want {want}")
        if b["Handicap"] is not None:
            h = hc[(hc["Golfer"] == s["golfer"]) & (pd.to_datetime(hc["Date"]) == s["date"])]
            if h.empty or pd.isna(h["Differential"]).all():
                problems.append(f"{s['golfer']}: Handicap differential did not calculate")
            else:
                print(f"{s['golfer']}: handicap differential {h['Differential'].iloc[-1]:.1f}")
    return problems


def run_notebook(path=NOTEBOOK):
    """Run the analytics notebook top to bottom and save it in place, like Run All."""
    import nbformat
    from nbclient import NotebookClient
    from nbclient.exceptions import CellExecutionError

    print(f"\nRunning {path.name} (rebuilds data/derived/) ...", flush=True)
    nb = nbformat.read(path, as_version=4)
    client = NotebookClient(nb, timeout=NOTEBOOK_TIMEOUT, kernel_name="python3",
                            resources={"metadata": {"path": str(path.parent)}})
    start = dt.datetime.now()
    try:
        client.execute()
    except CellExecutionError as e:
        nbformat.write(nb, path)  # keep outputs up to the failing cell, as Jupyter would
        raise RoundError(f"Notebook failed (outputs saved up to the failing cell):\n{e}")
    nbformat.write(nb, path)
    print(f"Notebook done in {(dt.datetime.now() - start).seconds}s; data/derived/ is up to date.")


# ── Power BI service refresh (Fabric CLI) ─────────────────────────────────────

def _fab(*args):
    """Run `fab api -A powerbi ...` and return (status_code, body). Raises RoundError."""
    import subprocess
    exe = shutil.which("fab") or str(Path(sys.executable).parent / "Scripts" / "fab.exe")
    if not Path(exe).exists() and not shutil.which("fab"):
        raise RoundError("Fabric CLI not found; install it with: python -m pip install ms-fabric-cli")
    cmd = [exe, "api", "-A", "powerbi", *args, "--show_headers"]
    out = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                         errors="replace", timeout=120)
    text = (out.stdout or "") + (out.stderr or "")
    start = text.find("{")
    try:
        resp = json.loads(text[start:]) if start >= 0 else None
    except json.JSONDecodeError:
        resp = None
    if not isinstance(resp, dict) or "status_code" not in resp:
        if "login" in text.lower() or "auth" in text.lower():
            raise RoundError("Fabric CLI is not signed in. Run `fab auth login` (interactive, "
                             "Stevens account) once, then rerun with --powerbi-only.")
        raise RoundError(f"Unexpected Fabric CLI output:\n{text.strip()[:800]}")
    body = resp.get("text")
    if isinstance(body, str):
        try:
            body = json.loads(body)
        except json.JSONDecodeError:
            pass
    return int(resp["status_code"]), body


def refresh_powerbi(model_name=POWERBI_MODEL, timeout_s=POWERBI_TIMEOUT):
    """Refresh the published semantic model and wait for the result."""
    import time
    ws = os.environ.get("GOLF_PBI_WORKSPACE_ID")  # unset = My workspace
    base = f"groups/{ws}/datasets" if ws else "datasets"
    print(f"\nRefreshing Power BI model '{model_name}' ...", flush=True)

    code, body = _fab(base)
    if code != 200:
        raise RoundError(f"Listing semantic models failed (HTTP {code}): {body}")
    matches = [d for d in body.get("value", []) if d.get("name") == model_name]
    if not matches:
        names = ", ".join(d.get("name", "?") for d in body.get("value", [])) or "none"
        raise RoundError(f"No semantic model named '{model_name}' in "
                         f"{'that workspace' if ws else 'My workspace'} (found: {names}). "
                         "Publish dashboards/Golf Dashboard 2.0.pbip first.")
    ds = f"{base}/{matches[0]['id']}"

    code, body = _fab("-X", "post", f"{ds}/refreshes", "-i", '{"notifyOption":"NoNotification"}')
    if code != 202:
        raise RoundError(f"Refresh request was refused (HTTP {code}): {body}")

    deadline = time.time() + timeout_s
    while time.time() < deadline:
        time.sleep(10)
        code, body = _fab(f"{ds}/refreshes?$top=1")
        latest = (body or {}).get("value", [{}])[0] if code == 200 else {}
        status = latest.get("extendedStatus") or latest.get("status") or "Unknown"
        _step(f"Power BI refresh: {status}")
        if status == "Completed":
            print("Power BI online is up to date.")
            return
        if status in ("Failed", "Cancelled", "Disabled", "TimedOut"):
            err = str(latest.get("serviceExceptionJson") or latest)
            settings = f"https://app.powerbi.com/groups/me/settings/datasets/{matches[0]['id']}"
            hint = ""
            if "CredentialsNotSpecified" in err:
                hint = (f"\nA data source has no credentials (usually a file the model just started "
                        f"reading). Open {settings} > Data source credentials, Edit credentials on "
                        "the flagged file: Windows, PC login, privacy Organizational.")
            elif "PrivacyError" in err or "privacy levels" in err:
                hint = (f"\nTwo files have privacy levels that can't be combined. Open {settings} > "
                        "Data source credentials and set every file to Organizational.")
            raise RoundError(f"Power BI refresh {status.lower()}: {err}{hint}")
    raise RoundError(f"Power BI refresh still running after {timeout_s}s; check app.powerbi.com.")


def _fab_cli(*args, timeout=600):
    """Run a plain `fab ...` command; return its output or raise RoundError."""
    import subprocess
    exe = shutil.which("fab") or str(Path(sys.executable).parent / "Scripts" / "fab.exe")
    out = subprocess.run([exe, *args], capture_output=True, text=True, encoding="utf-8",
                         errors="replace", timeout=timeout)
    text = ((out.stdout or "") + (out.stderr or "")).strip()
    if out.returncode or text.startswith("["):  # fab prints errors as "[Code] message"
        raise RoundError(f"`fab {' '.join(args[:2])}` failed:\n{text[:800]}")
    return text


def publish_powerbi(name=POWERBI_MODEL):
    """Publish dashboards/<name>.SemanticModel and .Report to the service, in place.

    Backs up the online versions first. The local report finds its model by folder path
    (byPath), which the service rejects, so the report is published from a temp copy whose
    definition.pbir points at the published model's id instead. Repo files are not changed.
    """
    import subprocess
    import tempfile
    model_src = POWERBI_DIR / f"{name}.SemanticModel"
    report_src = POWERBI_DIR / f"{name}.Report"
    for p in (model_src, report_src):
        if not p.is_dir():
            raise RoundError(f"{p} not found")
    tasks = subprocess.run(["tasklist"], capture_output=True, text=True, errors="replace").stdout
    if "PBIDesktop.exe" in tasks:
        print("NOTE: Power BI Desktop is open. Unsaved edits there are NOT published; save first.")

    ws = POWERBI_WORKSPACE
    print(f"\nPublishing '{name}' to {ws} ...", flush=True)
    online = _fab_cli("ls", ws)
    backup = paths.BACKUPS / "powerbi" / dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    backup.mkdir(parents=True, exist_ok=True)
    for kind in ("SemanticModel", "Report"):
        if f"{name}.{kind}" in online:
            _fab_cli("export", f"{ws}/{name}.{kind}", "-o", str(backup), "-f")
    _step(f"backed up the online versions to {backup}")

    skip = shutil.ignore_patterns(".pbi")  # local cache / user settings, not part of the item
    with tempfile.TemporaryDirectory() as tmp:
        model_tmp = Path(tmp) / model_src.name
        shutil.copytree(model_src, model_tmp, ignore=skip)
        _fab_cli("import", f"{ws}/{model_src.name}", "-i", str(model_tmp), "-f")
        _step("semantic model published")

        code, body = _fab("datasets")
        ids = [d["id"] for d in (body or {}).get("value", []) if d.get("name") == name]
        if code != 200 or not ids:
            raise RoundError(f"Published the model but can't find its id (HTTP {code})")
        report_tmp = Path(tmp) / report_src.name
        shutil.copytree(report_src, report_tmp, ignore=skip)
        pbir = report_tmp / "definition.pbir"
        spec = json.loads(pbir.read_text(encoding="utf-8"))
        spec["datasetReference"] = {"byConnection": {"connectionString": f"semanticmodelid={ids[0]}"}}
        pbir.write_text(json.dumps(spec, indent=2), encoding="utf-8")
        _fab_cli("import", f"{ws}/{report_src.name}", "-i", str(report_tmp), "-f")
        _step("report published")
    print("Published. (A new data file in the model needs its credentials set once online.)")


def _finish(args, after_rounds):
    """Notebook, then Power BI, honouring the --no-* flags. Exits non-zero on failure."""
    saved = "The rounds ARE saved in the workbook. " if after_rounds else ""
    if not args.no_notebook:
        try:
            run_notebook()
        except RoundError as e:
            sys.exit(f"{e}\n{saved}Fix the notebook and rerun with --notebook-only.")
        # Course-map strategy for Power BI's On Course Tool reads the new hole log
        # (miss pattern, latest tees) and golf_recommendations.xlsx, so rebuild it next.
        import subprocess
        strat = subprocess.run([sys.executable, "-X", "utf8", str(paths.ROOT / "scripts" / "export_course_strategy.py")],
                               capture_output=True, text=True, encoding="utf-8", errors="replace")
        print((strat.stdout or strat.stderr).strip().splitlines()[-1] if (strat.stdout or strat.stderr) else "",
              flush=True)
        if strat.returncode:
            print("WARNING: export_course_strategy.py failed; the On Course Tool strategy is stale.")
    if not args.no_powerbi:
        try:
            refresh_powerbi()
        except RoundError as e:
            sys.exit(f"{e}\n{saved}Workbook and data/derived/ are up to date; only the "
                     "online dashboard is behind. Rerun with --powerbi-only.")
    # The Cloud Run connector (Claude mobile) has the data baked in: redeploy once it exists.
    if not args.no_notebook and not args.no_cloud and (paths.ROOT / ".mcp_secret").exists():
        import subprocess
        print("\nRedeploying the golf MCP server to Cloud Run ...", flush=True)
        dep = subprocess.run([sys.executable, "-X", "utf8", str(paths.ROOT / "scripts" / "deploy_cloud_run.py")])
        if dep.returncode:
            print("WARNING: Cloud Run deploy failed; Claude mobile still has the old data. "
                  "Rerun scripts/deploy_cloud_run.py.")
    if args.no_notebook:
        print("Next: run notebooks/Golf Analytics.ipynb, then restart the MCP server.")
    else:
        print("Next: restart the MCP server.")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("round_json", type=Path, nargs="?")
    ap.add_argument("--write", action="store_true", help="write to the workbook (default: dry run)")
    ap.add_argument("--no-notebook", action="store_true",
                    help="after --write, don't rerun notebooks/Golf Analytics.ipynb")
    ap.add_argument("--no-powerbi", action="store_true",
                    help="don't refresh the published Power BI model")
    ap.add_argument("--no-cloud", action="store_true",
                    help="don't redeploy the Cloud Run MCP server (Claude mobile connector)")
    ap.add_argument("--notebook-only", action="store_true",
                    help="rerun the notebook, then refresh Power BI; no round JSON needed")
    ap.add_argument("--powerbi-only", action="store_true",
                    help="only refresh the published Power BI model")
    ap.add_argument("--publish", action="store_true",
                    help="publish dashboards/ (model + report) to Power BI, then refresh it")
    ap.add_argument("--workbook", type=Path, default=paths.GOLF_STATS)
    ap.add_argument("--show", action="store_true", help="make Excel visible (debugging)")
    args = ap.parse_args()

    if args.publish:
        try:
            publish_powerbi()
            if not args.no_powerbi:
                refresh_powerbi()
        except RoundError as e:
            sys.exit(str(e))
        return
    if args.powerbi_only:
        try:
            refresh_powerbi()
        except RoundError as e:
            sys.exit(str(e))
        return
    if args.notebook_only:
        _finish(args, after_rounds=False)
        return
    if args.round_json is None:
        ap.error("round_json is required (or pass --notebook-only / --powerbi-only)")

    data = json.loads(args.round_json.read_text(encoding="utf-8"))
    ref = load_reference(args.workbook)
    built = []
    for i, r in enumerate(data["rounds"], start=1):
        try:
            built.append(build_round(r, ref))
        except RoundError as e:
            sys.exit(f"Round {i} ({r.get('golfer', '?')}): {e}")
    for b in built:
        preview(b)

    if not args.write:
        print("\nDry run. Nothing written. Rerun with --write to save.")
        return
    try:
        write_rounds(args.workbook.resolve(), built, show=args.show)
    except RoundError as e:
        sys.exit(str(e))
    problems = verify(args.workbook, built)
    if problems:
        print("\nVERIFY FAILED (restore from the backup above if needed):")
        print("\n".join("  " + p for p in problems))
        sys.exit(1)
    print(f"\nWrote {len(built)} round(s); Excel's lookups found every hole.")
    _finish(args, after_rounds=True)


if __name__ == "__main__":
    main()
