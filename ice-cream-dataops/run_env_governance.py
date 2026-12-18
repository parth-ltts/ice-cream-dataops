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


DASHBOARD_CSS = """
:root{--ink:#1d2433;--muted:#6b7385;--line:#e3e7ef;--bg:#f4f6fa;--card:#fff;--crit:#b71c1c;--warn:#9a5b00;--info:#4a5a78;--ok:#2e7d32;--brand:#1f3a5f}
*{box-sizing:border-box}
body{margin:0;font:14px/1.45 "Segoe UI",Arial,sans-serif;color:var(--ink);background:var(--bg)}
header{background:var(--brand);color:#fff;padding:22px 32px}
header h1{margin:0 0 6px;font-size:22px;font-weight:600}
header p{margin:2px 0;opacity:.88;font-size:13px}
main{padding:24px 32px;max-width:1400px;margin:0 auto}
.note{background:#fff8e1;border:1px solid #f0d98a;border-radius:8px;padding:10px 14px;margin:0 0 20px;font-size:13px}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin-bottom:24px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 16px}
.card .n{font-size:26px;font-weight:600}
.card .l{color:var(--muted);font-size:12px;text-transform:uppercase;letter-spacing:.04em}
.card.crit .n{color:var(--crit)}
.card.warn .n{color:var(--warn)}
section.panel{background:var(--card);border:1px solid var(--line);border-radius:10px;margin-bottom:24px}
section.panel h2{font-size:16px;margin:0;padding:14px 18px;border-bottom:1px solid var(--line)}
.toolbar{display:flex;gap:8px;flex-wrap:wrap;align-items:center;padding:10px 18px;border-bottom:1px solid var(--line)}
.toolbar input{flex:1;min-width:220px;padding:7px 10px;border:1px solid #c9d0dd;border-radius:6px;font:inherit}
.toolbar button{border:1px solid #c9d0dd;background:#fff;border-radius:14px;padding:4px 12px;cursor:pointer;font:inherit;font-size:12px}
.toolbar button.on{background:var(--brand);color:#fff;border-color:var(--brand)}
.count{color:var(--muted);font-size:12px;margin-left:auto}
.wrap{overflow-x:auto}
table{width:100%;border-collapse:collapse}
th,td{padding:8px 10px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top;font-size:13px}
th{background:#f0f3f9;font-weight:600;white-space:nowrap}
td{word-break:break-word;max-width:460px}
code{font-family:Consolas,monospace;font-size:12px}
.badge{display:inline-block;padding:2px 8px;border-radius:10px;font-size:11px;font-weight:600;text-transform:uppercase;white-space:nowrap}
.sev-critical{background:#fde2e2;color:var(--crit)}
.sev-warning{background:#fff1d6;color:var(--warn)}
.sev-info{background:#e7ebf3;color:var(--info)}
.cls-expected{background:#e6f4ea;color:var(--ok)}
.cls-unexpected{background:#fff1d6;color:var(--warn)}
.cls-unclassified{background:#fde2e2;color:var(--crit)}
.status-ok{color:var(--ok);font-weight:600}
.status-error{color:var(--crit);font-weight:600}
.empty{padding:18px;color:var(--muted)}
.body{padding:12px 18px}
.body li{margin:4px 0}
details summary{cursor:pointer;color:var(--brand)}
pre.diff{background:#0f1722;color:#e6edf3;padding:10px;border-radius:6px;overflow:auto;font-size:12px;white-space:pre}
footer{color:var(--muted);font-size:12px;text-align:center;padding:20px}
.tabs{display:flex;gap:4px;flex-wrap:wrap;margin-bottom:20px;border-bottom:2px solid var(--line)}
.tabs button{border:0;background:none;padding:10px 16px;cursor:pointer;font:inherit;color:var(--muted);border-bottom:3px solid transparent;margin-bottom:-2px}
.tabs button.on{color:var(--brand);border-bottom-color:var(--brand);font-weight:600}
.tabpane{display:none}
.tabpane.on{display:block}
.help-wrap{display:grid;grid-template-columns:230px 1fr;gap:20px;align-items:start}
.help-nav{position:sticky;top:12px;background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px}
.help-q{width:100%;padding:7px 10px;border:1px solid #c9d0dd;border-radius:6px;font:inherit;margin-bottom:10px}
.help-links a{display:block;padding:6px 8px;border-radius:6px;color:var(--ink);text-decoration:none;font-size:13px}
.help-links a:hover{background:#eef2fa;color:var(--brand)}
.help-intro{background:var(--card);border:1px solid var(--line);border-left:4px solid var(--brand);border-radius:10px;padding:14px 18px;margin-bottom:16px}
.help-intro h2{margin:0 0 6px;font-size:16px}
.help-intro ol{margin:0;padding-left:20px}
.help-intro li{margin:3px 0}
.help-cards{display:grid;grid-template-columns:repeat(auto-fill,minmax(420px,1fr));gap:16px}
.help-card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 16px;scroll-margin-top:12px}
.help-card h3{margin:0 0 8px;font-size:15px;color:var(--brand)}
.term{display:grid;grid-template-columns:minmax(150px,max-content) 1fr;gap:12px;padding:7px 0;border-top:1px solid var(--line)}
.term .k{font-weight:600;font-family:Consolas,monospace;font-size:12px;word-break:break-word}
.term .v{font-size:13px;color:#333}
@media (max-width:900px){.help-wrap{grid-template-columns:1fr}.help-nav{position:static}}
"""

DASHBOARD_JS = """
document.querySelectorAll('.tabs button').forEach(function (btn) {
  btn.addEventListener('click', function () {
    document.querySelectorAll('.tabs button').forEach(function (x) { x.classList.toggle('on', x === btn); });
    document.querySelectorAll('.tabpane').forEach(function (p) {
      p.classList.toggle('on', p.id === btn.getAttribute('data-tab'));
    });
  });
});
var helpSearch = document.querySelector('.help-q');
if (helpSearch) {
  helpSearch.addEventListener('input', function () {
    var q = helpSearch.value.toLowerCase();
    document.querySelectorAll('.help-card').forEach(function (card) {
      var any = false;
      card.querySelectorAll('.term').forEach(function (t) {
        var ok = t.textContent.toLowerCase().indexOf(q) !== -1;
        t.style.display = ok ? '' : 'none';
        if (ok) { any = true; }
      });
      card.style.display = any ? '' : 'none';
    });
  });
}
document.querySelectorAll('section.panel[data-table]').forEach(function (sec) {
  var rows = sec.querySelectorAll('tbody tr');
  var count = sec.querySelector('.count');
  var box = sec.querySelector('.q');
  function apply() {
    var q = box.value.toLowerCase();
    var sev = sec.getAttribute('data-sev') || '';
    var shown = 0;
    rows.forEach(function (tr) {
      var ok = tr.textContent.toLowerCase().indexOf(q) !== -1 && (!sev || tr.getAttribute('data-sev') === sev);
      tr.style.display = ok ? '' : 'none';
      if (ok) { shown++; }
    });
    count.textContent = shown + ' of ' + rows.length + ' shown';
  }
  box.addEventListener('input', apply);
  sec.querySelectorAll('button[data-sev]').forEach(function (b) {
    b.addEventListener('click', function () {
      sec.setAttribute('data-sev', b.getAttribute('data-sev'));
      sec.querySelectorAll('button[data-sev]').forEach(function (x) { x.classList.toggle('on', x === b); });
      apply();
    });
  });
  apply();
});
"""


def _h(value: object) -> str:
    return html.escape("" if value is None else str(value))


def _badge(kind: str, text: Any) -> str:
    return f'<span class="badge {kind}">{_h(text)}</span>'


def _panel(sid: str, title: str, headers: list[str], body: list[tuple[str, list[str]]], *,
           sev_filter: bool) -> str:
    """body rows are (severity or '', already-escaped cells)."""
    buttons = ""
    if sev_filter:
        buttons = '<button class="on" data-sev="">All</button>' + "".join(
            f'<button data-sev="{s}">{s.title()}</button>' for s in ("critical", "warning", "info"))
    head = "".join(f"<th>{_h(h)}</th>" for h in headers)
    if body:
        trs = "".join(f'<tr data-sev="{_h(sev)}">' + "".join(f"<td>{c}</td>" for c in cells) + "</tr>"
                      for sev, cells in body)
        table = f'<div class="wrap"><table><thead><tr>{head}</tr></thead><tbody>{trs}</tbody></table></div>'
    else:
        table = '<div class="empty">Nothing to show.</div>'
    return (f'<section class="panel" data-table id="{sid}"><h2>{_h(title)}</h2>'
            f'<div class="toolbar"><input class="q" type="search" placeholder="Search this table">{buttons}'
            f'<span class="count"></span></div>{table}</section>')


HELP_SECTIONS: list[tuple[str, list[tuple[str, str]]]] = [
    ("Summary cards", [
        ("Environments", "How many environments were found in the project (one per config.<env>.yaml or environment folder)."),
        ("Pairs compared", "How many environment pairs were compared successfully. Every pair is compared once."),
        ("Differences", "Total differences found across all pairs, including the expected ones."),
        ("Critical", "Findings that must be fixed before deploying."),
        ("Warning", "Findings a person should review before deploying."),
        ("Unclassified", "Differences that no config value, override or other environment explains. A person must decide whether they are acceptable."),
    ]),
    ("Environment pairs table", [
        ("Pair", "Source → target. The source is the reference; the target is checked against it."),
        ("Status", "ok = the comparison finished. error = the pair could not be compared; see Details."),
        ("Differences", "Total differences for the pair."),
        ("Expected / Unexpected / Unclassified", "How many differences fall in each classification (see Classification below)."),
        ("Critical / Warning", "How many critical and warning findings the pair has (differences and readiness together)."),
        ("Native build", "Result of the Toolkit dry run for the target: passed, not_run (dry run disabled, or the Toolkit CLI is not installed), or the reported failure."),
        ("Details", "The Git reference of each side (branch and short commit), or the error message if the pair failed."),
    ]),
    ("Environments table", [
        ("Environment", "The environment key, taken from its config file or folder name."),
        ("Reference", "The Git branch or commit the environment was read from."),
        ("Native Toolkit build", "Result of the Toolkit dry run for this environment (same values as above)."),
        ("Critical / Warning", "Readiness findings for this environment only."),
    ]),
    ("Issues and tables: columns", [
        ("Severity", "critical, warning or info. Click a severity button above a table to filter by it."),
        ("Pair", "The environment pair the row belongs to (source → target)."),
        ("Kind", "Difference = found by comparing the two environments. Readiness = found by a deployment check."),
        ("Category", "What kind of change it is (see Categories below)."),
        ("Classification", "Whether the difference is expected, unexpected or unclassified (see Classification below)."),
        ("Environment", "The environment the finding is about, for readiness findings."),
        ("Resource", "The resource type and its name or ID, shown as type / id. For a versioned resource the id includes the version."),
        ("Path", "The property path inside the resource, for example authentication.scopes. Empty when the whole resource is affected."),
        ("Detail / Basis", "Plain-language reason for the row. Code differences have a 'Show code diff' section."),
        ("Source value / Target value", "The value in the source and target environment. 'present' means the item exists but has no value to show. Empty means it is missing on that side. Secret-looking values are masked."),
        ("Change", "What changed (see Change values below)."),
    ]),
    ("Severity", [
        ("critical", "Must be fixed before deploying. For example, a breaking change or a missing dependency."),
        ("warning", "Review it. The deployment may work, but the difference is not explained."),
        ("info", "Expected or context only. Nothing needs fixing."),
    ]),
    ("Classification", [
        ("expected", "Explained by the config (for example a different project ID per environment), by a module that is only deployed to some environments, or by a developer override."),
        ("unexpected", "Another environment agrees with one side, so this side is the odd one out. Or, with --live, the live CDF project disagrees with the Toolkit files."),
        ("unclassified", "No config value, override or other environment explains it. A person must decide."),
    ]),
    ("Change values", [
        ("value_modified", "The property exists on both sides with different values."),
        ("property_only_in_source / _in_target", "The property exists on one side only."),
        ("resource_missing_in_target", "The resource exists in the source but not in the target."),
        ("resource_extra_in_target", "The resource exists only in the target. Re-syncing the target from the source would remove it."),
        ("code_file_modified", "A source code file next to a resource (for example SQL or function code) differs. The Show code diff section shows the change."),
        ("code_file_only_in_source / _in_target", "A source code file exists on one side only."),
        ("defined_in_git_not_in_live", "Only with --live: the Toolkit files define it, but it is not in the live CDF project (not deployed, or deleted in CDF)."),
        ("live_not_in_git", "Only with --live: it exists in the live CDF project but not in the Toolkit files (created by hand, or removed from the code)."),
    ]),
    ("Categories", [
        ("resource", "A whole resource is missing or extra on one side."),
        ("value", "A property value or a property that exists on one side only."),
        ("dependency", "A reference to another resource (for example a data set or a space) differs or is missing."),
        ("breaking", "A change that would break an existing deployment, such as a container property type change."),
        ("source_code", "A source code file next to a resource differs."),
        ("live", "Compared against the live CDF project (only with --live)."),
    ]),
    ("Readiness categories", [
        ("unresolved-variable", "A Toolkit variable is used but not defined in that environment."),
        ("dangling-reference", "A resource refers to something that is not defined in the target or the source."),
        ("deployment-sequence", "A resource must be created in the target before a resource that depends on it."),
        ("breaking-change", "A breaking change that is not explained by config or an override."),
        ("potentially-destructive", "A resource exists only in the target. Re-syncing the target from the source would remove it."),
        ("environment-variables", "Environment variable names the deployment needs. Only the names are shown, never the values."),
        ("native-validation", "The Toolkit dry run was not run, or reported a result."),
        ("live-read", "The live CDF project could not be read (for example missing credentials), or was read successfully (only with --live)."),
        ("unverified", "Something this run did not check, such as CDF permissions beyond read access."),
    ]),
    ("Other terms", [
        ("Toolkit files", "The configuration files in Git: config.<env>.yaml and the modules folder."),
        ("Not verified", "Checks this run did not perform. Always listed at the bottom of the Run information tab."),
        ("Read-only", "The report never changes CDF or Git. Nothing is deployed or blocked."),
    ]),
]


HELP_INTRO = [
    "Start on the Overview tab and check the Critical and Warning counts.",
    "Open Issues to see what needs attention, most severe first.",
    "Use Differences for every change, and Readiness for deployment checks.",
    "Unclassified rows need a person to decide. Expected rows are explained by the config.",
]


def _help_html() -> str:
    nav = "".join(f'<a href="#h-{i}">{_h(title)}</a>' for i, (title, _) in enumerate(HELP_SECTIONS))
    cards = []
    for i, (title, items) in enumerate(HELP_SECTIONS):
        terms = "".join(f'<div class="term"><div class="k">{_h(term)}</div><div class="v">{_h(text)}</div></div>'
                        for term, text in items)
        cards.append(f'<article class="help-card" id="h-{i}"><h3>{_h(title)}</h3>{terms}</article>')
    steps = "".join(f"<li>{_h(s)}</li>" for s in HELP_INTRO)
    return (
        '<div class="help-wrap">'
        '<aside class="help-nav"><input class="help-q" type="search" placeholder="Search help">'
        f'<div class="help-links">{nav}</div></aside>'
        '<div>'
        f'<div class="help-intro"><h2>How to read this report</h2><ol>{steps}</ol></div>'
        f'<div class="help-cards">{"".join(cards)}</div>'
        '</div></div>')


def write_dashboard(batch: Path, rows: list[dict], diffs: list[dict], ready: list[dict],
                    native: dict, env_meta: dict, info: dict) -> Path:
    """One self-contained HTML page for the whole run (works offline): overview, pairs,
    environments, issues, every difference, readiness findings and run information."""
    ok_rows = [r for r in rows if r.get("status") == "ok"]
    all_items = diffs + ready

    def count(sev: str) -> int:
        return sum(1 for i in all_items if i.get("severity") == sev)

    unclassified = sum(1 for d in diffs if d.get("classification") == "unclassified")
    cards = [
        ("Environments", len(info.get("environments", [])), ""),
        ("Pairs compared", len(ok_rows), ""),
        ("Differences", len(diffs), ""),
        ("Critical", count("critical"), "crit"),
        ("Warning", count("warning"), "warn"),
        ("Unclassified", unclassified, "warn" if unclassified else ""),
    ]
    cards_html = "".join(f'<div class="card {cls}"><div class="n">{n}</div><div class="l">{_h(label)}</div></div>'
                         for label, n, cls in cards)

    pair_body = []
    for r in rows:
        if r.get("status") == "ok":
            details = f"{r.get('source_ref', '')} → {r.get('target_ref', '')}"
            status = '<span class="status-ok">ok</span>'
        else:
            details = r.get("error", "")
            status = '<span class="status-error">error</span>'
        pair_body.append(("", [
            _h(f"{r.get('source')} → {r.get('target')}"), status, _h(r.get("differences", "")),
            _h(r.get("expected", "")), _h(r.get("unexpected", "")), _h(r.get("unclassified", "")),
            _h(r.get("critical_differences", "")), _h(r.get("warning_differences", "")),
            _h(r.get("native_validation", "")), _h(details)]))
    pairs = _panel("pairs", "Environment pairs",
                   ["Pair", "Status", "Differences", "Expected", "Unexpected", "Unclassified",
                    "Critical", "Warning", "Native build", "Details"], pair_body, sev_filter=False)

    env_body = []
    for key in info.get("environments", []):
        meta = env_meta.get(key, {})
        env_ready = [r for r in ready if r.get("environment") == key]
        sha = (meta.get("sha") or "")[:10]
        env_body.append(("", [
            _h(key), _h(f"{meta.get('label', '')}" + (f" ({sha})" if sha else "")),
            _h(native.get(key, {}).get("status", "not_run")),
            _h(sum(1 for r in env_ready if r.get("severity") == "critical")),
            _h(sum(1 for r in env_ready if r.get("severity") == "warning"))]))
    envs = _panel("envs", "Environments", ["Environment", "Reference", "Native Toolkit build", "Critical", "Warning"],
                  env_body, sev_filter=False)

    issue_body = []
    for i in collect_issues(diffs, ready):
        issue_body.append((i.get("severity") or "", [
            _badge(f"sev-{i.get('severity')}", i.get("severity")), _h(i.get("pair")), _h(i.get("kind")),
            _h(i.get("category")),
            _badge(f"cls-{i.get('classification')}", i.get("classification")) if i.get("classification") else "",
            _h(i.get("environment")),
            _h(f"{i.get('resource_type') or ''} / {i.get('resource_id') or ''}".strip(" /")),
            _h(i.get("path")), _h(i.get("message"))]))
    issues = _panel("issues", "Issues to review",
                    ["Severity", "Pair", "Kind", "Category", "Classification", "Environment", "Resource", "Path",
                     "Detail"], issue_body, sev_filter=True)

    diff_body = []
    for d in sorted(diffs, key=lambda x: (SEVERITY_RANK.get(x.get("severity"), 9), x.get("pair", ""))):
        basis = _h(d.get("basis"))
        if d.get("detail"):
            basis += f'<details><summary>Show code diff</summary><pre class="diff">{_h(d["detail"])}</pre></details>'
        diff_body.append((d.get("severity") or "", [
            _badge(f"sev-{d.get('severity')}", d.get("severity")), _h(d.get("pair")),
            _badge(f"cls-{d.get('classification')}", d.get("classification")), _h(d.get("category")),
            _h(d.get("change")), _h(f"{d.get('resource_type') or ''} / {d.get('resource_id') or ''}".strip(" /")),
            _h(d.get("path")), _h(d.get("source_value")), _h(d.get("target_value")), basis]))
    diffs_html = _panel("diffs", "All differences",
                        ["Severity", "Pair", "Classification", "Category", "Change", "Resource", "Path",
                         "Source value", "Target value", "Basis"], diff_body, sev_filter=True)

    ready_body = []
    for r in sorted(ready, key=lambda x: (SEVERITY_RANK.get(x.get("severity"), 9), x.get("pair", ""))):
        ready_body.append((r.get("severity") or "", [
            _badge(f"sev-{r.get('severity')}", r.get("severity")), _h(r.get("pair")), _h(r.get("category")),
            _h(r.get("environment")),
            _h(f"{r.get('resource_type') or ''} / {r.get('resource_id') or ''}".strip(" /")),
            _h(r.get("message"))]))
    ready_html = _panel("ready", "Readiness findings",
                        ["Severity", "Pair", "Category", "Environment", "Resource", "Message"], ready_body,
                        sev_filter=True)

    notes = "".join(f"<li>{_h(n)}</li>" for n in info.get("notes", []))
    unverified = sorted({r.get("message", "") for r in ready if r.get("category") == "unverified"})
    unverified_html = "".join(f"<li>{_h(u)}</li>" for u in unverified)
    run_html = (
        '<section class="panel"><h2>Run information</h2><div class="body"><ul>'
        f"<li>Source: {_h(info.get('source', ''))}</li>"
        f"<li>Started: {_h(info.get('started_utc', ''))}</li>"
        f"<li>Finished: {_h(info.get('finished_utc', ''))}</li>"
        f"<li>Batch folder: {_h(batch)}</li>"
        f"{notes}</ul>"
        + (f"<h3>Not verified in this run</h3><ul>{unverified_html}</ul>" if unverified_html else "")
        + "</div></section>")

    envs_list = ", ".join(info.get("environments", []))
    page = (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        "<title>Environment governance report</title>"
        f"<style>{DASHBOARD_CSS}</style></head><body>"
        "<header><h1>Environment governance report</h1>"
        f"<p>Source: {_h(info.get('source', ''))}</p>"
        f"<p>Environments: {_h(envs_list)} &middot; Finished {_h(info.get('finished_utc', ''))}</p></header>"
        "<main>"
        "<div class=\"note\">Read-only: no CDF or Git changes were made. Findings are for review; nothing is blocked.</div>"
        '<nav class="tabs">'
        '<button class="on" data-tab="t-overview">Overview</button>'
        '<button data-tab="t-issues">Issues</button>'
        '<button data-tab="t-diffs">Differences</button>'
        '<button data-tab="t-ready">Readiness</button>'
        '<button data-tab="t-run">Run information</button>'
        '<button data-tab="t-help">Help</button></nav>'
        f'<div class="tabpane on" id="t-overview"><div class="cards">{cards_html}</div>{pairs}{envs}</div>'
        f'<div class="tabpane" id="t-issues">{issues}</div>'
        f'<div class="tabpane" id="t-diffs">{diffs_html}</div>'
        f'<div class="tabpane" id="t-ready">{ready_html}</div>'
        f'<div class="tabpane" id="t-run">{run_html}</div>'
        f'<div class="tabpane" id="t-help">{_help_html()}</div>'
        "</main>"
        f"<footer>Generated {_h(_utc())} &middot; {_h(batch.name)}</footer>"
        f"<script>{DASHBOARD_JS}</script></body></html>")
    path = batch / "summary.html"
    path.write_text(page, encoding="utf-8")
    return path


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
        "agree with one side, or a live CDF project differs from the Toolkit files; unclassified = no basis "
        "found (a person must decide).",
        "Not verified in this run: CDF permissions beyond read access, and live CDF resources unless the run used "
        "--live (see the Readiness sheet for the list).",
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
    parser.add_argument("--live", action="store_true",
                        help="also list live CDF resources, read-only (needs CDF_<ENV>_CLIENT_ID/_SECRET and IDP_TOKEN_URL)")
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
        live_cache: dict = {}    # each environment's live CDF inventory is read once per run
        exit_code = 0
        critical_total = 0
        keys = [e.key for e in cfg.environments]
        import itertools
        for src, tgt in itertools.combinations(keys, 2):
            row = {"source": src, "target": tgt}
            try:
                rep = tool.run_comparison(cfg, src, tgt, ref=args.ref, offline=args.offline,
                                          native=not args.no_native, command="governance-report",
                                          native_cache=native_cache, live=args.live, live_cache=live_cache)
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
        outputs.append(write_dashboard(batch, rows, all_diffs, all_ready, native_cache, env_meta, info))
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
