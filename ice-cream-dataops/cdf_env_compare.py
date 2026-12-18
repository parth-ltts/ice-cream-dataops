#!/usr/bin/env python3
"""CDF environment comparison and deployment-readiness assessment (read-only, project-agnostic).

Reads Cognite Toolkit configuration for each environment from a local folder or from a
Git repository (any branch, tag or commit, read without checkout), compares resources
and properties, classifies differences (expected / unexpected / unclassified), runs
offline readiness checks, and writes JSON, CSV and Excel reports plus an audit trail.

It never writes to CDF, never writes to Git and never modifies the working tree.
"""
from __future__ import annotations

import argparse
import csv
import difflib
import getpass
import hashlib
import io
import itertools
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Callable

import yaml

TOOL_VERSION = "1.0.0"

# Deployment dependency order (also the default resource types, in this order).
DEFAULT_RESOURCE_TYPES = [
    "spaces", "containers", "views", "data_models", "datasets",
    "transformations", "functions", "workflows", "groups",
]
DEFAULT_SOURCE_CODE = {"functions": "functions/{externalId}"}
# Cognite Toolkit ("toolkit" layout): resource folder names in deployment dependency order.
TOOLKIT_TYPE_ORDER = ["auth", "spaces", "data_sets", "raw", "data_models", "containers", "views",
                      "functions", "transformations", "extraction_pipelines", "hosted_extractors", "workflows"]
TOOLKIT_IGNORED_FILES = {"module.toml"}
# config.<env>.yaml -> environment keys that identify the environment (they differ by design).
CONFIG_IDENTITY_KEYS = ("name", "project", "validation-type")
# Spaces owned by Cognite (system data models). References to them are not project dependencies.
EXTERNAL_SPACE_PREFIXES = ("cdf_",)
TOOLKIT_TEMPLATE_RE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")
ENV_VALUE_RE = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)\}$")

# Reference keys inside Toolkit resources -> resource type they point to.
REF_KEYS = {
    "container": "containers",
    "view": "views",
    "views": "views",
    "source": "views",
    "dataModel": "data_models",
    "destination": "views",  # only when destination.type == "view"
}
DEPENDENCY_SEGMENTS = set(REF_KEYS) | {"containerPropertyIdentifier"}

SECRET_KEY_RE = re.compile(r"(secret|token|password|passwd|api[_-]?key|credential|private[_-]?key)", re.I)
PLACEHOLDER_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
CODE_SECRET_RE = re.compile(
    r"((?:secret|token|passw(?:or)?d|api[_-]?key|credential)[\w-]*['\"]?\s*[:=]\s*)(['\"]?)[^\s'\",)]+",
    re.I,
)
REF_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/+\-]{0,199}$")
ENV_KEY_RE = re.compile(r"^[a-z0-9_-]+$")
MASK = "****"
MAX_FILE_BYTES = 1_000_000
MISSING = object()  # sentinel: value absent on one side


class ToolError(Exception):
    """Expected failure. exit_code: 1 = config/usage, 2 = source/reference access."""

    def __init__(self, message: str, exit_code: int = 1):
        super().__init__(message)
        self.exit_code = exit_code


# --------------------------------------------------------------------------- config

@dataclass
class EnvConfig:
    key: str
    display_name: str
    folder: str
    ref: str | None = None


@dataclass
class ProjectConfig:
    name: str
    base_dir: Path
    source_type: str                 # "git" | "local"
    repo: str | None                 # git: URL or local repository path
    ref: str                         # git: default reference
    source_path: Path | None         # local: root folder
    config_root: str                 # folder inside the repo/root holding environment folders
    cache_dir: Path
    environments: list[EnvConfig]
    resource_types: list[str]
    source_code: dict[str, str]
    overrides: list[dict]
    output_dir: Path
    audit_log: Path
    native_enabled: bool
    native_command: list[str]
    layout: str = "folders"          # "folders": <env>/<type>.yaml; "toolkit": Cognite Toolkit modules
    native_root: str = ""            # folder (relative to the repo/root) holding cdf.toml, where the Toolkit runs

    def env(self, key: str) -> EnvConfig:
        for e in self.environments:
            if e.key == key:
                return e
        known = ", ".join(e.key for e in self.environments)
        raise ToolError(f"Unknown environment {key!r}. Configured: {known}", 1)


def _section(raw: dict, name: str) -> dict:
    value = raw.get(name) or {}
    if not isinstance(value, dict):
        raise ToolError(f"Config section '{name}' must be a mapping", 1)
    return value


def _opt_str(value: Any) -> str | None:
    if value is None or value == "":
        return None
    return str(value)


def safe_relpath(value: str | None, field_name: str) -> str:
    """Return a clean relative POSIX path; reject absolute paths and '..'."""
    raw = (value or "").replace("\\", "/").strip()
    if raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
        raise ToolError(f"{field_name} must be relative to the repository/root: {raw!r}", 1)
    parts = [p for p in PurePosixPath(raw).parts if p not in ("", ".")]
    if ".." in parts:
        raise ToolError(f"{field_name} must not contain '..': {raw!r}", 1)
    return "/".join(parts)


def validate_ref(ref: str) -> str:
    if not REF_NAME_RE.fullmatch(ref) or ".." in ref:
        raise ToolError(f"Invalid Git reference {ref!r}", 1)
    return ref


def redact(text: str) -> str:
    """Remove credentials embedded in URLs (https://user:token@host)."""
    return re.sub(r"(https?://)[^/@\s]+@", r"\1***@", text)


def load_config(path: Path) -> ProjectConfig:
    path = Path(path)
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ToolError(f"Config file not found: {path}", 1) from exc
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        # Do not echo YAML content: it may contain values that should stay private.
        raise ToolError(f"Cannot parse config {path.name}: {type(exc).__name__}", 1) from exc
    if not isinstance(raw, dict):
        raise ToolError("Config must be a YAML mapping", 1)
    return config_from_mapping(raw, path.resolve().parent)


def config_from_mapping(raw: dict, base: Path) -> ProjectConfig:
    """Build a ProjectConfig from a mapping; relative paths resolve against base."""
    project = _section(raw, "project")
    source = _section(raw, "source")
    output = _section(raw, "output")
    validation = _section(raw, "native_validation")

    envs_raw = raw.get("environments") or []
    if not isinstance(envs_raw, list) or len(envs_raw) < 2:
        raise ToolError("At least two environments must be configured", 1)
    envs: list[EnvConfig] = []
    seen: set[str] = set()
    for item in envs_raw:
        if not isinstance(item, dict) or not item.get("key"):
            raise ToolError("Each environment needs a 'key'", 1)
        key = str(item["key"])
        if not ENV_KEY_RE.fullmatch(key) or key in seen:
            raise ToolError(f"Invalid or duplicate environment key: {key!r} (use a-z, 0-9, _ or -)", 1)
        seen.add(key)
        envs.append(EnvConfig(
            key=key,
            display_name=str(item.get("display_name", key)),
            folder=safe_relpath(str(item.get("folder", key)), f"folder of environment {key}"),
            ref=_opt_str(item.get("ref")),
        ))

    stype = str(source.get("type", "git"))
    if stype not in ("git", "local"):
        raise ToolError("source.type must be 'git' or 'local'", 1)
    repo = _opt_str(source.get("repo"))
    source_path = None
    if stype == "git":
        if not repo:
            raise ToolError("source.repo is required for type 'git'", 1)
        if repo.startswith("-"):
            raise ToolError("source.repo must not start with '-'", 1)
        local_candidate = (base / repo)
        if not re.match(r"^[a-z]+://|^git@", repo) and local_candidate.exists():
            repo = str(local_candidate.resolve())
    else:
        if not source.get("path"):
            raise ToolError("source.path is required for type 'local'", 1)
        source_path = (base / str(source["path"])).resolve()

    layout = str(raw.get("layout", "folders"))
    if layout not in ("folders", "toolkit"):
        raise ToolError("layout must be 'folders' or 'toolkit'", 1)
    # Toolkit layout: None = compare every resource folder found (see compare_types()).
    resource_types = raw.get("resource_types") or (None if layout == "toolkit" else DEFAULT_RESOURCE_TYPES)
    if resource_types is not None and (not isinstance(resource_types, list)
                                       or not all(isinstance(t, str) for t in resource_types)):
        raise ToolError("resource_types must be a list of names", 1)

    source_code = source.get("source_code", DEFAULT_SOURCE_CODE)
    if not isinstance(source_code, dict):
        raise ToolError("source.source_code must be a mapping of type -> folder pattern", 1)

    overrides = _load_overrides(raw, base)

    cmd = validation.get("command", ["cdf", "build", "--env", "{env}"])
    if not isinstance(cmd, list) or not cmd or not all(isinstance(c, str) for c in cmd):
        raise ToolError("native_validation.command must be a list of strings", 1)

    return ProjectConfig(
        name=str(project.get("name", "CDF project")),
        base_dir=base,
        source_type=stype,
        repo=repo,
        ref=str(source.get("ref", "main")),
        source_path=source_path,
        config_root=safe_relpath(_opt_str(source.get("config_root")) or "", "source.config_root"),
        cache_dir=(base / str(source.get("cache_dir", ".cache/cdf_env_compare"))).resolve(),
        environments=envs,
        resource_types=list(resource_types) if resource_types is not None else None,
        source_code={str(k): str(v) for k, v in source_code.items()},
        overrides=overrides,
        output_dir=(base / str(output.get("dir", "reports"))).resolve(),
        audit_log=(base / str(output.get("audit_log", "logs/cdf_env_compare_audit.jsonl"))).resolve(),
        native_enabled=bool(validation.get("enabled", False)),
        native_command=cmd,
        layout=layout,
        native_root=safe_relpath(_opt_str(validation.get("root")) or "", "native_validation.root"),
    )


def _load_overrides(raw: dict, base: Path) -> list[dict]:
    items = list(raw.get("overrides") or [])
    if raw.get("overrides_file"):
        path = base / str(raw["overrides_file"])
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError) as exc:
            raise ToolError(f"Cannot read overrides file: {type(exc).__name__}", 1) from exc
        items += list((data or {}).get("overrides") or [])
    result = []
    for o in items:
        if not isinstance(o, dict) or not str(o.get("reason", "")).strip():
            raise ToolError("Every override needs a non-empty 'reason'", 1)
        result.append({
            "source": str(o.get("source", "*")),
            "target": str(o.get("target", "*")),
            "resource_type": str(o.get("resource_type", "*")),
            "resource_id": str(o.get("resource_id", "*")),
            "property": str(o.get("property", "*")),
            "reason": str(o["reason"]),
        })
    return result


# --------------------------------------------------------------------------- git (read-only)

class GitReader:
    """Reads committed trees from a bare mirror kept in a cache folder.

    The user's repository and working tree are never touched: the mirror lives in the
    cache directory and all reads use `git cat-file`, `ls-tree`, `rev-parse` and `archive`.
    """

    def __init__(self, repo: str, cache_dir: Path):
        self.repo = repo
        self.git_dir = cache_dir / f"{hashlib.sha256(repo.encode()).hexdigest()[:16]}.git"

    def _run(self, args: list[str], check: bool = True) -> bytes:
        env = dict(os.environ, GIT_TERMINAL_PROMPT="0")  # fail fast instead of prompting in CI
        try:
            proc = subprocess.run(["git", *args], capture_output=True, env=env, timeout=900)
        except FileNotFoundError as exc:
            raise ToolError("git is not installed or not on PATH", 2) from exc
        except subprocess.TimeoutExpired as exc:
            raise ToolError(f"git {args[0]} timed out", 2) from exc
        if proc.returncode != 0 and check:
            msg = redact(proc.stderr.decode("utf-8", "replace").strip())[:300]
            raise ToolError(f"git {args[0]} failed: {msg}", 2)
        return proc.stdout

    def _git(self, *args: str, check: bool = True) -> bytes:
        return self._run(["--git-dir", str(self.git_dir), *args], check=check)

    def ensure_mirror(self, refresh: bool) -> None:
        if not self.git_dir.exists():
            if not refresh:
                raise ToolError("No cached copy of the repository yet; run once without --offline", 2)
            self.git_dir.parent.mkdir(parents=True, exist_ok=True)
            self._run(["clone", "--mirror", "--quiet", "--", self.repo, str(self.git_dir)])
        elif refresh:
            self._git("remote", "update", "--prune")

    def resolve(self, ref: str) -> str:
        validate_ref(ref)
        for candidate in (f"refs/heads/{ref}", f"refs/tags/{ref}", ref):
            out = self._git("rev-parse", "--verify", "--quiet", f"{candidate}^{{commit}}", check=False)
            if out.strip():
                return out.decode().strip()
        raise ToolError(f"Git reference {ref!r} was not found in the repository", 2)

    def read_tree(self, sha: str, prefix: str) -> tuple[dict[str, str], list[str]]:
        """Return ({relpath: text}, problems) for files under prefix at sha."""
        args = ["ls-tree", "-r", "-z", "--name-only", sha]
        if prefix:
            args += ["--", prefix]
        names = [n.decode("utf-8", "replace") for n in self._git(*args).split(b"\0") if n]
        base = prefix + "/" if prefix else ""
        files: dict[str, str] = {}
        problems: list[str] = []
        for path in names:
            if base and not path.startswith(base):
                continue
            rel = path[len(base):]
            blob = self._git("cat-file", "blob", f"{sha}:{path}")
            if len(blob) > MAX_FILE_BYTES or b"\0" in blob[:8000]:
                problems.append(f"skipped binary or large file: {rel}")
                continue
            files[rel] = blob.decode("utf-8", "replace")
        return files, problems

    def export_tree(self, sha: str, prefix: str, dest: Path) -> None:
        args = ["archive", "--format=tar", sha]
        if prefix:
            args += ["--", prefix]
        data = self._git(*args)
        with tarfile.open(fileobj=io.BytesIO(data)) as tar:
            if hasattr(tarfile, "data_filter"):
                tar.extractall(dest, filter="data")
            else:  # pragma: no cover - Python < 3.11.4
                tar.extractall(dest)


LOCAL_EXCLUDED_DIRS = {".git", ".cache", "__pycache__", "build", "governance_reports", "reports",
                       "logs", "node_modules", ".venv", "venv"}


def _excluded_local(parts: tuple[str, ...]) -> bool:
    """Generated output, caches and virtualenvs are not project configuration."""
    return any(p in LOCAL_EXCLUDED_DIRS or "venv" in p.lower() for p in parts[:-1])


def read_tree_from_disk(root: Path) -> tuple[dict[str, str], list[str]]:
    files: dict[str, str] = {}
    problems: list[str] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        if _excluded_local(path.relative_to(root).parts):
            continue
        rel = path.relative_to(root).as_posix()
        data = path.read_bytes()
        if len(data) > MAX_FILE_BYTES or b"\0" in data[:8000]:
            problems.append(f"skipped binary or large file: {rel}")
            continue
        files[rel] = data.decode("utf-8", "replace")
    return files, problems


# --------------------------------------------------------------------------- parsing

@dataclass
class EnvModel:
    key: str
    label: str                       # git ref, or "working tree"
    sha: str | None
    variables: dict[str, Any] = field(default_factory=dict)
    identities: dict[str, set[str]] = field(default_factory=dict)
    items: dict[tuple[str, str], dict] = field(default_factory=dict)       # resolved items
    raw: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)  # raw leaves with ${VAR}
    flat: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)  # resolved, normalised leaves
    unresolved: dict[tuple[str, str], set[str]] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)
    # Toolkit layout only:
    selected: set[str] | None = None                                   # modules selected in config.<env>.yaml
    item_module: dict[tuple[str, str], str] = field(default_factory=dict)  # resource -> module root
    env_refs: set[str] = field(default_factory=set)                    # environment variables the config needs
    project: str | None = None                                         # environment.project from config.<env>.yaml
    environment: dict[str, str] = field(default_factory=dict)          # CONFIG_IDENTITY_KEYS from config.<env>.yaml
    live: Any = None                                                    # cdf_live.LiveInventory when run with --live
    space_keys: set[tuple[str, str]] = field(default_factory=set)      # items defined in '*.space.yaml' files


def flatten(node: Any, prefix: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {}
    if isinstance(node, dict):
        if not node and prefix:
            out[prefix] = {}
        for k in sorted(node, key=str):
            out.update(flatten(node[k], f"{prefix}.{k}" if prefix else str(k)))
    elif isinstance(node, list):
        if not node and prefix:
            out[prefix] = []
        for i, v in enumerate(node):
            out.update(flatten(v, f"{prefix}[{i}]"))
    else:
        out[prefix] = node
    return out


def resolve_placeholders(node: Any, variables: dict[str, Any], missing: set[str]) -> Any:
    if isinstance(node, str):
        full = PLACEHOLDER_RE.fullmatch(node)
        if full:
            name = full.group(1)
            if name in variables:
                return variables[name]          # keep the variable's type (int stays int)
            missing.add(name)
            return node

        def repl(m: re.Match) -> str:
            name = m.group(1)
            if name in variables:
                return str(variables[name])
            missing.add(name)
            return m.group(0)

        return PLACEHOLDER_RE.sub(repl, node)
    if isinstance(node, dict):
        return {k: resolve_placeholders(v, variables, missing) for k, v in node.items()}
    if isinstance(node, list):
        return [resolve_placeholders(v, variables, missing) for v in node]
    return node


def normalise_leaf(path: str, value: Any) -> Any:
    if isinstance(value, str):
        if path.startswith("code:"):
            return value.replace("\r\n", "\n").rstrip()
        if re.search(r"(^|\.)(query|sql)$", path):
            return re.sub(r"\s+", " ", value).strip()
        return value.replace("\r\n", "\n").rstrip()
    return value


def identity_of(rtype: str, item: dict) -> str | None:
    if rtype == "spaces":
        value = item.get("space")
        return str(value) if isinstance(value, str) and value else None
    if rtype == "groups":
        value = item.get("name")
        return str(value) if value else None
    ext = item.get("externalId")
    if not ext:
        return None
    parts = [str(item["space"])] if item.get("space") else []
    parts.append(str(ext))
    if item.get("version") not in (None, ""):
        parts.append(str(item["version"]))
    return "/".join(parts)


def _find_file(files: dict[str, str], stem: str) -> str | None:
    for name in (f"{stem}.yaml", f"{stem}.yml"):
        if name in files:
            return name
    return None


def _load_yaml_text(text: str, name: str, problems: list[str]) -> Any:
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError:
        problems.append(f"{name}: YAML could not be parsed (content not shown)")
        return None


def build_model(key: str, label: str, sha: str | None, files: dict[str, str],
                cfg: ProjectConfig, problems: list[str] | None = None) -> EnvModel:
    m = EnvModel(key=key, label=label, sha=sha, problems=list(problems or []))

    name = _find_file(files, "toolkit_env")
    if name:
        data = _load_yaml_text(files[name], name, m.problems)
        block = data.get("variables", data) if isinstance(data, dict) else {}
        if isinstance(block, dict):
            m.variables = {str(k): v for k, v in block.items()}

    for rtype in cfg.resource_types:
        name = _find_file(files, rtype)
        if not name:
            continue
        data = _load_yaml_text(files[name], name, m.problems)
        items = data.get("items", []) if isinstance(data, dict) else data
        if items is None:
            items = []
        if not isinstance(items, list):
            m.problems.append(f"{name}: expected a list under 'items'")
            continue
        ids = m.identities.setdefault(rtype, set())
        for raw_item in items:
            if not isinstance(raw_item, dict):
                m.problems.append(f"{name}: item is not a mapping (skipped)")
                continue
            missing: set[str] = set()
            resolved = resolve_placeholders(raw_item, m.variables, missing)
            ident = identity_of(rtype, resolved)
            if not ident:
                m.problems.append(f"{name}: item without identifier (skipped)")
                continue
            if ident in ids:
                m.problems.append(f"{name}: duplicate resource '{ident}' (second copy skipped)")
                continue
            ids.add(ident)
            k = (rtype, ident)
            m.items[k] = resolved
            m.raw[k] = flatten(raw_item)
            leaves = {p: normalise_leaf(p, v) for p, v in flatten(resolved).items()}
            # Source code belonging to this resource (e.g. function folders).
            pattern = cfg.source_code.get(rtype)
            if pattern:
                try:
                    code_dir = pattern.format_map(resolved).strip("/") + "/"
                except (KeyError, IndexError, ValueError, AttributeError):
                    code_dir = None
                if code_dir and code_dir != "/":
                    for rel, text in files.items():
                        if rel.startswith(code_dir):
                            leaves["code:" + rel] = normalise_leaf("code:" + rel, text)
            m.flat[k] = leaves
            m.unresolved[k] = missing
    return m


def _env_marker(value: Any) -> Any:
    """A config value like ${SECRET_NAME} is read from the environment at deploy time."""
    if isinstance(value, str):
        m = ENV_VALUE_RE.fullmatch(value)
        if m:
            return "env:" + m.group(1)
    return value


def _collect_variables(node: Any, out: dict, problems: list[str]) -> None:
    """Flatten the nested 'variables' block of a Toolkit config into leaf-name -> value."""
    if not isinstance(node, dict):
        return
    for key, value in node.items():
        if isinstance(value, dict):
            _collect_variables(value, out, problems)
            continue
        name, marker = str(key), _env_marker(value)
        if name in out and out[name] != marker:
            problems.append(f"variable '{name}' is defined more than once with different values")
        out[name] = marker


def _module_of(rel: str, modules: list[str]) -> str | None:
    """The most specific selected module folder that contains rel."""
    best = None
    for mod in modules:
        if rel.startswith(mod + "/") and (best is None or len(mod) > len(best)):
            best = mod
    return best


_STANDALONE_TEMPLATE_RE = re.compile(
    r"(^|[:\-\[,]\s*)\{\{\s*([A-Za-z_]\w*)\s*\}\}(?=\s*($|[\],]))", re.M)


def _template_to_env(text: str) -> str:
    """Turn Toolkit {{ var }} placeholders into quoted ${var} so YAML can parse them.

    A bare ${var} inside a flow list ([...]) is not valid YAML; quoting it fixes that.
    """
    text = _STANDALONE_TEMPLATE_RE.sub(lambda m: f'{m.group(1)}"${{{m.group(2)}}}"', text)
    return TOOLKIT_TEMPLATE_RE.sub(lambda mm: "${" + mm.group(1) + "}", text)


def build_toolkit_model(key: str, files: dict[str, str], cfg: ProjectConfig, label: str,
                        sha: str | None, problems: list[str] | None = None) -> EnvModel:
    """Cognite Toolkit layout: config.<env>.yaml selects modules; resources live in modules/**."""
    m = EnvModel(key=key, label=label, sha=sha, problems=list(problems or []))
    cfg_name = f"config.{key}.yaml"
    if cfg_name not in files:
        raise ToolError(f"{cfg_name} not found at {label}", 2)
    file_of: dict[tuple[str, str], str] = {}  # resource -> file it was defined in
    data = _load_yaml_text(files[cfg_name], cfg_name, m.problems)
    if not isinstance(data, dict):
        m.problems.append(f"{cfg_name}: not a mapping")
        return m
    env_block = data.get("environment") if isinstance(data.get("environment"), dict) else {}
    m.project = _opt_str(env_block.get("project"))
    m.environment = {k: str(env_block[k]) for k in CONFIG_IDENTITY_KEYS
                     if env_block.get(k) not in (None, "")}
    selected = env_block.get("selected") or []
    if not isinstance(selected, list):
        m.problems.append(f"{cfg_name}: environment.selected must be a list")
        selected = []
    modules = sorted({str(s).replace("\\", "/").strip().strip("/") for s in selected if str(s).strip()})
    m.selected = set(modules)

    variables: dict[str, Any] = {}
    _collect_variables(data.get("variables") or {}, variables, m.problems)
    m.variables = variables
    m.env_refs = {v[len("env:"):] for v in variables.values() if isinstance(v, str) and v.startswith("env:")}

    for rel in sorted(files):
        module = _module_of(rel, modules)
        if module is None:
            continue
        inner = rel[len(module) + 1:].split("/")
        name = inner[-1]
        # Files directly in the module root (module.toml) carry no resources; the first
        # folder under the module names the resource type (data_models, transformations, ...).
        if len(inner) < 2 or name in TOOLKIT_IGNORED_FILES or not name.endswith((".yaml", ".yml")):
            continue
        rtype = inner[0]
        text = _template_to_env(files[rel])
        doc = _load_yaml_text(text, rel, m.problems)
        if isinstance(doc, dict) and isinstance(doc.get("items"), list):
            docs = doc["items"]
        elif isinstance(doc, list):
            docs = doc
        elif isinstance(doc, dict):
            docs = [doc]
        else:
            m.problems.append(f"{rel}: unexpected content (skipped)")
            continue
        stem = name.split(".")[0]
        # Source files next to the resource file (e.g. transformation .sql, function code) are
        # compared as code, so SQL and similar files get side-by-side differences too.
        sib_dir = rel[: -len(name)]
        base = re.sub(r"\.ya?ml$", "", name)  # e.g. "x.Transformation" for x.Transformation.yaml
        siblings = [p for p in files if p.startswith(sib_dir) and "/" not in p[len(sib_dir):]
                    and p[len(sib_dir):].startswith(base + ".")
                    and not p.endswith((".yaml", ".yml"))]
        for raw_item in docs:
            if not isinstance(raw_item, dict):
                m.problems.append(f"{rel}: item is not a mapping (skipped)")
                continue
            missing: set[str] = set()
            resolved = resolve_placeholders(raw_item, variables, missing)
            ident = identity_of(rtype, resolved) or str(resolved.get("name") or stem)
            if ident in m.identities.get(rtype, set()):
                if file_of.get((rtype, ident)) == rel:
                    m.problems.append(f"{rel}: duplicate resource '{ident}' (second copy skipped)")
                    continue
                # Same name in another file (e.g. a Job and a Mapping): keep both, qualified by file.
                ident = f"{ident} ({rel})"
                if ident in m.identities.get(rtype, set()):
                    m.problems.append(f"{rel}: duplicate resource '{ident}' (second copy skipped)")
                    continue
            file_of[(rtype, ident)] = rel
            k = (rtype, ident)
            if name.endswith(".space.yaml"):
                m.space_keys.add(k)
            m.identities.setdefault(rtype, set()).add(ident)
            m.items[k] = resolved
            m.raw[k] = flatten(raw_item)
            leaves = {p: normalise_leaf(p, v) for p, v in flatten(resolved).items()}
            pattern = cfg.source_code.get(rtype)
            if pattern:
                try:
                    code_dir = f"{module}/{pattern.format_map(resolved).strip('/')}/"
                except (KeyError, IndexError, ValueError, AttributeError):
                    code_dir = None
                if code_dir:
                    for path, text_code in files.items():
                        if path.startswith(code_dir):
                            leaves["code:" + path] = normalise_leaf("code:" + path, text_code)
            for sib in siblings:
                leaves["code:" + sib] = normalise_leaf("code:" + sib, files[sib])
            m.flat[k] = leaves
            m.unresolved[k] = missing
            m.item_module[k] = module
    return m


def compare_types(models: dict[str, "EnvModel"], cfg: ProjectConfig) -> list[str]:
    """Resource types to compare, in deployment dependency order."""
    if cfg.resource_types is not None:
        return list(cfg.resource_types)
    found: set[str] = set()
    for m in models.values():
        found |= set(m.identities)
    order = TOOLKIT_TYPE_ORDER
    return sorted(found, key=lambda t: (order.index(t) if t in order else len(order), t))


# --------------------------------------------------------------------------- comparison

def _same(a: Any, b: Any) -> bool:
    if a is MISSING or b is MISSING:
        return a is b
    if a == b:
        return True
    scalar = (str, int, float, bool)
    return isinstance(a, scalar) and isinstance(b, scalar) and str(a) == str(b)


def is_secret_path(path: str) -> bool:
    return any(SECRET_KEY_RE.search(seg) for seg in re.split(r"[.\[\]]", path) if seg)


def _display(value: Any, path: str | None, secret: bool) -> str | None:
    if value is MISSING:
        return None
    if path is None:
        return "present"
    if path.startswith("code:"):
        return f"<{len(str(value).splitlines())} lines>"
    if secret:
        return MASK
    text = value if isinstance(value, str) else json.dumps(value, default=str, sort_keys=True)
    return text if len(text) <= 200 else text[:197] + "..."


def _placeholders(raw: Any) -> set[str]:
    return set(PLACEHOLDER_RE.findall(raw)) if isinstance(raw, str) else set()


def _category(rtype: str, path: str | None) -> str:
    if path is None:
        return "resource"
    if path.startswith("code:"):
        return "source_code"
    segs = re.findall(r"[A-Za-z_][A-Za-z0-9_]*", path)
    if rtype == "containers" and "properties" in segs and "type" in segs:
        return "breaking"
    if any(s in DEPENDENCY_SEGMENTS for s in segs):
        return "dependency"
    return "value"


def _override_reason(overrides: list[dict], src: str, tgt: str, rtype: str, ident: str,
                     path: str | None) -> str | None:
    for o in overrides:
        forward = o["source"] in ("*", src) and o["target"] in ("*", tgt)
        reverse = o["source"] in ("*", tgt) and o["target"] in ("*", src)
        if not (forward or reverse):
            continue
        if o["resource_type"] not in ("*", rtype) or o["resource_id"] not in ("*", ident):
            continue
        prop = o["property"]
        if prop not in ("*", ""):
            if path is None or not (path == prop or path.startswith(prop + ".") or path.startswith(prop + "[")):
                continue
        return o["reason"]
    return None


def _severity(cls: str, cat: str, tv: Any) -> str:
    if cls == "expected":
        return "info"
    if cat == "breaking":
        return "critical"
    if cat == "dependency" and tv is MISSING:
        return "critical"
    return "warning"


def _make_diff(src: EnvModel, tgt: EnvModel, rtype: str, ident: str, path: str | None,
               change: str, sv: Any, tv: Any, cls: str, basis: str, cat: str,
               detail: str | None = None) -> dict:
    raw_names: set[str] = set()
    if path is not None and not path.startswith("code:"):
        raw_names = _placeholders(src.raw.get((rtype, ident), {}).get(path)) | _placeholders(
            tgt.raw.get((rtype, ident), {}).get(path))
    secret = bool(path) and (is_secret_path(path) or any(SECRET_KEY_RE.search(n) for n in raw_names))
    return {
        "source_env": src.key,
        "target_env": tgt.key,
        "resource_type": rtype,
        "resource_id": ident,
        "path": path,
        "change": change,
        "source_value": _display(sv, path, secret),
        "target_value": _display(tv, path, secret),
        "classification": cls,
        "basis": basis,
        "category": cat,
        "severity": _severity(cls, cat, tv),
        "detail": detail,
    }


def _classify_value(src: EnvModel, tgt: EnvModel, others: list[EnvModel], rtype: str, ident: str,
                    path: str, sv: Any, tv: Any, overrides: list[dict]) -> tuple[str, str]:
    reason = _override_reason(overrides, src.key, tgt.key, rtype, ident, path)
    if reason is not None:
        return "expected", f"Developer override: {reason}"

    s_raw = src.raw.get((rtype, ident), {}).get(path)
    t_raw = tgt.raw.get((rtype, ident), {}).get(path)
    if not path.startswith("code:") and isinstance(s_raw, str) and s_raw == t_raw and PLACEHOLDER_RE.search(s_raw):
        names = sorted(_placeholders(s_raw))
        undefined = [n for n in names if n not in src.variables or n not in tgt.variables]
        if undefined:
            return "unclassified", f"Unresolved Toolkit variable(s): {', '.join(undefined)}"
        return "expected", f"Toolkit variable(s) {', '.join(names)} differ between {src.key} and {tgt.key}"

    unresolved = sorted({n for side, raw in ((src, s_raw), (tgt, t_raw))
                         for n in _placeholders(raw) if n not in side.variables})
    if unresolved:
        return "unclassified", f"Unresolved Toolkit variable(s): {', '.join(unresolved)}"

    for other in others:
        if ident not in other.identities.get(rtype, set()):
            continue  # an environment without the resource is no evidence
        ov = other.flat.get((rtype, ident), {}).get(path, MISSING)
        if _same(ov, sv) and not _same(ov, tv):
            return "unexpected", f"{other.key} agrees with {src.key}; {tgt.key} differs"
        if _same(ov, tv) and not _same(ov, sv):
            return "unexpected", f"{other.key} agrees with {tgt.key}; {src.key} differs"
    return "unclassified", "No Toolkit variable, override or other environment explains this difference"


def compare_config(src: EnvModel, tgt: EnvModel, cfg: ProjectConfig) -> list[dict]:
    """Differences in config.<env>.yaml itself: environment identity, selected modules, variables."""
    out: list[dict] = []
    if src.selected is None or tgt.selected is None:
        return out  # folder layout: there is no config.<env>.yaml to compare

    def add(path: str, sv: Any, tv: Any, cls: str, basis: str) -> None:
        change = ("property_only_in_source" if tv is MISSING else
                  "property_only_in_target" if sv is MISSING else "value_modified")
        out.append(_make_diff(src, tgt, "environment", "config", path, change, sv, tv, cls, basis, "value"))

    def override(path: str) -> str | None:
        return _override_reason(cfg.overrides, src.key, tgt.key, "environment", "config", path)

    for key in sorted(set(src.environment) | set(tgt.environment)):
        sv = src.environment.get(key, MISSING)
        tv = tgt.environment.get(key, MISSING)
        if _same(sv, tv):
            continue
        path = f"environment.{key}"
        if (reason := override(path)) is not None:
            add(path, sv, tv, "expected", f"Developer override: {reason}")
        elif sv is MISSING or tv is MISSING:
            add(path, sv, tv, "unclassified", f"{key} is set in only one environment")
        else:
            add(path, sv, tv, "expected", f"{key} identifies each environment; {src.key} and {tgt.key} differ by design")

    for module in sorted(src.selected ^ tgt.selected):
        in_src = module in src.selected
        path = f"selected.{module}"
        sv = True if in_src else MISSING
        tv = MISSING if in_src else True
        present, absent = (src, tgt) if in_src else (tgt, src)
        if (reason := override(path)) is not None:
            add(path, sv, tv, "expected", f"Developer override: {reason}")
        else:
            add(path, sv, tv, "expected",
                f"module '{module}' is selected in {present.key} only (config.{absent.key}.yaml); "
                f"its resources are not deployed to {absent.key}")

    for name in sorted(set(src.variables) | set(tgt.variables)):
        sv = src.variables.get(name, MISSING)
        tv = tgt.variables.get(name, MISSING)
        if _same(sv, tv):
            continue
        path = f"variables.{name}"
        if (reason := override(path)) is not None:
            add(path, sv, tv, "expected", f"Developer override: {reason}")
        elif sv is MISSING or tv is MISSING:
            present = src.key if sv is not MISSING else tgt.key
            add(path, sv, tv, "unclassified", f"variable is defined in {present} only")
        else:
            add(path, sv, tv, "expected", f"Toolkit variable '{name}' is set per environment and differs between {src.key} and {tgt.key}")
    return out


_FILE_QUALIFIER_RE = re.compile(r" \((modules/[^()]*\.ya?ml)\)$")


def _git_identities_for_live(m: EnvModel) -> dict[str, set[str]]:
    """Toolkit-file identities as CDF names them, to match the live inventory.

    A '*.space.yaml' file under data_models is a CDF space (identified by its space name), and two
    files with the same name are qualified by file in the model; CDF has one name for each.
    """
    out: dict[str, set[str]] = {}
    for (rtype, ident), item in m.items.items():
        if (rtype, ident) in m.space_keys and isinstance(item.get("space"), str):
            out.setdefault("spaces", set()).add(item["space"])
        else:
            out.setdefault(rtype, set()).add(_FILE_QUALIFIER_RE.sub("", ident))
    return out


def compare_live(m: EnvModel, cfg: ProjectConfig) -> list[dict]:
    """Toolkit files (Git) against the live CDF project of one environment. Read-only."""
    live = m.live
    if live is None:
        return []
    from cdf_live import LIVE_ONLY_EXCLUDED, LIVE_TYPES

    def row(rtype: str, ident: str, change: str, sv: Any, tv: Any, cls: str, basis: str) -> dict:
        return {"source_env": m.key, "target_env": f"{m.key} (live CDF)", "resource_type": rtype,
                "resource_id": ident, "path": None, "change": change,
                "source_value": _display(sv, None, False), "target_value": _display(tv, None, False),
                "classification": cls, "basis": basis, "category": "live", "detail": None,
                "severity": _severity(cls, "live", tv)}

    out: list[dict] = []
    # Every type that was listed live, even one the Toolkit files do not define (live-only resources).
    for rtype in [t for t in LIVE_TYPES if t in live.read
                  and (cfg.resource_types is None or t in cfg.resource_types)]:
        git_ids = _git_identities_for_live(m).get(rtype, set())
        live_ids = live.identities.get(rtype, set())
        for ident in sorted(git_ids - live_ids):
            out.append(row(rtype, ident, "defined_in_git_not_in_live", True, MISSING, "unexpected",
                           f"defined in the Toolkit files for {m.key} but not found in the live CDF project "
                           "(not deployed, or deleted in CDF)"))
        if rtype in LIVE_ONLY_EXCLUDED:
            continue
        for ident in sorted(live_ids - git_ids):
            out.append(row(rtype, ident, "live_not_in_git", MISSING, True, "unexpected",
                           "exists in the live CDF project but not in the Toolkit files "
                           "(created by hand, or removed from the code)"))
    return out


def compare_pair(models: dict[str, EnvModel], src_key: str, tgt_key: str, cfg: ProjectConfig) -> list[dict]:
    src, tgt = models[src_key], models[tgt_key]
    others = [m for k, m in models.items() if k not in (src_key, tgt_key)]
    out: list[dict] = compare_config(src, tgt, cfg)
    for rtype in compare_types(models, cfg):
        s_ids = src.identities.get(rtype, set())
        t_ids = tgt.identities.get(rtype, set())
        for ident in sorted(s_ids | t_ids):
            in_s, in_t = ident in s_ids, ident in t_ids
            if in_s != in_t:
                present, absent = (src, tgt) if in_s else (tgt, src)
                change = "resource_missing_in_target" if in_s else "resource_extra_in_target"
                agreeing = [o.key for o in others if ident in o.identities.get(rtype, set())]
                module = present.item_module.get((rtype, ident))
                reason = _override_reason(cfg.overrides, src_key, tgt_key, rtype, ident, None)
                if reason is not None:
                    cls, basis = "expected", f"Developer override: {reason}"
                elif module and absent.selected is not None and module not in absent.selected:
                    cls, basis = "expected", (f"module '{module}' is not selected in {absent.key} "
                                              f"(config.{absent.key}.yaml)")
                elif agreeing:
                    cls, basis = "unexpected", f"{', '.join(agreeing)} define(s) this resource; {absent.key} does not"
                else:
                    cls, basis = "unclassified", f"Only {present.key} defines this resource; no authoritative basis"
                out.append(_make_diff(src, tgt, rtype, ident, None, change,
                                      True if in_s else MISSING, True if in_t else MISSING,
                                      cls, basis, "resource"))
                continue
            if not in_s:
                continue
            s_flat = src.flat.get((rtype, ident), {})
            t_flat = tgt.flat.get((rtype, ident), {})
            for path in sorted(set(s_flat) | set(t_flat)):
                sv = s_flat.get(path, MISSING)
                tv = t_flat.get(path, MISSING)
                if _same(sv, tv):
                    continue
                if path.startswith("code:"):
                    change = ("code_file_only_in_source" if tv is MISSING else
                              "code_file_only_in_target" if sv is MISSING else "code_file_modified")
                else:
                    change = ("property_only_in_source" if tv is MISSING else
                              "property_only_in_target" if sv is MISSING else "value_modified")
                cls, basis = _classify_value(src, tgt, others, rtype, ident, path, sv, tv, cfg.overrides)
                detail = None
                if path.startswith("code:") and sv is not MISSING and tv is not MISSING:
                    detail = unified_code_diff(path, str(sv), str(tv))
                cat = _category(rtype, path)
                if cat == "breaking" and change != "value_modified":
                    cat = "value"  # a property added/removed on one side is not a type change
                out.append(_make_diff(src, tgt, rtype, ident, path, change, sv, tv, cls, basis, cat, detail))
    return out


def mask_code_text(text: str) -> str:
    return CODE_SECRET_RE.sub(lambda m: m.group(1) + m.group(2) + MASK, text)


def unified_code_diff(path: str, src_text: str, tgt_text: str) -> str:
    name = path[len("code:"):]
    lines = difflib.unified_diff(
        mask_code_text(src_text).splitlines(), mask_code_text(tgt_text).splitlines(),
        fromfile=f"source/{name}", tofile=f"target/{name}", lineterm="",
    )
    return "\n".join(lines)


# --------------------------------------------------------------------------- readiness

def _references(node: Any, parent: str | None = None):
    if isinstance(node, dict):
        if parent in REF_KEYS and isinstance(node.get("space"), str) and isinstance(node.get("externalId"), str):
            if parent != "destination" or node.get("type") == "view":
                yield REF_KEYS[parent], node["space"], node["externalId"], node.get("version")
        for k, v in node.items():
            yield from _references(v, str(k))
    elif isinstance(node, list):
        for v in node:
            yield from _references(v, parent)


def _exists(model: EnvModel, rtype: str, space: str, ext: str, version: Any) -> bool:
    bucket = model.identities.get(rtype, set())
    base = f"{space}/{ext}"
    if version not in (None, ""):
        return f"{base}/{version}" in bucket
    return any(i == base or i.startswith(base + "/") for i in bucket)


def readiness(models: dict[str, EnvModel], src_key: str, tgt_key: str, diffs: list[dict],
              cfg: ProjectConfig, validation: dict, src_validation: dict | None = None,
              live_keys: set[str] | None = None) -> dict:
    src, tgt = models[src_key], models[tgt_key]
    findings: list[dict] = []

    def add(sev: str, cat: str, env: str, rtype: str | None, rid: str | None, msg: str) -> None:
        findings.append({"severity": sev, "category": cat, "environment": env,
                         "resource_type": rtype, "resource_id": rid, "message": msg})

    for model, sev in ((tgt, "critical"), (src, "warning")):
        for (rtype, rid), names in sorted(model.unresolved.items()):
            if names:
                add(sev, "unresolved-variable", model.key, rtype, rid,
                    f"Toolkit variable(s) not defined in {model.key}: {', '.join(sorted(names))}")

    for model in (tgt, src):
        for (rtype, rid), item in sorted(model.items.items()):
            for ref_type, space, ext, version in _references(item):
                if space.startswith(EXTERNAL_SPACE_PREFIXES) or _exists(model, ref_type, space, ext, version):
                    continue
                label = f"{ref_type} {space}/{ext}" + (f"/{version}" if version else "")
                if model is tgt:
                    if _exists(src, ref_type, space, ext, version):
                        add("info", "deployment-sequence", model.key, rtype, rid,
                            f"Depends on {label}, which exists only in {src_key}: create it first")
                    else:
                        add("critical", "dangling-reference", model.key, rtype, rid,
                            f"References {label}, which is not defined in {model.key} or {src_key}")
                else:
                    add("warning", "dangling-reference", model.key, rtype, rid,
                        f"References {label}, which is not defined in {model.key}")

    for d in diffs:
        if d["category"] == "breaking" and d["classification"] != "expected":
            add("critical", "breaking-change", tgt_key, d["resource_type"], d["resource_id"],
                f"Breaking change at {d['path']}: {d['source_value']} -> {d['target_value']} ({d['basis']})")
        elif d["change"] == "resource_extra_in_target":
            add("info", "potentially-destructive", tgt_key, d["resource_type"], d["resource_id"],
                "Exists only in target; re-syncing target from source would remove it")

    if tgt.env_refs:
        add("info", "environment-variables", tgt_key, None, None,
            "Deployment needs environment variables (names only, values not read): "
            + ", ".join(sorted(tgt.env_refs)))
    if live_keys is None:
        add("info", "unverified", tgt_key, None, None,
            "Required CDF permissions were not verified: this offline run does not call CDF")
        add("info", "unverified", tgt_key, None, None,
            "Live CDF resources were not read: only Toolkit files were compared")
    else:
        add("info", "unverified", tgt_key, None, None,
            "CDF permissions beyond read access were not verified: live reads only list resources")
        for key in sorted(live_keys):
            add("info", "live-read", key, None, None,
                "Live CDF resources listed (read-only) and compared with the Toolkit files")
    for env_key, result in ((tgt_key, validation), (src_key, src_validation or {})):
        if not result:
            continue
        if result.get("status") == "not_run":
            # Say so in the report: a skipped dry run must never look like a passed one.
            add("info", "native-validation", env_key, None, None,
                f"Native Toolkit dry run not run: {result.get('detail', 'disabled')}")
            continue
        for f in result.get("findings", []):
            add(f["severity"], f["category"], env_key, None, None, f"Toolkit: {f['message']}")
        if result.get("status") not in ("passed",) and not result.get("findings"):
            add("info", "native-validation", env_key, None, None,
                f"Native Toolkit validation {result.get('status')}: {result.get('detail', '')}")

    return {"findings": findings, "sequence": deployment_sequence(src, tgt, diffs, cfg)}


def deployment_sequence(src: EnvModel, tgt: EnvModel, diffs: list[dict], cfg: ProjectConfig) -> list[dict]:
    steps: list[dict] = []
    changed = {(d["resource_type"], d["resource_id"]) for d in diffs
               if d["classification"] != "expected" and d["category"] != "resource"}
    for rtype in compare_types({src.key: src, tgt.key: tgt}, cfg):
        s_ids = src.identities.get(rtype, set())
        t_ids = tgt.identities.get(rtype, set())
        for ident in sorted(s_ids - t_ids):
            steps.append({"resource_type": rtype, "resource_id": ident, "action": "create_in_target"})
        for ident in sorted(s_ids & t_ids):
            if (rtype, ident) in changed:
                steps.append({"resource_type": rtype, "resource_id": ident, "action": "update_in_target"})
        for ident in sorted(t_ids - s_ids):
            steps.append({"resource_type": rtype, "resource_id": ident, "action": "review_only_in_target"})
    for n, step in enumerate(steps, 1):
        step["order"] = n
    return steps


# --------------------------------------------------------------------------- acquisition

def acquire(cfg: ProjectConfig, env: EnvConfig, reader: GitReader | None,
            ref: str | None) -> tuple[str, str | None, dict[str, str], list[str]]:
    prefix = "/".join(p for p in (cfg.config_root, env.folder) if p)
    if cfg.source_type == "local":
        root = cfg.source_path / prefix if prefix else cfg.source_path
        if not root.is_dir():
            raise ToolError(f"Environment folder not found for '{env.key}'", 2)
        files, problems = read_tree_from_disk(root)
        return "working tree", None, files, problems
    chosen = ref or env.ref or cfg.ref
    assert reader is not None
    sha = reader.resolve(chosen)
    files, problems = reader.read_tree(sha, prefix)
    if not files:
        raise ToolError(f"No files for environment '{env.key}' at {chosen} (folder '{prefix}')", 2)
    return chosen, sha, files, problems


def load_models(cfg: ProjectConfig, required: list[str], ref: str | None, offline: bool) -> tuple[dict, list[str], GitReader | None]:
    reader = None
    if cfg.source_type == "git":
        reader = GitReader(cfg.repo or "", cfg.cache_dir)
        reader.ensure_mirror(refresh=not offline)
    models: dict[str, EnvModel] = {}
    notes: list[str] = []
    tree_cache: dict[str, tuple[str, str | None, dict[str, str], list[str]]] = {}
    for env in cfg.environments:
        try:
            if cfg.layout == "toolkit":
                label, sha, files, problems = acquire_toolkit_tree(cfg, env, reader, ref, tree_cache)
                models[env.key] = build_toolkit_model(env.key, files, cfg, label, sha, problems)
            else:
                label, sha, files, problems = acquire(cfg, env, reader, ref)
                models[env.key] = build_model(env.key, label, sha, files, cfg, problems)
        except ToolError as exc:
            if env.key in required:
                raise
            notes.append(f"{env.key} not loaded ({exc}); comparisons involving it are limited")
    return models, notes, reader


def acquire_toolkit_tree(cfg: ProjectConfig, env: EnvConfig, reader: GitReader | None, ref: str | None,
                         cache: dict) -> tuple[str, str | None, dict[str, str], list[str]]:
    """Toolkit layout: the whole config root (modules and every config.<env>.yaml) at one ref."""
    if cfg.source_type == "local":
        root = cfg.source_path / cfg.config_root if cfg.config_root else cfg.source_path
        if "working tree" not in cache:
            if not root.is_dir():
                raise ToolError(f"Project folder not found: {root}", 2)
            files, problems = read_tree_from_disk(root)
            cache["working tree"] = ("working tree", None, files, problems)
        return cache["working tree"]
    chosen = ref or env.ref or cfg.ref
    if chosen not in cache:
        assert reader is not None
        sha = reader.resolve(chosen)
        files, problems = reader.read_tree(sha, cfg.config_root)
        cache[chosen] = (chosen, sha, files, problems)
    return cache[chosen]


# --------------------------------------------------------------------------- native validation

NATIVE_NOISE_RE = re.compile(
    r"No \.env file|Overriding environment variables|usage information|acknowledge and agree|"
    r"collect opt-|crash reports|functions that are relevant|information run",
    re.I)
NATIVE_HEADER_RE = re.compile(r"^(ERROR|WARNING)\b\s*(\[[A-Z]+\])?\s*(\([A-Za-z]+\))?:?\s*(.*)$")
NATIVE_ENV_MISSING_RE = re.compile(r"environment variable.*(not set|not found|missing)|No '[^']*' environment variable", re.I)
NATIVE_ENV_MISMATCH_RE = re.compile(r"mismatch", re.I)


def parse_native_output(text: str) -> list[dict]:
    """Turn Cognite Toolkit CLI output into findings.

    ERROR lines become critical findings, WARNING lines warnings. Missing environment
    variables on the machine that runs the check are reported as info (they are a
    setup gap, not a project defect). Continuation lines are attached to their header.
    """
    findings: list[dict] = []
    current: dict | None = None
    for raw in text.splitlines():
        line = raw.strip().strip("│┃┌┐└┘─━").strip()
        if not line or NATIVE_NOISE_RE.search(line):
            current = None if not line else current
            continue
        m = NATIVE_HEADER_RE.match(line)
        if m:
            level, message = m.group(1), m.group(4).strip()
            current = {"level": level, "header": message, "message": message}
            findings.append(current)
        elif current is not None and not line.startswith(("INFO", "Traceback")):
            current["message"] = (current["message"] + " " + line).strip()
    out: list[dict] = []
    seen: set[str] = set()
    for f in findings:
        msg = redact(f["message"])[:500]
        if not msg or msg in seen:
            continue
        seen.add(msg)
        # Classify from the header line only: continuation text can mention other things.
        if NATIVE_ENV_MISSING_RE.search(f["header"]):
            sev, cat = "info", "environment-variables"  # setup gap on this machine, not a project defect
        elif NATIVE_ENV_MISMATCH_RE.search(f["header"]) and "CDF_PROJECT" in msg:
            sev, cat = "warning", "environment-variables"
        elif f["level"] == "ERROR":
            sev, cat = "critical", "native-validation"
        else:
            sev, cat = "warning", "native-validation"
        out.append({"severity": sev, "category": cat, "message": msg})
    return out


def run_native_validation(cfg: ProjectConfig, env_key: str, reader: GitReader | None, sha: str | None,
                          runner: Callable[..., subprocess.CompletedProcess] | None = None,
                          project: str | None = None) -> dict:
    """Run the Toolkit's own build for one environment on a temporary copy (read-only)."""
    if not cfg.native_enabled:
        return {"status": "not_run", "detail": "disabled in config", "findings": []}
    exe = shutil.which(cfg.native_command[0])
    if not exe:
        return {"status": "not_verified", "detail": f"'{cfg.native_command[0]}' not found on PATH",
                "findings": []}
    argv = [exe] + [a.replace("{env}", env_key) for a in cfg.native_command[1:]]
    # The Toolkit prints Unicode (box drawing); decode as UTF-8 so Windows code pages cannot crash the run.
    # The Toolkit checks CDF_PROJECT against this environment's config, so set it per environment.
    env = dict(os.environ)
    if project:
        env["CDF_PROJECT"] = project
    runner = runner or (lambda a, cwd, env: subprocess.run(
        a, cwd=cwd, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=900, stdin=subprocess.DEVNULL))
    tmp = Path(tempfile.mkdtemp(prefix="cdf_validate_"))
    try:
        # The Toolkit must run in the folder that holds cdf.toml (native_root); that folder is
        # exported (git) or copied (local) to the temp area, so the project is never built in place.
        if cfg.source_type == "git":
            if reader is None or sha is None:
                return {"status": "not_verified", "detail": "no git revision to validate", "findings": []}
            reader.export_tree(sha, cfg.native_root, tmp)
            tmp_root = tmp / cfg.native_root if cfg.native_root else tmp
        else:
            src = cfg.source_path / cfg.native_root if cfg.native_root else cfg.source_path
            shutil.copytree(src, tmp / "project", dirs_exist_ok=True,
                            ignore=shutil.ignore_patterns(".git", ".cache", "build", "governance_reports",
                                                          "logs", "__pycache__", ".venv", "venv"))
            tmp_root = tmp / "project"
        proc = runner(argv, cwd=tmp_root, env=env)
        text = redact((proc.stdout or "") + "\n" + (proc.stderr or ""))
        findings = parse_native_output(text)
        status = "passed" if proc.returncode == 0 else "failed"
        if status == "failed" and not findings:
            tail = next((ln.strip() for ln in reversed(text.splitlines())
                         if ln.strip() and not NATIVE_NOISE_RE.search(ln)), "")
            findings.append({"severity": "critical", "category": "native-validation",
                             "message": f"Toolkit build failed without a parsed message: {tail[:300]}"})
        return {"status": status, "detail": text.strip()[-500:], "findings": findings}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------------- orchestration

def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _summary(models: dict, src_key: str, tgt_key: str, diffs: list[dict], ready: dict) -> dict:
    by_cls = {"expected": 0, "unexpected": 0, "unclassified": 0}
    by_sev = {"critical": 0, "warning": 0, "info": 0}
    for d in diffs:
        by_cls[d["classification"]] += 1
        by_sev[d["severity"]] += 1
    rs = {"critical": 0, "warning": 0, "info": 0}
    for f in ready["findings"]:
        rs[f["severity"]] += 1
    return {
        "source": src_key,
        "target": tgt_key,
        "resources_in_source": sum(len(v) for v in models[src_key].identities.values()),
        "resources_in_target": sum(len(v) for v in models[tgt_key].identities.values()),
        "differences_total": len(diffs),
        "by_classification": by_cls,
        "by_severity": by_sev,
        "readiness_by_severity": rs,
    }


def read_live_envs(models: dict[str, EnvModel], keys: list[str], cfg: ProjectConfig,
                   cache: dict | None) -> None:
    """Read each environment's live CDF project (read-only). Failures are recorded, never raised."""
    from cdf_live import LiveInventory, credentials_for, fetch_inventory, make_client

    for key in keys:
        m = models[key]
        if cache is not None and key in cache:
            m.live = cache[key]
            continue
        creds, reason = credentials_for(key)
        if creds is None:
            inv = LiveInventory(problems=[f"live CDF not read: {reason}"])
        elif not m.project:
            inv = LiveInventory(problems=[f"live CDF not read: environment.project is not set in config.{key}.yaml"])
        else:
            try:
                inv = fetch_inventory(make_client(m.project, creds))
            except ImportError:
                inv = LiveInventory(problems=["live CDF not read: cognite-sdk is not installed (pip install cognite-sdk)"])
            except Exception as exc:  # e.g. token request refused; never echo credentials
                inv = LiveInventory(problems=[f"live CDF not read ({type(exc).__name__}); "
                                              "check the service principal and the project name"])
        m.live = inv
        if cache is not None:
            cache[key] = inv


def run_comparison(cfg: ProjectConfig, src_key: str, tgt_key: str, *, ref: str | None = None,
                   offline: bool = False, native: bool = True,
                   runner: Callable | None = None, user: str | None = None,
                   command: str = "run", native_cache: dict | None = None,
                   live: bool = False, live_cache: dict | None = None) -> dict:
    if src_key == tgt_key:
        raise ToolError("Source and target environments must differ", 1)
    cfg.env(src_key)
    cfg.env(tgt_key)
    if ref and cfg.source_type == "local":
        raise ToolError("--ref applies only to git sources", 1)
    if native is False:
        cfg.native_enabled = False

    started = time.monotonic()
    started_at = _utc_now()
    run_id = f"{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}_{src_key}_vs_{tgt_key}_{uuid.uuid4().hex[:6]}"
    event: dict[str, Any] = {
        "run_id": run_id, "started_utc": started_at, "user": user or getpass.getuser(),
        "tool_version": TOOL_VERSION, "command": command, "project": cfg.name,
        "source_type": cfg.source_type, "repo": redact(cfg.repo or "") or None,
        "source": src_key, "target": tgt_key, "status": "error",
    }
    try:
        models, notes, reader = load_models(cfg, [src_key, tgt_key], ref, offline)
        event["refs"] = {k: {"label": m.label, "sha": m.sha} for k, m in models.items()}
        diffs = compare_pair(models, src_key, tgt_key, cfg)
        if live:
            read_live_envs(models, [src_key, tgt_key], cfg, live_cache)
            diffs += [d for k in (src_key, tgt_key) for d in compare_live(models[k], cfg)]
        def _validate(env_key: str) -> dict:
            # Each environment is built once per run; pairs reuse the cached result.
            if native_cache is not None and env_key in native_cache:
                return native_cache[env_key]
            result = run_native_validation(cfg, env_key, reader, models[env_key].sha, runner,
                                           project=models[env_key].project)
            if native_cache is not None:
                native_cache[env_key] = result
            return result

        validation = _validate(tgt_key)
        src_validation = _validate(src_key)
        live_ok = None
        if live:
            live_ok = {k for k in (src_key, tgt_key) if models[k].live is not None and models[k].live.read}
        ready = readiness(models, src_key, tgt_key, diffs, cfg, validation, src_validation, live_keys=live_ok)
        if live:
            for k in (src_key, tgt_key):
                for problem in (models[k].live.problems if models[k].live else []):
                    ready["findings"].append({"severity": "warning", "category": "live-read", "environment": k,
                                              "resource_type": None, "resource_id": None, "message": problem})
        summary = _summary(models, src_key, tgt_key, diffs, ready)
        report = {
            "run": {"run_id": run_id, "started_utc": started_at, "user": event["user"],
                    "tool_version": TOOL_VERSION, "project": cfg.name, "source_type": cfg.source_type,
                    "repo": event["repo"], "source": src_key, "target": tgt_key},
            "environments": {k: {"label": m.label, "sha": m.sha, "variable_names": sorted(m.variables),
                                 "parse_problems": m.problems} for k, m in models.items()},
            "notes": notes,
            "summary": summary,
            "differences": diffs,
            "readiness": ready["findings"],
            "sequence": ready["sequence"],
            "native_validation": validation,
            "unverified": [f["message"] for f in ready["findings"] if f["category"] == "unverified"],
        }
        out_dir = cfg.output_dir / run_id
        files = write_reports(report, out_dir)
        event.update({"status": "ok", "counts": summary["by_classification"],
                      "severity": summary["by_severity"], "native_validation": validation["status"],
                      "outputs": [str(p) for p in files]})
        report["outputs"] = [str(p) for p in files]
        return report
    except ToolError as exc:
        event["error"] = redact(str(exc))
        raise
    finally:
        event["duration_s"] = round(time.monotonic() - started, 2)
        audit(event, cfg.audit_log)


# --------------------------------------------------------------------------- outputs

DIFF_COLUMNS = ["source_env", "target_env", "resource_type", "resource_id", "path", "change",
                "source_value", "target_value", "classification", "severity", "category", "basis"]


def write_reports(report: dict, out_dir: Path) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    written = []
    json_path = out_dir / "comparison.json"
    json_path.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    written.append(json_path)

    csv_path = out_dir / "differences.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=DIFF_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        for row in report["differences"]:
            writer.writerow({k: "" if row.get(k) is None else row.get(k) for k in DIFF_COLUMNS})
    written.append(csv_path)

    ready_path = out_dir / "readiness.csv"
    with ready_path.open("w", newline="", encoding="utf-8") as fh:
        cols = ["severity", "category", "environment", "resource_type", "resource_id", "message"]
        writer = csv.DictWriter(fh, fieldnames=cols)
        writer.writeheader()
        for row in report["readiness"]:
            writer.writerow({k: row.get(k) or "" for k in cols})
    written.append(ready_path)

    try:
        import openpyxl  # noqa: WPS433 (optional dependency)
    except ImportError:
        return written
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Summary"
    s = report["summary"]
    rows = [("Project", report["run"]["project"]), ("Run ID", report["run"]["run_id"]),
            ("Source", s["source"]), ("Target", s["target"]),
            ("Differences", s["differences_total"]),
            ("Expected", s["by_classification"]["expected"]),
            ("Unexpected", s["by_classification"]["unexpected"]),
            ("Unclassified", s["by_classification"]["unclassified"]),
            ("Critical", s["by_severity"]["critical"]), ("Warning", s["by_severity"]["warning"]),
            ("Info", s["by_severity"]["info"]),
            ("Native validation", report["native_validation"]["status"])]
    ws.append(["Item", "Value"])
    for r in rows:
        ws.append(list(r))
    ws.append([])
    ws.append(["Not verified"])
    for line in report["unverified"]:
        ws.append([line])
    _sheet(wb, "Differences", DIFF_COLUMNS, report["differences"])
    _sheet(wb, "Readiness", ["severity", "category", "environment", "resource_type", "resource_id", "message"],
           report["readiness"])
    _sheet(wb, "Sequence", ["order", "resource_type", "resource_id", "action"], report["sequence"])
    code_rows = [d for d in report["differences"] if d.get("detail")]
    _sheet(wb, "Source_Code", ["resource_type", "resource_id", "path", "detail"],
           [{"resource_type": d["resource_type"], "resource_id": d["resource_id"],
             "path": d["path"], "detail": d["detail"]} for d in code_rows])
    xlsx = out_dir / "comparison.xlsx"
    wb.save(xlsx)
    written.append(xlsx)
    return written


def _sheet(wb, title: str, columns: list[str], rows: list[dict]) -> None:
    ws = wb.create_sheet(title)
    ws.append(columns)
    for r in rows:
        ws.append([_cell(r.get(c)) for c in columns])


def _cell(value: Any) -> Any:
    if value is None:
        return ""
    if isinstance(value, (int, float, bool)):
        return value
    text = str(value)
    # Excel cannot hold control characters; strip them defensively.
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text)[:32000]


def audit(event: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    event = dict(event, finished_utc=_utc_now())
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(event, default=str, sort_keys=True) + "\n")


# --------------------------------------------------------------------------- CLI

class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # usage errors exit 1 (not argparse's 2)
        self.print_usage(sys.stderr)
        self.exit(1, f"ERROR: {message}\n")


def build_parser() -> argparse.ArgumentParser:
    p = _Parser(prog="cdf_env_compare",
                description="Read-only CDF environment comparison and deployment readiness.")
    sub = p.add_subparsers(dest="command", required=True)

    envs = sub.add_parser("envs", help="list configured environments")
    envs.add_argument("--config", required=True, type=Path)

    run = sub.add_parser("run", help="compare two environments, or all pairs")
    run.add_argument("--config", required=True, type=Path)
    run.add_argument("--source", help="source environment key")
    run.add_argument("--target", help="target environment key")
    run.add_argument("--all", action="store_true", help="compare every unordered pair of environments")
    run.add_argument("--ref", help="git branch, tag or commit to use for all environments (git sources)")
    run.add_argument("--offline", action="store_true", help="use the cached repository copy; no fetch")
    run.add_argument("--no-native", action="store_true", help="skip native Toolkit validation")
    run.add_argument("--live", action="store_true",
                     help="also list live CDF resources (read-only; needs CDF_<ENV>_CLIENT_ID/_SECRET and IDP_TOKEN_URL)")
    run.add_argument("--fail-on-critical", action="store_true",
                     help="exit 3 if critical findings exist (for CI); default is to report only")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        cfg = load_config(args.config)
        if args.command == "envs":
            for e in cfg.environments:
                ref = e.ref or cfg.ref if cfg.source_type == "git" else "working tree"
                print(f"{e.key:<14} {e.display_name:<20} folder={e.folder:<16} ref={ref}")
            return 0

        if args.all:
            pairs = list(itertools.combinations([e.key for e in cfg.environments], 2))
        else:
            if not args.source or not args.target:
                raise ToolError("Provide --source and --target, or --all", 1)
            pairs = [(args.source, args.target)]

        critical_total = 0
        live_cache: dict = {}  # each environment is listed once, however many pairs use it
        for src, tgt in pairs:
            report = run_comparison(cfg, src, tgt, ref=args.ref, offline=args.offline,
                                    native=not args.no_native, command="run",
                                    live=args.live, live_cache=live_cache)
            s = report["summary"]
            crit = s["by_severity"]["critical"] + s["readiness_by_severity"]["critical"]
            critical_total += crit
            print(f"{src} -> {tgt}: {s['differences_total']} differences "
                  f"(expected {s['by_classification']['expected']}, "
                  f"unexpected {s['by_classification']['unexpected']}, "
                  f"unclassified {s['by_classification']['unclassified']}); "
                  f"critical findings {crit} (differences and readiness)")
            for n in report["notes"]:
                print(f"  note: {n}")
            for f in report["outputs"]:
                print(f"  wrote {f}")
        if args.fail_on_critical and critical_total:
            return 3
        return 0
    except ToolError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return exc.exit_code


if __name__ == "__main__":
    sys.exit(main())
