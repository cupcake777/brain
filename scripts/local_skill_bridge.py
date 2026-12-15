#!/usr/bin/env python3
"""Local private skills inventory + usage bridge for the Brain skill registry.

Single-shot CLI (systemd-timer friendly) that connects one agent host's local
Hermes profile to the private skill registry (``hermes.skill_registry``)
under ``sync_root``:

* **inventory** — scan ``--skills-root`` for skill directories (a directory
  whose direct child ``SKILL.md`` carries YAML frontmatter), mirror the FULL
  file tree (``references/``, ``assets/``, ``scripts/``, ...) into the
  registry as immutable revisions.  Unchanged content never creates a
  revision.  A registry revision that advanced since the last sync (a manual
  Brain edit) is never overwritten while local content also changed — the
  conflict is reported instead.  After a skill's local tree matches the
  registry's current revision, this agent's installation is registered.
* **usage** — read ``--state-db`` (Hermes conversation SQLite, strictly
  read-only, ``mode=ro`` URI), join assistant ``skill_view`` tool calls with
  their tool-result rows (by ``tool_call_id``, falling back to the
  ``tool_call_uids`` map), and record ``kind='read'`` usage events.  A call
  counts as *completed* only when a result proves success (JSON
  ``{"success": true}`` or the legacy text ``[skill_view] name=...`` form);
  calls whose result cannot be found are recorded as read *requests*;
  failed calls are not recorded.  ``skill_view`` is a read — it is never
  reported as ``execute``.

Provenance is explicit and honest: skills are attributed only through an
optional JSON ownership map (``--ownership-map``, format below).  A skill
absent from the map is published as ``kind="external"`` with
``source="local-installed:unverified"`` — never silently ``"owned"``.

Skipped content is reported, never silent: dot-directories, cache trees
(``__pycache__``, ``node_modules``, ...), symlinks (never followed, so a
skill directory can never exfiltrate content from outside itself),
secret-looking filenames (registry block list), and files above the registry
per-file limit.  Registry validation failures (missing references, limit
breaches, bad frontmatter) are reported **per skill** and never abort the
run — a skill whose ``SKILL.md`` references a skipped or missing file fails
publication entirely rather than being published partially.

State: an idempotent cursor file OUTSIDE the repository (default
``~/.config/brain/local-skill-bridge/<key>.json`` where ``<key>`` binds the
resolved skills/state/sync paths) records the last synced revision and
content digest per skill plus the last processed message id.  Cursor writes
are atomic (temp file + rename, mode 0600) and the whole run is guarded by
an ``flock`` on ``<cursor>.lock`` so overlapping timer/manual runs cannot
interleave.

Ownership-map format (explicit provenance, operator-authored)::

    {
      "plotting-library": {"kind": "owned", "source": "operator-authored"},
      "vendor-skill":     {"kind": "external", "source": "https://example.com/vendor"}
    }

CLI (defaults are generic, ``~``-relative, overridable per host; env
fallbacks ``SKILL_BRIDGE_SKILLS_ROOT`` / ``_STATE_DB`` / ``_SYNC_ROOT`` /
``_AGENT`` / ``_OWNERSHIP_MAP`` / ``_CURSOR``)::

    python scripts/local_skill_bridge.py \
        [--skills-root DIR] [--state-db PATH] [--sync-root DIR] [--agent ID]
        [--ownership-map FILE] [--cursor PATH] [--no-inventory] [--no-usage]
        [--max-usage-events N] [--dry-run] [--force] [--strict]

Output: a single JSON report on stdout.  Exit codes: 0 the run completed
(per-skill failures live in the report; add ``--strict`` to fail on them),
1 fatal error (bad config, unreachable state db, concurrent run), 2 with
``--strict`` when per-skill issues were reported.

This tool is stdlib-only besides the repo's own ``hermes.skill_registry``
(no subprocess, no shell, no git, no network).  It never writes the skills
root or the state db; it writes only the registry under ``--sync-root`` and
its own cursor/lock files.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote as _uri_quote

try:  # POSIX advisory locking; absent on Windows, locking degrades to none.
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None

# The script may be invoked from anywhere (systemd unit, cron, repo root).
REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from hermes.skill_registry import (  # noqa: E402
    SkillNotFound,
    SkillRegistry,
    SkillRegistryError,
    SkillRevisionConflict,
    _segment_is_secret,
)

import yaml  # noqa: E402  (same dependency as hermes.skill_registry)

__version__ = "1.0"

TOOL_NAME = "skill_view"
USAGE_ACTION = "read"  # skill_view loads content; never classified as execute
UNVERIFIED_SOURCE = "local-installed:unverified"
DEFAULT_AGENT = "local-skill-bridge/1.0"
MAX_WALK_DEPTH = 6
SQL_PARAM_CHUNK = 400
REPORT_LIST_CAP = 20

# Cache trees excluded from publication (dot-dirs are excluded wholesale).
CACHE_DIR_NAMES = {
    "__pycache__", "node_modules", ".pytest_cache", ".mypy_cache",
    ".ruff_cache", ".tox", ".venv", ".cache", ".ipynb_checkpoints", ".git",
}
CACHE_FILE_NAMES = {".DS_Store", "Thumbs.db"}
CACHE_FILE_SUFFIXES = {".pyc", ".pyo", ".swp", ".tmp"}

# Legacy text-form skill_view results: "[skill_view] name=<skill> (N chars)"
_TEXT_RESULT_RE = re.compile(r"^\[skill_view\]\s+name=([A-Za-z0-9._\-]+)")


# ---------------------------------------------------------------------------
# Config resolution
# ---------------------------------------------------------------------------

def _config_dir() -> Path:
    if os.name == "nt":
        return Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming")) / "brain"
    return Path.home() / ".config" / "brain"


def _first_nonempty(*values: str) -> str:
    for value in values:
        if value and value.strip():
            return value.strip()
    return ""


def _env(name: str) -> str:
    return os.environ.get(name, "").strip()


def _expand(value: str) -> Path:
    return Path(os.path.abspath(Path(value).expanduser()))


def resolve_paths(args: argparse.Namespace) -> dict[str, Path | str]:
    """Resolve all paths from CLI > env > generic default."""
    skills_root = _expand(_first_nonempty(args.skills_root, _env("SKILL_BRIDGE_SKILLS_ROOT"), "~/.hermes/skills"))
    state_db = _expand(_first_nonempty(args.state_db, _env("SKILL_BRIDGE_STATE_DB"), "~/.hermes/state.db"))
    sync_root = _expand(_first_nonempty(args.sync_root, _env("SKILL_BRIDGE_SYNC_ROOT"), "~/hermes-sync"))
    agent = _first_nonempty(args.agent, _env("SKILL_BRIDGE_AGENT"), DEFAULT_AGENT)
    ownership_map = _first_nonempty(args.ownership_map, _env("SKILL_BRIDGE_OWNERSHIP_MAP"))
    if args.cursor or _env("SKILL_BRIDGE_CURSOR"):
        cursor = _expand(_first_nonempty(args.cursor, _env("SKILL_BRIDGE_CURSOR")))
    else:
        key = hashlib.sha1(
            f"{skills_root}|{state_db}|{sync_root}".encode()
        ).hexdigest()[:10]
        cursor = _config_dir() / "local-skill-bridge" / f"{key}.json"
    return {
        "skills_root": skills_root,
        "state_db": state_db,
        "sync_root": sync_root,
        "agent": agent,
        "ownership_map": _expand(ownership_map) if ownership_map else "",
        "cursor": cursor,
    }


# ---------------------------------------------------------------------------
# Small utilities
# ---------------------------------------------------------------------------

def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _atomic_write(path: Path, data: bytes, *, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(path.name + ".bridge.tmp")
    if tmp.is_symlink() or tmp.exists():
        tmp.unlink()
    tmp.write_bytes(data)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def _sanitize_note(text: str, limit: int = 200) -> str:
    text = "".join(ch if ord(ch) >= 32 else " " for ch in text)
    return text[:limit]


def manifest_digest(manifest: dict[str, str]) -> str:
    payload = "\n".join(f"{path} {manifest[path]}" for path in sorted(manifest))
    return _sha256(payload.encode())


def _capped(values: list[str]) -> list[str]:
    return sorted(values)[:REPORT_LIST_CAP]


# ---------------------------------------------------------------------------
# Ownership map (explicit provenance only)
# ---------------------------------------------------------------------------

def load_ownership_map(path: Path) -> dict[str, dict[str, str]]:
    """Load and validate the ownership mapping.  Raises ValueError on a
    malformed map (operator configuration error — fatal, nothing published)."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ValueError(f"ownership map could not be read: {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"ownership map is not valid JSON: {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError(f"ownership map must be a JSON object: {path}")
    mapping: dict[str, dict[str, str]] = {}
    for name, entry in raw.items():
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"ownership map keys must be non-empty skill names: {name!r}")
        if not isinstance(entry, dict):
            raise ValueError(f"ownership map entry for {name!r} must be an object with 'kind'")
        kind = entry.get("kind")
        if kind not in ("owned", "external"):
            raise ValueError(
                f"ownership map entry for {name!r} must set kind to 'owned' or 'external'"
            )
        source = entry.get("source", "")
        if not isinstance(source, str) or len(source) > 300:
            raise ValueError(f"ownership map source for {name!r} must be a string (<= 300 chars)")
        if kind == "external" and not source.strip():
            raise ValueError(
                f"ownership map entry for {name!r} is external and requires a non-empty 'source'"
            )
        mapping[name] = {"kind": kind, "source": source.strip()}
    return mapping


# ---------------------------------------------------------------------------
# Skills-root scanning
# ---------------------------------------------------------------------------

def parse_frontmatter(text: str) -> tuple[dict | None, str]:
    """Best-effort frontmatter parse used only to key the cursor/ownership
    map before publication; the registry re-validates canonically."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None, "SKILL.md must begin with a '---' YAML frontmatter block"
    for index in range(1, len(lines)):
        if lines[index].strip() == "---":
            block = "\n".join(lines[1:index])
            break
    else:
        return None, "SKILL.md frontmatter is not terminated by '---'"
    try:
        data = yaml.safe_load(block) or {}
    except yaml.YAMLError as exc:
        return None, f"SKILL.md frontmatter is not valid YAML: {exc}"
    if not isinstance(data, dict):
        return None, "SKILL.md frontmatter must be a YAML mapping"
    return data, ""


def collect_skill_files(skill_dir: Path, limits: dict) -> tuple[dict[str, bytes], dict[str, list[str]]]:
    """Collect the full publishable file tree of one skill directory.

    Never follows symlinks; skips dot-entries, caches, secret-looking names
    and over-limit files, reporting every skip under a reason bucket.
    """
    files: dict[str, bytes] = {}
    skipped: dict[str, list[str]] = {
        "symlink": [], "hidden": [], "cache": [], "secret": [],
        "oversize": [], "unreadable": [],
    }
    for dirpath, dirnames, filenames in os.walk(skill_dir, followlinks=False):
        dirnames.sort()
        filenames.sort()
        kept: list[str] = []
        for dirname in dirnames:
            candidate = Path(dirpath) / dirname
            rel = candidate.relative_to(skill_dir).as_posix()
            if candidate.is_symlink():
                skipped["symlink"].append(rel)
            elif dirname.startswith("."):
                skipped["hidden"].append(rel)
            elif dirname in CACHE_DIR_NAMES:
                skipped["cache"].append(rel)
            else:
                kept.append(dirname)
        dirnames[:] = kept
        for filename in filenames:
            candidate = Path(dirpath) / filename
            rel = candidate.relative_to(skill_dir).as_posix()
            if candidate.is_symlink():
                skipped["symlink"].append(rel)
                continue
            if filename.startswith("."):
                skipped["hidden"].append(rel)
                continue
            if filename in CACHE_FILE_NAMES or candidate.suffix in CACHE_FILE_SUFFIXES:
                skipped["cache"].append(rel)
                continue
            if _segment_is_secret(filename):
                skipped["secret"].append(rel)
                continue
            if not candidate.is_file():
                continue
            try:
                data = candidate.read_bytes()
            except OSError:
                skipped["unreadable"].append(rel)
                continue
            if len(data) > limits.get("max_file_bytes", 1_000_000):
                skipped["oversize"].append(rel)
                continue
            files[rel] = data
    return files, skipped


def scan_skills_root(skills_root: Path, limits: dict) -> dict[str, Any]:
    """Find skill directories (direct SKILL.md child) under skills_root.

    Layout-agnostic: category/…/skill nesting is walked to MAX_WALK_DEPTH;
    once a directory is identified as a skill its subtree is not descended
    further.  Dot-dirs and cache trees at walk level are pruned.
    """
    if not skills_root.is_dir():
        raise FileNotFoundError(f"skills root is not a directory: {skills_root}")
    candidates: list[dict[str, Any]] = []
    skipped_root: dict[str, list[str]] = {"symlink": [], "hidden": [], "cache": []}
    for dirpath, dirnames, filenames in os.walk(skills_root, followlinks=False):
        dirnames.sort()
        rel = Path(dirpath).relative_to(skills_root)
        depth = len(rel.parts)
        kept: list[str] = []
        for dirname in dirnames:
            candidate = Path(dirpath) / dirname
            bucket = (
                "symlink" if candidate.is_symlink()
                else "hidden" if dirname.startswith(".")
                else "cache" if dirname in CACHE_DIR_NAMES
                else None
            )
            if bucket:
                skipped_root[bucket].append((rel / dirname).as_posix())
            else:
                kept.append(dirname)
        dirnames[:] = kept
        if dirpath != str(skills_root) and SKILL_DOC_NAME in filenames and depth <= MAX_WALK_DEPTH:
            # This directory is a skill; do not descend into it.
            dirnames[:] = []
            skill_dir = Path(dirpath)
            files, skipped = collect_skill_files(skill_dir, limits)
            skill_id: str | None = None
            frontmatter_error = ""
            if SKILL_DOC_NAME in files:
                try:
                    text = files[SKILL_DOC_NAME].decode("utf-8")
                except UnicodeDecodeError:
                    frontmatter_error = "SKILL.md is not valid UTF-8"
                else:
                    data, err = parse_frontmatter(text)
                    if err:
                        frontmatter_error = err
                    else:
                        name = data.get("name")
                        if isinstance(name, str) and name.strip():
                            skill_id = name.strip()
                        else:
                            frontmatter_error = "SKILL.md frontmatter 'name' is missing or not a string"
            else:
                frontmatter_error = (
                    "SKILL.md is missing (skipped as symlink/hidden/secret/oversize)"
                )
            manifest = {path: _sha256(data) for path, data in files.items()}
            candidates.append({
                "dir": skill_dir,
                "rel_dir": rel.as_posix(),
                "skill_id": skill_id,
                "frontmatter_error": frontmatter_error,
                "files": files,
                "manifest": manifest,
                "digest": manifest_digest(manifest),
                "skipped": skipped,
            })
        elif depth >= MAX_WALK_DEPTH:
            dirnames[:] = []
    candidates.sort(key=lambda c: c["rel_dir"])
    return {"candidates": candidates, "skipped_root": skipped_root}


SKILL_DOC_NAME = "SKILL.md"


# ---------------------------------------------------------------------------
# Inventory sync (publish / unchanged / conflict / installation)
# ---------------------------------------------------------------------------

def _registry_state(registry: SkillRegistry, skill_id: str) -> tuple[int | None, dict[str, str] | None, dict | None]:
    """(current_revision, {path: sha256}, summary) or (None, None, None)."""
    try:
        detail = registry.detail(skill_id)
    except SkillNotFound:
        return None, None, None
    except SkillRegistryError:
        raise
    manifest = {f["path"]: f["sha256"] for f in detail.get("files", [])}
    return int(detail.get("current_revision", 0)), manifest, detail


def sync_inventory(
    registry: SkillRegistry,
    scan: dict[str, Any],
    ownership: dict[str, dict[str, str]],
    cursor: dict[str, Any],
    agent: str,
    *,
    dry_run: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "skills_found": len(scan["candidates"]),
        "published": [],
        "planned_publish": [],
        "unchanged": [],
        "conflicts": [],
        "failed": [],
        "installation_registered": [],
        "installation_unchanged": 0,
        "missing_locally": [],
        "registry_only": [],
        "unverified_sources": [],
        "mapped_sources": [],
        "kind_change_notes": [],
        "skipped_files": {},
        "skipped_root": scan["skipped_root"],
        "errors": 0,
    }
    registry_index = {
        summary["skill_id"]: summary for summary in registry.list()["skills"]
    }
    seen_ids: dict[str, str] = {}
    local_ids: set[str] = set()

    for cand in scan["candidates"]:
        rel_dir = cand["rel_dir"]
        skipped = cand["skipped"]
        for reason, paths in skipped.items():
            if paths:
                bucket = result["skipped_files"].setdefault(reason, {})
                bucket[rel_dir] = _capped(paths)

        skill_id = cand["skill_id"]
        if skill_id is None:
            result["failed"].append({
                "skill": rel_dir,
                "dir": str(cand["dir"]),
                "error": f"unusable SKILL.md frontmatter: {cand['frontmatter_error']}",
            })
            result["errors"] += 1
            continue
        if skill_id in seen_ids:
            result["failed"].append({
                "skill": skill_id,
                "dir": str(cand["dir"]),
                "error": f"duplicate skill name {skill_id!r} (already seen at {seen_ids[skill_id]!r}); not published",
            })
            result["errors"] += 1
            continue
        seen_ids[skill_id] = rel_dir
        local_ids.add(skill_id)

        entry = cursor.get("skills", {}).get(skill_id)
        reg_rev, reg_manifest, _detail = _registry_state(registry, skill_id)

        # Identical content: no revision, adopt registry state, keep install.
        if reg_manifest is not None and reg_manifest == cand["manifest"]:
            installed_rev = entry.get("installed_revision") if entry else None
            if not dry_run:
                _register_installation(
                    registry, result, skill_id, agent, reg_rev, installed_rev
                )
                cursor.setdefault("skills", {})[skill_id] = {
                    "last_sync_revision": reg_rev,
                    "digest": cand["digest"],
                    "installed_revision": installed_rev if installed_rev == reg_rev else reg_rev,
                    "synced_at": _now(),
                }
            result["unchanged"].append({
                "skill": skill_id, "revision": reg_rev, "dir": rel_dir,
            })
            if skill_id not in ownership:
                result["unverified_sources"].append(skill_id)
            continue

        # Content differs (or the skill is new).  Guard manual Brain edits:
        # if the registry advanced since our last sync and we synced before,
        # report a conflict instead of overwriting.
        if (
            not force
            and entry is not None
            and reg_rev is not None
            and int(entry.get("last_sync_revision", -1)) != reg_rev
        ):
            local_changed = entry.get("digest") != cand["digest"]
            result["conflicts"].append({
                "skill": skill_id,
                "dir": rel_dir,
                "registry_revision": reg_rev,
                "last_sync_revision": entry.get("last_sync_revision"),
                "local_changed": local_changed,
                "message": (
                    "registry revision advanced since the last bridge sync "
                    "(manual Brain edit); local content also differs — not overwriting"
                    if local_changed else
                    "registry revision advanced since the last bridge sync; "
                    "local content is unchanged/stale — not publishing"
                ),
            })
            result["errors"] += 1
            continue

        # Resolve provenance: explicit ownership map, else honest unverified.
        if skill_id in ownership:
            kind = ownership[skill_id]["kind"]
            source = ownership[skill_id]["source"]
            result["mapped_sources"].append(skill_id)
        else:
            kind = "external"
            source = UNVERIFIED_SOURCE
            result["unverified_sources"].append(skill_id)
        if reg_rev is not None and registry_index.get(skill_id, {}).get("kind") not in (None, kind):
            result["kind_change_notes"].append({
                "skill": skill_id,
                "registry_kind": registry_index[skill_id]["kind"],
                "publish_kind": kind,
            })
        base_revision = reg_rev if reg_rev is not None else 0

        if dry_run:
            result["planned_publish"].append({
                "skill": skill_id, "kind": kind, "source": source,
                "base_revision": base_revision, "file_count": len(cand["files"]),
            })
            continue

        payload = {
            path: base64.b64encode(data).decode("ascii")
            for path, data in sorted(cand["files"].items())
        }
        try:
            published = registry.publish(
                files=payload,
                kind=kind,
                agent=agent,
                base_revision=base_revision,
                source=source,
                note=_sanitize_note(f"local skill bridge sync of {rel_dir}"),
            )
        except SkillRevisionConflict as exc:
            result["conflicts"].append({
                "skill": skill_id,
                "dir": rel_dir,
                "registry_revision": getattr(exc, "current_revision", None),
                "message": f"revision conflict: {exc}",
            })
            result["errors"] += 1
            continue
        except SkillRegistryError as exc:
            # Canonical registry validation error; previous revision kept.
            result["failed"].append({
                "skill": skill_id, "dir": str(cand["dir"]), "error": str(exc),
            })
            result["errors"] += 1
            continue
        except OSError as exc:
            result["failed"].append({
                "skill": skill_id, "dir": str(cand["dir"]),
                "error": f"local read error: {exc}",
            })
            result["errors"] += 1
            continue

        new_rev = int(published["revision"])
        result["published"].append({
            "skill": skill_id, "revision": new_rev, "base_revision": base_revision,
            "kind": kind, "source": source, "file_count": len(cand["files"]),
            "dir": rel_dir,
        })
        installed_rev = entry.get("installed_revision") if entry else None
        _register_installation(registry, result, skill_id, agent, new_rev, installed_rev)
        cursor.setdefault("skills", {})[skill_id] = {
            "last_sync_revision": new_rev,
            "digest": cand["digest"],
            "installed_revision": new_rev,
            "synced_at": _now(),
        }

    # Cursor entries whose skill vanished locally: drop the entry, report.
    for skill_id in sorted(set(cursor.get("skills", {})) - local_ids):
        result["missing_locally"].append(skill_id)
        if not dry_run:
            cursor["skills"].pop(skill_id, None)

    result["registry_only"] = sorted(set(registry_index) - local_ids)
    return result


def _register_installation(
    registry: SkillRegistry,
    result: dict[str, Any],
    skill_id: str,
    agent: str,
    revision: int,
    installed_rev: int | None,
) -> None:
    if installed_rev == revision:
        result["installation_unchanged"] += 1
        return
    try:
        outcome = registry.installation(
            skill_id=skill_id, agent=agent, action="install", revision=revision
        )
    except SkillRegistryError as exc:
        result["failed"].append({
            "skill": skill_id, "error": f"installation report failed: {exc}",
        })
        result["errors"] += 1
        return
    if outcome.get("changed"):
        result["installation_registered"].append(skill_id)
    else:
        result["installation_unchanged"] += 1


# ---------------------------------------------------------------------------
# Usage extraction (state.db, strictly read-only)
# ---------------------------------------------------------------------------

REQUIRED_MESSAGE_COLUMNS = {
    "id", "role", "tool_calls", "tool_call_uids",
    "tool_call_id", "tool_call_uid", "tool_name", "content",
}


def _open_state_db_readonly(state_db: Path) -> sqlite3.Connection:
    if not state_db.is_file():
        raise FileNotFoundError(f"state db is not a file: {state_db}")
    uri = f"file:{_uri_quote(str(state_db))}?mode=ro"
    con = sqlite3.connect(uri, uri=True)
    con.row_factory = sqlite3.Row
    columns = {
        row["name"] for row in con.execute("PRAGMA table_info(messages)")
    }
    missing = sorted(REQUIRED_MESSAGE_COLUMNS - columns)
    if missing:
        con.close()
        raise RuntimeError(
            "state db 'messages' table lacks expected columns "
            f"{missing}; refusing to guess a different schema"
        )
    return con


def _parse_tool_calls(raw: Any) -> list[dict]:
    try:
        calls = json.loads(raw) if isinstance(raw, str) else raw
    except (json.JSONDecodeError, TypeError):
        return []
    if isinstance(calls, dict):
        calls = [calls]
    if not isinstance(calls, list):
        return []
    return [c for c in calls if isinstance(c, dict)]


def _parse_uid_map(raw: Any) -> dict[str, str]:
    try:
        mapping = json.loads(raw) if isinstance(raw, str) else raw
    except (json.JSONDecodeError, TypeError):
        return {}
    if not isinstance(mapping, dict):
        return {}
    return {str(k): str(v) for k, v in mapping.items() if k and v}


def _call_args_name(call: dict) -> str | None:
    fn = call.get("function")
    args = fn.get("arguments") if isinstance(fn, dict) else call.get("arguments")
    if isinstance(args, dict):
        name = args.get("name")
    elif isinstance(args, str):
        try:
            parsed = json.loads(args)
        except json.JSONDecodeError:
            return None
        name = parsed.get("name") if isinstance(parsed, dict) else None
    else:
        return None
    return name if isinstance(name, str) and name.strip() else None


def _result_outcome(contents: list[str]) -> tuple[str, str | None]:
    """(outcome, name-from-result) where outcome is completed/failed/unverified."""
    saw_failed = False
    result_name: str | None = None
    for content in contents:
        if not content:
            continue
        text = content if isinstance(content, str) else str(content)
        parsed: Any = None
        if text.lstrip().startswith("{"):
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError:
                parsed = None
        if isinstance(parsed, dict):
            if result_name is None and isinstance(parsed.get("name"), str) and parsed["name"].strip():
                result_name = parsed["name"].strip()
            success = parsed.get("success")
            if success is True:
                return "completed", result_name
            if success is False:
                saw_failed = True
        else:
            match = _TEXT_RESULT_RE.match(text.lstrip())
            if match:
                if result_name is None:
                    result_name = match.group(1)
                return "completed", result_name
    if saw_failed:
        return "failed", result_name
    return "unverified", result_name


def _chunks(values: list[str], size: int):
    for start in range(0, len(values), size):
        yield values[start:start + size]


def _fetch_result_rows(con: sqlite3.Connection, call_ids: list[str], uids: list[str]) -> dict[str, list[str]]:
    rows_by_key: dict[str, list[str]] = {}
    for chunk in _chunks([cid for cid in call_ids if cid], SQL_PARAM_CHUNK):
        placeholders = ",".join("?" * len(chunk))
        for row in con.execute(
            f"SELECT tool_call_id, content FROM messages "
            f"WHERE role='tool' AND tool_call_id IN ({placeholders})", chunk
        ):
            rows_by_key.setdefault(row["tool_call_id"], []).append(row["content"] or "")
    for chunk in _chunks([uid for uid in uids if uid], SQL_PARAM_CHUNK):
        placeholders = ",".join("?" * len(chunk))
        for row in con.execute(
            f"SELECT tool_call_uid, content FROM messages "
            f"WHERE role='tool' AND tool_call_uid IN ({placeholders})", chunk
        ):
            rows_by_key.setdefault(row["tool_call_uid"], []).append(row["content"] or "")
    return rows_by_key


def sync_usage(
    registry: SkillRegistry,
    state_db: Path,
    cursor: dict[str, Any],
    agent: str,
    known_skills: set[str],
    *,
    max_events: int = 0,
    dry_run: bool = False,
) -> dict[str, Any]:
    stats: dict[str, Any] = {
        "enabled": True,
        "state_db": str(state_db),
        "assistant_messages_scanned": 0,
        "calls_seen": 0,
        "recorded_completed": 0,
        "recorded_request_only": 0,
        "events_recorded": 0,
        "events_deduplicated": 0,
        "failed_calls": 0,
        "unmatched_skills": {},
        "unresolved_calls": 0,
        "unparseable_rows": 0,
        "record_errors": [],
        "capped": False,
    }
    con = _open_state_db_readonly(state_db)
    try:
        start_id = int(cursor.get("usage", {}).get("last_message_id", 0))
        max_id_row = con.execute(
            "SELECT MAX(id) FROM messages WHERE role='assistant'"
        ).fetchone()
        max_id = int(max_id_row[0] or 0)
        if max_id <= start_id:
            return stats
        scan = con.execute(
            "SELECT id, tool_calls, tool_call_uids FROM messages "
            "WHERE role='assistant' AND tool_calls LIKE ? AND id > ? AND id <= ? "
            "ORDER BY id",
            (f"%{TOOL_NAME}%", start_id, max_id),
        )
        last_processed = start_id
        stop = False
        while not stop:
            chunk = scan.fetchmany(200)
            if not chunk:
                break
            entries: list[dict[str, Any]] = []
            row_last = start_id
            for row in chunk:
                mid = int(row["id"])
                calls = _parse_tool_calls(row["tool_calls"])
                if not calls:
                    stats["unparseable_rows"] += 1
                    row_last = mid
                    continue
                uid_map = _parse_uid_map(row["tool_call_uids"])
                relevant = False
                for index, call in enumerate(calls):
                    fn = call.get("function")
                    name = fn.get("name") if isinstance(fn, dict) else call.get("name")
                    if name != TOOL_NAME:
                        # LIKE prefilter also catches payloads that merely
                        # mention skill_view (e.g. execute_code source).
                        continue
                    relevant = True
                    call_id = call.get("id") or call.get("call_id") or ""
                    entries.append({
                        "mid": mid,
                        "index": index,
                        "call_id": call_id,
                        "uid": uid_map.get(call_id, ""),
                        "args_name": _call_args_name(call),
                    })
                if relevant:
                    stats["assistant_messages_scanned"] += 1
                row_last = mid

            if not entries:
                last_processed = row_last
                cursor.setdefault("usage", {})["last_message_id"] = last_processed
                continue

            rows_by_key = _fetch_result_rows(
                con,
                [e["call_id"] for e in entries],
                [e["uid"] for e in entries],
            )
            # Only advance the cursor past messages whose entries were fully
            # processed; on a cap the partially-processed message is rescanned
            # next run (already-recorded events dedup by event_id).
            fully_done_mid = last_processed
            for position, e in enumerate(entries):
                stats["calls_seen"] += 1
                keys = [e["call_id"], e["uid"]]
                contents: list[str] = []
                for key in keys:
                    if key:
                        contents.extend(rows_by_key.get(key, []))
                outcome, result_name = _result_outcome(contents)
                skill = e["args_name"] or result_name
                if not skill:
                    stats["unresolved_calls"] += 1
                    continue
                if outcome == "failed":
                    stats["failed_calls"] += 1
                    continue
                if skill not in known_skills:
                    stats["unmatched_skills"][skill] = stats["unmatched_skills"].get(skill, 0) + 1
                    continue
                fallback = e["call_id"] or e["uid"] or f"m{e['mid']}i{e['index']}"
                event_id = f"local-bridge:{fallback}:{USAGE_ACTION}"
                if dry_run:
                    stats["events_recorded"] += 1
                    if outcome == "completed":
                        stats["recorded_completed"] += 1
                    else:
                        stats["recorded_request_only"] += 1
                else:
                    try:
                        recorded = registry.usage(
                            skill_id=skill, event_id=event_id,
                            action=USAGE_ACTION, agent=agent,
                        )
                    except SkillRegistryError as exc:
                        stats["record_errors"].append({"skill": skill, "error": str(exc)})
                        continue
                    if recorded.get("first"):
                        stats["events_recorded"] += 1
                        if outcome == "completed":
                            stats["recorded_completed"] += 1
                        else:
                            stats["recorded_request_only"] += 1
                    else:
                        stats["events_deduplicated"] += 1
                if max_events and stats["events_recorded"] >= max_events:
                    stats["capped"] = True
                    stop = True
                    break
                at_message_boundary = (
                    position + 1 == len(entries)
                    or entries[position + 1]["mid"] != e["mid"]
                )
                if at_message_boundary:
                    fully_done_mid = e["mid"]
            last_processed = fully_done_mid if stop else row_last
            cursor.setdefault("usage", {})["last_message_id"] = last_processed
    finally:
        con.close()
    stats["unmatched_skills"] = dict(sorted(stats["unmatched_skills"].items()))
    return stats


# ---------------------------------------------------------------------------
# Cursor persistence
# ---------------------------------------------------------------------------

def load_cursor(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"version": 1, "skills": {}, "usage": {"last_message_id": 0}}
    if not isinstance(data, dict):
        return {"version": 1, "skills": {}, "usage": {"last_message_id": 0}}
    data.setdefault("skills", {})
    data.setdefault("usage", {}).setdefault("last_message_id", 0)
    return data


def save_cursor(path: Path, cursor: dict[str, Any]) -> None:
    _atomic_write(path, json.dumps(cursor, indent=2, ensure_ascii=False).encode())


class RunLock:
    """Advisory whole-run lock next to the cursor file (POSIX flock)."""

    def __init__(self, cursor_path: Path) -> None:
        self._path = Path(str(cursor_path) + ".lock")
        self._handle = None

    def __enter__(self) -> "RunLock":
        if fcntl is None:
            return self
        self._path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._handle = open(self._path, "a+b")
        try:
            fcntl.flock(self._handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self._handle.close()
            self._handle = None
            raise RuntimeError(
                f"another local_skill_bridge run holds the lock: {self._path}"
            )
        return self

    def __exit__(self, *_exc) -> None:
        if self._handle is not None:
            try:
                fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
            finally:
                self._handle.close()
                self._handle = None


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="local_skill_bridge",
        description=(
            "Local private skills inventory + usage bridge: mirror a local "
            "skills tree into the Brain skill registry under sync_root and "
            "record observed skill_view usage from the Hermes state db "
            "(read-only). Single JSON report on stdout."
        ),
    )
    parser.add_argument("--skills-root", default="",
                        help="local skills tree to scan (default ~/.hermes/skills)")
    parser.add_argument("--state-db", default="",
                        help="Hermes conversation SQLite, opened read-only (default ~/.hermes/state.db)")
    parser.add_argument("--sync-root", default="",
                        help="registry sync root (default ~/hermes-sync)")
    parser.add_argument("--agent", default="",
                        help="agent identity for revisions/usage/installations (default local-skill-bridge/1.0)")
    parser.add_argument("--ownership-map", default="",
                        help="optional JSON map of skill name -> {kind, source}; "
                             "unmapped skills are published as external / "
                             f"'{UNVERIFIED_SOURCE}', never 'owned'")
    parser.add_argument("--cursor", default="",
                        help="persistent state file (default ~/.config/brain/local-skill-bridge/<key>.json)")
    parser.add_argument("--no-inventory", action="store_true", help="skip the skills inventory phase")
    parser.add_argument("--no-usage", action="store_true", help="skip the usage extraction phase")
    parser.add_argument("--max-usage-events", type=int, default=0, metavar="N",
                        help="stop after recording N new usage events this run (0 = unlimited)")
    parser.add_argument("--dry-run", action="store_true",
                        help="report planned actions without publishing/recording/updating the cursor")
    parser.add_argument("--force", action="store_true",
                        help="publish even when the registry advanced since the last sync "
                             "(overrides the manual-Brain-edit protection)")
    parser.add_argument("--strict", action="store_true",
                        help="exit 2 when the run completed but reported per-skill issues")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    paths = resolve_paths(args)
    skills_root: Path = paths["skills_root"]
    state_db: Path = paths["state_db"]
    sync_root: Path = paths["sync_root"]
    cursor_path: Path = paths["cursor"]
    agent: str = paths["agent"]

    report: dict[str, Any] = {
        "tool": "local_skill_bridge",
        "version": __version__,
        "generated_at": _now(),
        "agent": agent,
        "config": {
            "skills_root": str(skills_root),
            "state_db": str(state_db),
            "sync_root": str(sync_root),
            "cursor": str(cursor_path),
            "ownership_map": str(paths["ownership_map"]) or None,
            "dry_run": bool(args.dry_run),
            "force": bool(args.force),
        },
        "inventory": None,
        "usage": None,
        "cursor_updated": False,
        "status": "ok",
    }

    def _fail(message: str) -> int:
        report["status"] = "error"
        report["error"] = message
        print(json.dumps(report, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1

    try:
        ownership: dict[str, dict[str, str]] = {}
        if paths["ownership_map"]:
            ownership = load_ownership_map(paths["ownership_map"])
    except ValueError as exc:
        return _fail(str(exc))

    if args.no_inventory and args.no_usage:
        return _fail("nothing to do: both --no-inventory and --no-usage were given")

    try:
        with RunLock(cursor_path):
            cursor = load_cursor(cursor_path)
            try:
                registry = SkillRegistry(sync_root)
            except (OSError, sqlite3.Error) as exc:
                return _fail(f"skill registry could not be opened under sync_root {sync_root}: {exc}")
            try:
                scan: dict[str, Any] | None = None
                if not args.no_inventory:
                    try:
                        scan = scan_skills_root(skills_root, registry.limits)
                    except (OSError, FileNotFoundError) as exc:
                        return _fail(str(exc))
                    report["inventory"] = sync_inventory(
                        registry, scan, ownership, cursor, agent,
                        dry_run=args.dry_run, force=args.force,
                    )
                    unused = sorted(set(ownership) - {
                        c["skill_id"] for c in scan["candidates"] if c["skill_id"]
                    })
                    report["inventory"]["ownership_map_unused"] = unused

                if not args.no_usage:
                    # Dry-run publishes nothing, so include the local candidates
                    # in the known set: the usage preview must count events for
                    # skills that a real run would publish.
                    known = {
                        summary["skill_id"] for summary in registry.list()["skills"]
                    }
                    if scan is not None:
                        known |= {
                            c["skill_id"] for c in scan["candidates"] if c["skill_id"]
                        }
                    try:
                        report["usage"] = sync_usage(
                            registry, state_db, cursor, agent, known,
                            max_events=max(0, args.max_usage_events),
                            dry_run=args.dry_run,
                        )
                    except (FileNotFoundError, RuntimeError, sqlite3.Error) as exc:
                        return _fail(str(exc))

                if not args.dry_run:
                    save_cursor(cursor_path, cursor)
                    report["cursor_updated"] = True
                    report["cursor_last_message_id"] = cursor.get("usage", {}).get("last_message_id", 0)
            finally:
                registry.close()
    except RuntimeError as exc:
        return _fail(str(exc))

    issues = 0
    if report["inventory"]:
        inv = report["inventory"]
        issues += len(inv.get("failed", [])) + len(inv.get("conflicts", []))
    if report["usage"]:
        issues += len(report["usage"].get("record_errors", []))
    if issues:
        report["status"] = "completed_with_errors"
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if issues and args.strict:
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
