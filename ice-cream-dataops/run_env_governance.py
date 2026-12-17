#!/usr/bin/env python3
"""One-command environment governance report for a CDF project (read-only).

Drop this file (together with cdf_env_compare.py, in the same folder) into a project
and run it from anywhere:

    python run_env_governance.py --project-root "C:\\path\\to\\project"

With no configuration it:
  1. finds the environments: each sub-folder of the project root that holds Toolkit
     files (toolkit_env.yaml or <resource>.yaml), e.g. dev/, test/, prod/;
  2. finds the source: the project's Git repository (committed files at the current
     branch) if the folder is inside one, otherwise the folder itself (working tree);
  3. compares every pair of environments and writes all outputs into one batch folder.

To override any of this, put an env_governance.yaml in the project root (same format as
project.example.yaml). Nothing is written to CDF or Git.

Outputs (governance_reports/batch_<timestamp>/):
  run_info.json                 discovery result, environments, commit SHAs, notes
  summary_all_pairs.csv / .xlsx one row per environment pair
  summary.html                  readable overview of all pairs
  <pair run folders>/          per pair: comparison.json, differences.csv,
                                readiness.csv, comparison.xlsx (side-by-side code diffs)
Audit trail: logs/env_governance_audit.jsonl (one line per pair run).
"""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))

import cdf_env_compare as tool  # noqa: E402
from cdf_env_compare import ToolError  # noqa: E402

CONFIG_NAME = "env_governance.yaml"
EXCLUDED_DIRS = {"reports", "governance_reports", "reports_demo", "logs", "tests", "docs",
                 "reusable", "venv", ".venv", "node_modules", "__pycache__", "frontend"}
RESOURCE_FILES = {f"{t}.{ext}" for t in tool.DEFAULT_RESOURCE_TYPES for ext in ("yaml", "yml")}
RESOURCE_FILES |= {"toolkit_env.yaml", "toolkit_env.yml"}


def _git(root: Path, *args: str) -> str | None:
    try:
        proc = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, timeout=60)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    return proc.stdout.strip() if proc.returncode == 0 else None


def discover_environments(root: Path) -> tuple[list[str], list[str]]:
    """Return (environment folder names, notes). An environment folder holds Toolkit files."""
    keys, notes = [], []
    for d in sorted(root.iterdir()):
        if not d.is_dir() or d.name.startswith(".") or d.name.lower() in EXCLUDED_DIRS:
            continue
        if not any(f.is_file() and f.name in RESOURCE_FILES for f in d.iterdir()):
            continue
        key = d.name.lower()
        if not tool.ENV_KEY_RE.fullmatch(key):
            notes.append(f"folder '{d.name}' skipped: use a name with a-z, 0-9, _ or - (or set env_governance.yaml)")
            continue
        keys.append(key)
        if key != d.name:
            notes.append(f"folder '{d.name}' is used as environment '{key}'")
    return keys, notes


def detect_source(root: Path, notes: list[str]) -> tuple[dict, str]:
    """Git repository (committed files at the current branch) if available, else the folder itself."""
    toplevel = _git(root, "rev-parse", "--show-toplevel")
    branch = _git(root, "rev-parse", "--abbrev-ref", "HEAD")
    if toplevel and branch and branch != "HEAD" and _git(root, "rev-parse", "--verify", "HEAD"):
        top = Path(toplevel).resolve()
        rel = root.resolve().relative_to(top).as_posix() if root.resolve() != top else ""
        if _git(root, "status", "--porcelain", "--", "."):
            notes.append("uncommitted changes exist; they are NOT part of this report (only commits are read)")
        source = {"type": "git", "repo": str(top), "ref": branch, "config_root": rel,
                  "cache_dir": str(root / ".cache" / "cdf_env_compare")}
        return source, f"git: {top} @ {branch}"
    notes.append("project is not a committed Git repository; the working tree was read")
    return {"type": "local", "path": str(root)}, f"working tree: {root}"


def default_output(root: Path) -> dict:
    return {"dir": str(root / "governance_reports"),
            "audit_log": str(root / "logs" / "env_governance_audit.jsonl")}


TOOLKIT_CONFIG_RE = re.compile(r"^config\.([a-z0-9_-]+)\.yaml$")


def discover_toolkit(root: Path) -> tuple[Path, list[str]] | None:
    """Cognite Toolkit layout: config.<env>.yaml files next to a modules/ folder.

    Looks in the project folder and one level below it (e.g. <repo>/ice-cream-dataops/).
    Returns (folder holding the config files, environment keys) or None.
    """
    candidates = [root] + [d for d in sorted(root.iterdir()) if d.is_dir() and not d.name.startswith(".")]
    best: tuple[Path, list[str]] | None = None
    for folder in candidates:
        keys = sorted(m.group(1) for f in folder.iterdir()
                      if f.is_file() and (m := TOOLKIT_CONFIG_RE.match(f.name)))
        if len(keys) >= 2 and (best is None or len(keys) > len(best[1])):
            best = (folder, keys)
    return best


def find_cdf_toml_dir(folder: Path, source: dict) -> Path | None:
    """The folder holding cdf.toml: the project folder, or an ancestor up to the Git root."""
    top = Path(source["repo"]) if source.get("type") == "git" else folder
    cur, top = folder.resolve(), top.resolve()
    while True:
        if (cur / "cdf.toml").exists():
            return cur
        if cur == top or cur.parent == cur:
            return None
        cur = cur.parent


def build_toolkit_mapping(folder: Path, keys: list[str]) -> tuple[dict, dict]:
    notes: list[str] = []
    source, label = detect_source(folder, notes)
    cdf_dir = find_cdf_toml_dir(folder, source)
    top = Path(source["repo"]).resolve() if source.get("type") == "git" else folder.resolve()
    native_root = cdf_dir.relative_to(top).as_posix() if cdf_dir and cdf_dir != top else ""
    if cdf_dir is None:
        notes.append("no cdf.toml found: the Toolkit dry run is disabled")
    elif not shutil.which("cdf"):
        notes.append("Toolkit CLI 'cdf' not on PATH: the dry run is disabled (pip install cognite-toolkit==<version>)")
    mapping = {
        "project": {"name": folder.name},
        "layout": "toolkit",
        "source": source,
        "environments": [{"key": k, "folder": k} for k in keys],
        "output": default_output(folder),
        "native_validation": {"enabled": bool(shutil.which("cdf") and cdf_dir), "root": native_root},
    }
    info = {"discovery": "automatic (Cognite Toolkit layout)", "toolkit_folder": str(folder),
            "environments": keys, "source": label, "notes": notes}
    return mapping, info


def build_mapping(root: Path) -> tuple[dict, dict]:
    """Automatic configuration. Returns (config mapping, discovery info)."""
    found = discover_toolkit(root)
    if found:
        folder, keys = found
        mapping, info = build_toolkit_mapping(folder, keys)
        mapping["output"] = default_output(root)  # reports always go to the folder the script is in
        return mapping, info
    keys, notes = discover_environments(root)
    if len(keys) < 2:
        raise ToolError(
            f"Found {len(keys)} environment folder(s) in {root}; need at least 2 (for example dev/ and prod/, "
            f"each with Toolkit yaml files). Otherwise add an {CONFIG_NAME}.", 1)
    source, label = detect_source(root, notes)
    has_toolkit = (root / "cdf.toml").exists() or bool(source.get("config_root"))
    mapping = {
        "project": {"name": root.name},
        "source": source,
        "environments": [{"key": k, "folder": k} for k in keys],
        "output": default_output(root),
        "native_validation": {"enabled": bool(shutil.which("cdf") and has_toolkit)},
    }
    info = {"discovery": "automatic", "environment_folders": keys, "source": label, "notes": notes}
    return mapping, info


def load_mapping(root: Path) -> tuple[dict, dict]:
    path = root / CONFIG_NAME
    if not path.exists():
        return build_mapping(root)
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise ToolError(f"Cannot parse {CONFIG_NAME}: {type(exc).__name__}", 1) from exc
    if not isinstance(data, dict):
        raise ToolError(f"{CONFIG_NAME} must be a mapping", 1)
    notes: list[str] = []
    info = {"discovery": f"from {CONFIG_NAME}", "notes": notes}
    # Anything not set in the file falls back to automatic detection.
    if "source" not in data:
        data["source"], info["source"] = detect_source(root, notes)
    else:
        info["source"] = str(data["source"].get("repo") or data["source"].get("path") or "")
    data.setdefault("output", {})
    for k, v in default_output(root).items():
        data["output"].setdefault(k, v)
    data.setdefault("native_validation", {"enabled": bool(shutil.which("cdf"))})
    data.setdefault("project", {"name": root.name})
    return data, info


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def write_summaries(batch: Path, rows: list[dict], info: dict) -> list[Path]:
    written: list[Path] = []
    cols = ["source", "target", "status", "differences", "expected", "unexpected", "unclassified",
            "critical_differences", "critical_readiness", "warning_differences", "native_validation",
            "source_ref", "target_ref", "run_folder", "error"]

    csv_path = batch / "summary_all_pairs.csv"
    import csv
    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({k: "" if r.get(k) is None else r.get(k) for k in cols})
    written.append(csv_path)

    (batch / "run_info.json").write_text(json.dumps(info, indent=2, default=str), encoding="utf-8")
    written.append(batch / "run_info.json")

    head = "".join(f"<th>{html.escape(c)}</th>" for c in cols)
    body = "".join("<tr>" + "".join(f"<td>{html.escape(str(r.get(c) if r.get(c) is not None else ''))}</td>"
                                    for c in cols) + "</tr>" for r in rows)
    notes = "".join(f"<li>{html.escape(n)}</li>" for n in info.get("notes", []))
    page = (f"<!doctype html><meta charset='utf-8'><title>Environment governance report</title>"
            f"<style>body{{font-family:Segoe UI,Arial,sans-serif;margin:24px}}table{{border-collapse:collapse}}"
            f"td,th{{border:1px solid #bbb;padding:4px 8px;font-size:13px}}th{{background:#eee}}</style>"
            f"<h1>Environment governance report</h1><p>Generated {_utc()} | {html.escape(info.get('source', ''))}</p>"
            f"<p>Read-only: no CDF or Git changes. Findings are informational; nothing is blocked.</p>"
            f"<ul>{notes}</ul><table><tr>{head}</tr>{body}</table>")
    html_path = batch / "summary.html"
    html_path.write_text(page, encoding="utf-8")
    written.append(html_path)

    try:
        import openpyxl
    except ImportError:
        return written
    wb = openpyxl.Workbook()
    wb.remove(wb.active)  # drop the default blank sheet; _sheet() creates "Summary" with the data
    tool._sheet(wb, "Summary", cols, rows)
    tool._sheet(wb, "Run info", ["key", "value"],
                [{"key": k, "value": json.dumps(v, default=str)} for k, v in info.items()])
    xlsx = batch / "summary_all_pairs.xlsx"
    wb.save(xlsx)
    written.append(xlsx)
    return written


SEVERITY_RANK = {"critical": 0, "warning": 1, "info": 2}


def _is_issue(item: dict) -> bool:
    """Anything that needs a look: critical/warning, or a difference nobody can explain."""
    if item.get("severity") in ("critical", "warning"):
        return True
    return item.get("classification") in ("unexpected", "unclassified")


def collect_issues(diffs: list[dict], ready: list[dict]) -> list[dict]:
    """Everything needing a look, most severe first."""
    issues = []
    for d in diffs:
        if _is_issue(d):
            issues.append({"pair": d["pair"], "kind": "Difference", "severity": d.get("severity"),
                           "category": d.get("category"), "classification": d.get("classification"),
                           "environment": f"{d.get('source_env')} / {d.get('target_env')}",
                           "resource_type": d.get("resource_type"), "resource_id": d.get("resource_id"),
                           "path": d.get("path"), "source_value": d.get("source_value"),
                           "target_value": d.get("target_value"), "message": d.get("basis")})
    for r in ready:
        if r.get("severity") in ("critical", "warning"):
            issues.append({"pair": r["pair"], "kind": "Readiness", "severity": r.get("severity"),
                           "category": r.get("category"), "classification": "",
                           "environment": r.get("environment"), "resource_type": r.get("resource_type"),
                           "resource_id": r.get("resource_id"), "path": "", "source_value": "",
                           "target_value": "", "message": r.get("message")})
    issues.sort(key=lambda i: (SEVERITY_RANK.get(i["severity"], 9), i["pair"], i["category"] or ""))
    return issues


def write_step_summary(path: str, batch: Path, rows: list[dict], diffs: list[dict], ready: list[dict],
                       native: dict, info: dict) -> None:
    """Markdown for the CI run page (GITHUB_STEP_SUMMARY). Report only: never changes the result."""
    def cell(text) -> str:
        return str(text if text is not None else "").replace("|", "\\|").replace("\n", " ")[:300]

    lines = ["## Environment governance report", "",
             f"Batch: `{batch.name}`. Findings are for review; this job does not block anything.", "",
             "### Toolkit dry run per environment", "",
             "| Environment | Native build | Critical | Warning |", "|---|---|---|---|"]
    for key in info.get("environments", []):
        env_ready = [r for r in ready if r.get("environment") == key]
        lines.append(f"| {cell(key)} | {cell(native.get(key, {}).get('status', 'not_run'))} | "
                     f"{sum(1 for r in env_ready if r.get('severity') == 'critical')} | "
                     f"{sum(1 for r in env_ready if r.get('severity') == 'warning')} |")
    lines += ["", "### Environment pairs", "",
              "| Pair | Differences | Expected | Unexpected | Unclassified | Critical | Warning |",
              "|---|---|---|---|---|---|---|"]
    for r in rows:
        lines.append(f"| {cell(r.get('source'))} → {cell(r.get('target'))} | {cell(r.get('differences'))} | "
                     f"{cell(r.get('expected'))} | {cell(r.get('unexpected'))} | {cell(r.get('unclassified'))} | "
                     f"{cell(r.get('critical_differences'))} | {cell(r.get('warning_differences'))} |")
    issues = collect_issues(diffs, ready)
    lines += ["", f"### Issues to review ({len(issues)} total, top 25 shown)", ""]
    if issues:
        lines += ["| Severity | Pair | Category | Detail |", "|---|---|---|---|"]
        for i in issues[:25]:
            lines.append(f"| {cell(i['severity'])} | {cell(i['pair'])} | {cell(i['category'])} | "
                         f"{cell(i['message'] or i['resource_id'])} |")
    else:
        lines.append("No issues found.")
    with open(path, "a", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


def write_consolidated(batch: Path, rows: list[dict], diffs: list[dict], ready: list[dict],
                       native: dict, env_meta: dict, info: dict) -> Path:
    """One Excel workbook for the whole run: every environment pair, every issue, in one place."""
    try:
        import openpyxl
        from openpyxl.styles import Alignment, Font, PatternFill
    except ImportError:
        print("openpyxl not installed: skipping governance_report.xlsx (pip install openpyxl)")
        return None

    header_fill = PatternFill("solid", fgColor="1F4E78")
    header_font = Font(bold=True, color="FFFFFF")
    sev_fill = {"critical": PatternFill("solid", fgColor="F8CBAD"),
                "warning": PatternFill("solid", fgColor="FFE699"),
                "info": PatternFill("solid", fgColor="EDEDED")}

    def sheet(wb, title, columns, data, sev_col=None):
        ws = wb.create_sheet(title)
        ws.append(columns)
        for c in ws[1]:
            c.fill, c.font = header_fill, header_font
        for item in data:
            ws.append([tool._cell(item.get(c)) if isinstance(item, dict) else item[i]
                       for i, c in enumerate(columns)])
        for row in ws.iter_rows(min_row=2):
            for c in row:
                c.alignment = Alignment(wrap_text=True, vertical="top")
            if sev_col is not None and row[sev_col].value in sev_fill:
                row[sev_col].fill = sev_fill[row[sev_col].value]
        ws.freeze_panes = "A2"
        if data:
            ws.auto_filter.ref = ws.dimensions
        for i, c in enumerate(columns, start=1):
            ws.column_dimensions[openpyxl.utils.get_column_letter(i)].width = min(
                60, max(14, len(c) + 4))
        return ws

    wb = openpyxl.Workbook()
    ov = wb.active
    ov.title = "Overview"
    ov.append(["Environment governance report"])
    ov["A1"].font = Font(bold=True, size=14)
    ov.append(["Source", info.get("source", "")])
    ov.append(["Environments", ", ".join(info.get("environments", []))])
    ov.append(["Pairs compared", len(rows)])
    ov.append(["Batch folder", str(batch)])
    ov.append(["Started (UTC)", info.get("started_utc", "")])
    ov.append(["Finished (UTC)", info.get("finished_utc", "")])
    ov.append([])
    ov.append(["Environment", "Reference", "Commit", "Native Toolkit build", "Critical", "Warning"])
    for c in ov[ov.max_row]:
        c.fill, c.font = header_fill, header_font
    for key in info.get("environments", []):
        meta = env_meta.get(key, {})
        nat = native.get(key, {})
        env_ready = [r for r in ready if r.get("environment") == key]
        ov.append([key, meta.get("label", ""), (meta.get("sha") or "")[:10],
                   nat.get("status", "not_run"),
                   sum(1 for r in env_ready if r.get("severity") == "critical"),
                   sum(1 for r in env_ready if r.get("severity") == "warning")])
    ov.append([])
    ov.append(["Source", "Target", "Status", "Differences", "Expected", "Unexpected",
               "Unclassified", "Critical", "Warning"])
    for c in ov[ov.max_row]:
        c.fill, c.font = header_fill, header_font
    for r in rows:
        ov.append([r.get("source"), r.get("target"), r.get("status"), r.get("differences"),
                   r.get("expected"), r.get("unexpected"), r.get("unclassified"),
                   r.get("critical_differences"), r.get("warning_differences")])
    ov.append([])
    for line in [
        "Read-only: no CDF or Git changes. Nothing is blocked; findings are for review.",
        "Severity: critical = must fix before deploying; warning = review; info = expected or context.",
        "Classification: expected = explained by config or an override; unexpected = other environments "
        "agree with one side; unclassified = no basis found (a person must decide).",
        "Not verified in this run: live CDF resources and permissions (only Toolkit files are read). "
        "See the Readiness sheet for the list.",
    ]:
        ov.append([line])
    ov.column_dimensions["A"].width = 26
    for col in "BCDEFGHI":
        ov.column_dimensions[col].width = 22

    issues = collect_issues(diffs, ready)
    issue_cols = ["severity", "pair", "kind", "category", "classification", "environment",
                  "resource_type", "resource_id", "path", "source_value", "target_value", "message"]
    sheet(wb, "Issues", issue_cols, issues, sev_col=0)

    diff_cols = ["pair", "severity", "classification", "category", "source_env", "target_env",
                 "resource_type", "resource_id", "path", "change", "source_value", "target_value", "basis"]
    sheet(wb, "All differences", diff_cols, diffs, sev_col=1)

    ready_cols = ["pair", "severity", "category", "environment", "resource_type", "resource_id", "message"]
    sheet(wb, "Readiness", ready_cols, ready, sev_col=1)

    code = [d for d in diffs if d.get("detail")]
    sheet(wb, "Code diffs", ["pair", "resource_type", "resource_id", "path", "detail"], code)

    env_rows = []
    for key in info.get("environments", []):
        meta = env_meta.get(key, {})
        env_rows.append({"environment": key, "reference": meta.get("label", ""),
                         "commit": meta.get("sha") or "",
                         "variables": len(meta.get("variable_names", [])),
                         "parse_problems": "; ".join(meta.get("parse_problems", [])),
                         "native_build": native.get(key, {}).get("status", "not_run")})
    sheet(wb, "Environments", ["environment", "reference", "commit", "variables",
                               "parse_problems", "native_build"], env_rows)

    sheet(wb, "Run info", ["key", "value"],
          [{"key": k, "value": json.dumps(v, default=str)} for k, v in info.items()])

    out = batch / "governance_report.xlsx"
    wb.save(out)
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate all environment governance outputs for a CDF project.")
    parser.add_argument("--project-root", type=Path, default=Path(__file__).resolve().parent,
                        help="project folder (default: the folder this script is in)")
    parser.add_argument("--ref", help="git branch, tag or commit for all environments (git sources)")
    parser.add_argument("--offline", action="store_true", help="use the cached Git copy; do not fetch")
    parser.add_argument("--no-native", action="store_true", help="skip native Toolkit validation")
    parser.add_argument("--fail-on-critical", action="store_true", help="exit 3 if critical findings exist")
    args = parser.parse_args(argv)

    try:
        root = args.project_root.resolve()
        if not root.is_dir():
            raise ToolError(f"Project folder not found: {root}", 1)
        mapping, info = load_mapping(root)
        cfg = tool.config_from_mapping(mapping, root)
        if args.no_native:
            cfg.native_enabled = False
        batch = cfg.output_dir / f"batch_{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}"
        batch.mkdir(parents=True, exist_ok=True)
        cfg.output_dir = batch
        info.setdefault("source", cfg.repo or str(cfg.source_path))
        info["environments"] = [e.key for e in cfg.environments]
        info["started_utc"] = _utc()

        rows: list[dict] = []
        all_diffs: list[dict] = []
        all_ready: list[dict] = []
        env_meta: dict = {}
        native_cache: dict = {}  # each environment's Toolkit build runs once per run
        exit_code = 0
        critical_total = 0
        keys = [e.key for e in cfg.environments]
        import itertools
        for src, tgt in itertools.combinations(keys, 2):
            row = {"source": src, "target": tgt}
            try:
                rep = tool.run_comparison(cfg, src, tgt, ref=args.ref, offline=args.offline,
                                          native=not args.no_native, command="governance-report",
                                          native_cache=native_cache)
                s = rep["summary"]
                crit_d = s["by_severity"]["critical"]
                crit_r = s["readiness_by_severity"]["critical"]
                critical_total += crit_d + crit_r
                row.update({
                    "status": "ok", "differences": s["differences_total"],
                    "expected": s["by_classification"]["expected"],
                    "unexpected": s["by_classification"]["unexpected"],
                    "unclassified": s["by_classification"]["unclassified"],
                    "critical_differences": crit_d, "critical_readiness": crit_r,
                    "warning_differences": s["by_severity"]["warning"],
                    "native_validation": rep["native_validation"]["status"],
                    "source_ref": rep["environments"][src]["label"] + (
                        f" ({rep['environments'][src]['sha'][:10]})" if rep['environments'][src]['sha'] else ""),
                    "target_ref": rep["environments"][tgt]["label"] + (
                        f" ({rep['environments'][tgt]['sha'][:10]})" if rep['environments'][tgt]['sha'] else ""),
                    "run_folder": Path(rep["outputs"][0]).parent.name,
                })
                info.setdefault("notes", []).extend(n for n in rep["notes"] if n not in info["notes"])
                pair = f"{src} -> {tgt}"
                all_diffs.extend({**d, "pair": pair} for d in rep["differences"])
                all_ready.extend({**r, "pair": pair} for r in rep["readiness"])
                for env_key, meta in rep["environments"].items():
                    env_meta.setdefault(env_key, meta)
                print(f"[ok]    {src} -> {tgt}: {s['differences_total']} differences, "
                      f"{crit_d + crit_r} critical")
            except ToolError as exc:
                row.update({"status": "error", "error": str(exc)})
                exit_code = max(exit_code, exc.exit_code)
                print(f"[error] {src} -> {tgt}: {exc}", file=sys.stderr)
            rows.append(row)

        info["finished_utc"] = _utc()
        outputs = write_summaries(batch, rows, info)
        consolidated = write_consolidated(batch, rows, all_diffs, all_ready, native_cache, env_meta, info)
        if consolidated:
            outputs.append(consolidated)
        if os.environ.get("GITHUB_STEP_SUMMARY"):  # shown on the CI run page when run in a pipeline
            write_step_summary(os.environ["GITHUB_STEP_SUMMARY"], batch, rows, all_diffs, all_ready,
                               native_cache, info)
        print(f"\nAll outputs written to: {batch}")
        for p in outputs:
            print(f"  {p.name}")
        if exit_code:
            return exit_code
        if args.fail_on_critical and critical_total:
            return 3
        return 0
    except ToolError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return exc.exit_code


if __name__ == "__main__":
    sys.exit(main())
