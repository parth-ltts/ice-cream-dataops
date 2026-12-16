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


def build_toolkit_mapping(folder: Path, keys: list[str]) -> tuple[dict, dict]:
    notes: list[str] = []
    source, label = detect_source(folder, notes)
    mapping = {
        "project": {"name": folder.name},
        "layout": "toolkit",
        "source": source,
        "environments": [{"key": k, "folder": k} for k in keys],
        "output": default_output(folder),
        "native_validation": {"enabled": bool(shutil.which("cdf") and (folder / "cdf.toml").exists())},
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
    wb.active.title = "Summary"
    tool._sheet(wb, "Summary", cols, rows)
    tool._sheet(wb, "Run info", ["key", "value"],
                [{"key": k, "value": json.dumps(v, default=str)} for k, v in info.items()])
    xlsx = batch / "summary_all_pairs.xlsx"
    wb.save(xlsx)
    written.append(xlsx)
    return written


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
        exit_code = 0
        critical_total = 0
        keys = [e.key for e in cfg.environments]
        import itertools
        for src, tgt in itertools.combinations(keys, 2):
            row = {"source": src, "target": tgt}
            try:
                rep = tool.run_comparison(cfg, src, tgt, ref=args.ref, offline=args.offline,
                                          native=not args.no_native, command="governance-report")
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
                print(f"[ok]    {src} -> {tgt}: {s['differences_total']} differences, "
                      f"{crit_d + crit_r} critical")
            except ToolError as exc:
                row.update({"status": "error", "error": str(exc)})
                exit_code = max(exit_code, exc.exit_code)
                print(f"[error] {src} -> {tgt}: {exc}", file=sys.stderr)
            rows.append(row)

        info["finished_utc"] = _utc()
        outputs = write_summaries(batch, rows, info)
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
