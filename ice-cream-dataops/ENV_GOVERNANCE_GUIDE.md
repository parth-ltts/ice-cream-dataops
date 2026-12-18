# Environment Governance Report: Guide

Written for: anyone who runs or reviews the environment governance report for a Cognite Data Fusion (CDF) project.

## What it does

Compares the environments of a CDF project (for example dev, test, prod) and writes a report of their differences and deployment readiness. It is read-only: it never deploys, never changes CDF or Git, and never blocks anything.

## Files and where to keep them

Keep the tool in the project folder, the folder that holds the `config.<env>.yaml` files:

| File | Purpose |
|---|---|
| `run_env_governance.py` | Entry point. Run this one. |
| `cdf_env_compare.py` | Comparison engine. Keep it in the same folder. |
| `cdf_live.py` | Part of the tool. Keep it in the same folder. |
| `config.<env>.yaml` | One config per environment. |
| `modules/` | Toolkit resource files. |
| `env_governance.yaml` (optional) | Overrides for the comparison. |
| `.github/workflows/env-governance.yaml` (optional) | GitHub workflow, at the repository root. |

The tool creates these folders when it runs: `governance_reports/`, `logs/`, `.cache/`.

## How to run

Run from the project folder:

```powershell
cd "<path-to-project-folder>"
python -m pip install pyyaml openpyxl
python run_env_governance.py
```

Options:

```powershell
python run_env_governance.py --ref main          # report on a branch, tag or commit
python run_env_governance.py --offline           # use the cached Git copy, no fetch
python run_env_governance.py --no-native         # skip the Toolkit dry run
python run_env_governance.py --fail-on-critical  # exit code 3 if critical findings exist
```

## Where the results go

A new folder for each run: `governance_reports/batch_<timestamp>/`

- `governance_report.xlsx`: full report (overview, differences, readiness, sequence)
- `summary.html`: overview page, open in a browser
- `summary_all_pairs.xlsx` and `.csv`: one row per environment pair
- `run_info.json`: environments found, commit used, notes
- One sub-folder per pair: `comparison.xlsx`, `differences.csv`, `readiness.csv`

## How to read the results

- **Severity:** critical = must fix before deploying; warning = review; info = expected or context.
- **Classification:** expected = explained by config or an override; unexpected = other environments agree with one side; unclassified = no basis found, a person must decide.

## What it checks

- Resources present in one environment but missing in the other
- Property and value differences, including source code files
- Breaking changes and missing dependencies
- Modules selected in one environment only
- Variables that differ or are defined in one environment only
- Unresolved variables and references to resources that don't exist
- Environment variables a deployment needs (names only, never values)

## Automatic run

If the project uses the GitHub workflow, it runs the report when a change under the project folder is pushed to `main`, or a pull request to `main` is updated. It can also be started by hand from the Actions tab.
