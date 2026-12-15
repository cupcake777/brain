#!/usr/bin/env python3
"""Private plotting-gallery <-> Brain skill-registry bridge for ``viz-templates``.

Bridges the operator's private plotting Gallery catalog (``--gallery-root``,
default ``/root/ops/plotting``: ``catalog.yaml`` + ``templates/`` +
``demo_fig/``) into the private Brain skill registry
(:class:`hermes.skill_registry.SkillRegistry` under ``--sync-root``, default
``/root/hermes-sync``) as ONE immutable private skill bundle:

* skill id       ``viz-templates``  (from the generated ``SKILL.md`` name)
* kind           ``owned``
* source         ``private:viz-skills``

Commands (registry is opened directly on the filesystem — no HTTP, no
credentials, no network; same access model as ``local_skill_bridge.py``)::

    # import: gallery catalog -> private registry revision (default: plan only)
    python scripts/gallery_skill_bridge.py \
        --gallery-root /root/ops/plotting --sync-root /root/hermes-sync \
        --agent my-agent import [--apply]

    # export-to-gallery: accepted registry revision -> live gallery root
    python scripts/gallery_skill_bridge.py \
        --gallery-root /root/ops/plotting --sync-root /root/hermes-sync \
        --agent my-agent export-to-gallery [--apply] [--revision N]

Root-level options must precede the subcommand.  Env fallbacks:
``GALLERY_SKILL_BRIDGE_GALLERY_ROOT`` / ``_SYNC_ROOT`` / ``_AGENT``.

Safety rules
------------
* **Private content only in private stores.**  This script is generic
  architecture code and contains no private content.  The catalog bytes it
  moves live under the private gallery root and the gitignored
  ``sync_root``; nothing private is written into the repository.
* **The gallery root is never modified by ``import``** (strictly
  read-only).  ``export-to-gallery`` only overwrites/adds whitelisted
  files; it **never deletes** anything (no prune): files present in the
  gallery root but absent from the revision are left untouched.
* **Export whitelist.**  Only the production gallery layout is deployable:
  ``catalog.yaml`` plus flat ``templates/<name>`` and ``demo_fig/<name>``
  files with the extensions the live gallery serves (templates ``.R/.r/.py``,
  demos ``.png/.jpg/.jpeg/.webp``).  ``SKILL.md`` is registry metadata and is
  never deployed; any other revision path is skipped and reported.
* **Path safety.**  Registry-relative paths are re-validated on export
  (relative only, no ``..``/absolute/backslash/NUL, safe segments) and must
  resolve beneath the gallery root; import never follows symlinks; export
  refuses to write through symlinked path components (temp file +
  ``os.replace`` in the target directory, so a crash can never leave a
  half-written live file).
* **Catalog last.**  ``export-to-gallery --apply`` deploys individual
  template/demo files first and swaps ``catalog.yaml`` LAST (atomic rename
  per file).  The live gallery re-reads ``catalog.yaml`` per request and
  serves only catalog-declared assets, so it starts seeing new content only
  after every referenced file is already in place.
* **Idempotent import.**  Re-importing unchanged content publishes nothing.
  Changed content publishes a new immutable revision based on the current
  one; a concurrent registry advance is reported as a conflict, never
  overwritten.

Registry limits for this bundle (why they are explicit)
-------------------------------------------------------
The registry defaults are 200 files / 1 MB per file / 10 MB per revision.
The real catalog bundle is ~117 files / ~15.9 MB with demo PNGs up to
~1.9 MB, so the defaults reject it.  This bridge therefore opens its OWN
``SkillRegistry`` instance with bundle-scoped limits::

    {"max_files": 1000, "max_file_bytes": 4 MiB, "max_total_bytes": 64 MiB}

These limits are per-instance constructor arguments; they are NOT persisted
and do not weaken anything globally.  The running Brain server and every
other bridge open their own registry with the stock defaults, so all other
skills keep publishing under 200 files / 10 MB.  The raised limits exist
only to admit this one ``viz-templates`` bundle (and remain far above its
actual size so drift is visible, not silently absorbed).

Accepted revision
-----------------
Publication in this registry design is the acceptance step: ``publish``
runs post-check validation and auto-publishes an immutable revision, and
failed validation keeps the previous revision untouched.  So "the accepted
revision" is the skill's ``current_revision`` (``--revision`` pins an older
one explicitly).

Skills-page link to the gallery
-------------------------------
No existing file is edited for navigation: the Brain skills page
(``hermes/skill_routes.py``) renders through the generic shared shell
(``hermes.workspace.shell``) whose utilities nav already links ``/gallery``
("图表模板"), so the skills page links to the gallery via that generic nav
out of the box.  ``tests/test_gallery_skill_bridge.py`` asserts it.

Output: one JSON report on stdout.  Exit codes: 0 the run completed
(including "nothing to do"); 1 fatal error (bad roots, registry failure,
revision conflict, failed deploy).  Stdlib-only besides the repo's own
``hermes.skill_registry`` (+ its ``yaml`` dependency); no subprocess, no
shell, no git, no network.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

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

__version__ = "1.0"

SKILL_ID = "viz-templates"
SKILL_KIND = "owned"
SKILL_SOURCE = "private:viz-skills"
SKILL_DOC = "SKILL.md"

DEFAULT_AGENT = "gallery-skill-bridge/1.0"
DEFAULT_GALLERY_ROOT = "/root/ops/plotting"
DEFAULT_SYNC_ROOT = "/root/hermes-sync"

CATALOG_NAME = "catalog.yaml"
BUNDLE_DIRS = ("templates", "demo_fig")
TEMPLATE_EXTS = {".r", ".py"}          # gallery template route serves .py/.r
DEMO_EXTS = {".png", ".jpg", ".jpeg", ".webp"}
DIR_EXTS = {"templates": TEMPLATE_EXTS, "demo_fig": DEMO_EXTS}

# Cache/dot trees are never imported (mirrors local_skill_bridge skips).
SKIP_DIRS = {"__pycache__", "node_modules", ".git", ".venv", ".pytest_cache"}

# Bundle-scoped registry limits (see module docstring): far above the actual
# catalog (~117 files / ~15.9 MB / largest demo ~1.9 MB) but explicit and
# per-instance only — the global registry defaults stay untouched.
BUNDLE_REGISTRY_LIMITS = {
    "max_files": 1000,
    "max_file_bytes": 4 * 1024 * 1024,
    "max_total_bytes": 64 * 1024 * 1024,
}

_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_. \-]*$")
_FILE_MODE = 0o644                     # gallery files are plain readable files


class BridgeError(Exception):
    """Fatal bridge failure; the CLI turns it into an error report + exit 1."""


# ---------------------------------------------------------------------------
# Import side: gallery catalog -> registry bundle
# ---------------------------------------------------------------------------


def _safe_bundle_name(name: str) -> bool:
    """One flat, safe, non-secret filename segment (registry segment rules)."""
    if not name or len(name) > 128:
        return False
    if not _SEGMENT_RE.match(name):
        return False
    if name.startswith(".") or name.endswith("."):
        return False
    return not _segment_is_secret(name)


def collect_bundle(gallery_root: Path) -> tuple[dict[str, bytes], list[dict]]:
    """Read the whitelisted gallery catalog into ``{relative path: bytes}``.

    Whitelist: ``catalog.yaml`` plus flat files under ``templates/`` and
    ``demo_fig/`` with gallery-served extensions.  Symlinks are never
    followed (a catalog dir can never exfiltrate content from outside
    itself); dotfiles, cache trees, nested subdirectories and unexpected
    extensions are skipped and reported, never silent.
    """
    if not gallery_root.is_dir():
        raise BridgeError(f"gallery root is not a directory: {gallery_root}")
    files: dict[str, bytes] = {}
    skipped: list[dict] = []

    catalog_path = gallery_root / CATALOG_NAME
    if not catalog_path.is_file() or catalog_path.is_symlink():
        raise BridgeError(
            f"gallery catalog missing (or a symlink): {catalog_path}"
        )
    files[CATALOG_NAME] = catalog_path.read_bytes()

    for dir_name in BUNDLE_DIRS:
        bundle_dir = gallery_root / dir_name
        if not bundle_dir.exists():
            skipped.append({"path": f"{dir_name}/", "reason": "directory absent"})
            continue
        if bundle_dir.is_symlink():
            skipped.append({"path": f"{dir_name}/", "reason": "symlinked directory skipped"})
            continue
        if not bundle_dir.is_dir():
            skipped.append({"path": f"{dir_name}/", "reason": "not a directory"})
            continue
        for entry in sorted(bundle_dir.iterdir()):
            rel = f"{dir_name}/{entry.name}"
            if entry.is_symlink():
                skipped.append({"path": rel, "reason": "symlink skipped (never followed)"})
                continue
            if entry.name.startswith(".") or entry.name in SKIP_DIRS:
                skipped.append({"path": rel, "reason": "dot/cache entry skipped"})
                continue
            if entry.is_dir():
                skipped.append({"path": rel + "/", "reason": "nested directory not in bundle layout"})
                continue
            if not entry.is_file():
                skipped.append({"path": rel, "reason": "not a regular file"})
                continue
            if not _safe_bundle_name(entry.name):
                skipped.append({"path": rel, "reason": "unsafe or secret-looking filename"})
                continue
            if entry.suffix.lower() not in DIR_EXTS[dir_name]:
                skipped.append(
                    {"path": rel, "reason": f"extension {entry.suffix!r} not served by the gallery"}
                )
                continue
            files[rel] = entry.read_bytes()

    if not files.get(CATALOG_NAME):
        raise BridgeError("empty catalog")  # unreachable; read_bytes above raised
    return files, skipped


def build_skill_md(stats: dict[str, Any]) -> str:
    """Generate the bundle ``SKILL.md`` — generic description + provenance.

    Deterministic (no timestamp), so re-importing unchanged content is a
    no-op.  Provenance is honest: the originals are the operator's private
    plotting gallery files this bundle imports; no other origin is claimed.
    """
    return f"""---
name: {SKILL_ID}
description: Private visualization template bundle — generic scientific plotting templates, demo figures and the catalog manifest, imported from the operator's private plotting gallery and managed as immutable revisions in the Brain skill registry.
---

# {SKILL_ID}

Generic, reusable scientific plotting templates kept together as one
private bundle in the Brain skill registry.

## Contents

- `{CATALOG_NAME}` — the plotting catalog manifest: template ids, tiers,
  statuses, data shapes and required fields.
- `templates/` — {stats['templates']} runnable generic plotting templates
  ({', '.join(sorted(stats['template_exts']))}).
- `demo_fig/` — {stats['demos']} example figures rendered from the templates.

Bundle size: {stats['total_bytes']:,} bytes across {stats['file_count']} files.

## Provenance

Content originates from the operator's private plotting gallery catalog
(registry source label `{SKILL_SOURCE}`). This registry revision is the
managed private copy of those files — the originals are the private
gallery files this bundle was imported from, and no other origin is
claimed. The live gallery serves the accepted registry revision after
`scripts/gallery_skill_bridge.py export-to-gallery --apply` deploys it
atomically (catalog last).

## Use

Re-export the accepted revision into the live gallery root:

`python scripts/gallery_skill_bridge.py --gallery-root DIR --sync-root DIR export-to-gallery --apply`
"""


def _bundle_stats(files: dict[str, bytes]) -> dict[str, Any]:
    templates = [p for p in files if p.startswith("templates/")]
    demos = [p for p in files if p.startswith("demo_fig/")]
    return {
        "file_count": len(files),
        "total_bytes": sum(len(data) for data in files.values()),
        "templates": len(templates),
        "demos": len(demos),
        "template_exts": {Path(p).suffix for p in templates},
        "largest_file": max(
            (
                {"path": p, "size": len(data)}
                for p, data in files.items()
            ),
            key=lambda item: item["size"],
        ),
    }


def _current_revision(registry: SkillRegistry) -> int:
    try:
        return int(registry.detail(SKILL_ID)["current_revision"])
    except SkillNotFound:
        return 0


def _current_file_hashes(registry: SkillRegistry, revision: int) -> dict[str, str]:
    detail = registry.detail(SKILL_ID, revision=revision)
    return {f["path"]: f["sha256"] for f in detail["files"]}


def run_import(
    *,
    gallery_root: str | Path,
    sync_root: str | Path,
    agent: str,
    apply: bool,
) -> dict:
    """Import the gallery catalog as a (new) ``viz-templates`` revision.

    Default is a dry run: the bundle is built and fully post-check
    validated (``SkillRegistry.validate`` — no writes) and the plan is
    reported.  ``apply=True`` publishes the immutable revision.
    The gallery root is only ever read.
    """
    gallery = Path(gallery_root).expanduser().resolve()
    files, skipped = collect_bundle(gallery)
    files[SKILL_DOC] = build_skill_md(_bundle_stats(files)).encode("utf-8")
    stats = _bundle_stats(files)
    encoded = {path: base64.b64encode(data).decode("ascii") for path, data in files.items()}

    new_hashes = {path: hashlib.sha256(data).hexdigest() for path, data in files.items()}
    registry = SkillRegistry(Path(sync_root).expanduser(), limits=BUNDLE_REGISTRY_LIMITS)
    try:
        current = _current_revision(registry)
        up_to_date = (
            current > 0
            and _current_file_hashes(registry, current) == new_hashes
        )
        report: dict[str, Any] = {
            "command": "import",
            "applied": False,
            "skill_id": SKILL_ID,
            "kind": SKILL_KIND,
            "source": SKILL_SOURCE,
            "agent": agent,
            "gallery_root": str(gallery),
            "sync_root": str(Path(sync_root).expanduser().resolve()),
            "current_revision": current,
            "registry_limits": dict(BUNDLE_REGISTRY_LIMITS),
            "plan": {**stats, "skipped": skipped},
        }
        if up_to_date:
            report["up_to_date"] = True
            report["result"] = None
            report["note"] = "bundle identical to current revision; nothing published"
            return report
        report["up_to_date"] = False
        try:
            validation = registry.validate(files=encoded, kind=SKILL_KIND, source=SKILL_SOURCE)
        except SkillRegistryError as exc:
            raise BridgeError(f"registry validation rejected the bundle: {exc}") from exc
        report["plan"]["new_revision"] = current + 1
        report["validation"] = validation
        if not apply:
            report["note"] = "dry run: pass --apply to publish this revision"
            return report
        try:
            result = registry.publish(
                files=encoded,
                kind=SKILL_KIND,
                agent=agent,
                base_revision=current,
                source=SKILL_SOURCE,
                name=SKILL_ID,
                note=f"gallery bundle import: {stats['file_count']} files, {stats['total_bytes']} bytes",
            )
        except SkillRevisionConflict as exc:
            raise BridgeError(
                f"registry revision conflict for {SKILL_ID}: {exc} "
                "(re-run import to pick up the new base revision)"
            ) from exc
        except SkillRegistryError as exc:
            raise BridgeError(f"registry publish failed: {exc}") from exc
        report["applied"] = True
        report["result"] = result
        return report
    finally:
        registry.close()


# ---------------------------------------------------------------------------
# Export side: accepted registry revision -> live gallery root
# ---------------------------------------------------------------------------


def is_exportable_path(path: object) -> bool:
    """Whitelist + safety check for one registry-relative deploy path.

    Only the production gallery layout is deployable: ``catalog.yaml`` or a
    flat ``templates/<name>`` / ``demo_fig/<name>`` file with a
    gallery-served extension and a safe, non-secret segment.  Traversal,
    absolute paths, backslashes, dot segments and anything deeper are
    rejected (defense in depth on top of the registry's own validation).
    """
    if not isinstance(path, str) or not path:
        return False
    if len(path) > 200 or "\\" in path or "\x00" in path:
        return False
    if path.startswith("/") or path.startswith("~") or re.match(r"^[A-Za-z]:", path):
        return False
    segments = path.split("/")
    if len(segments) > 2:
        return False
    for segment in segments:
        if not segment or segment in (".", ".."):
            return False
        if not _SEGMENT_RE.match(segment) or segment.startswith(".") or segment.endswith("."):
            return False
        if _segment_is_secret(segment):
            return False
    if path == CATALOG_NAME:
        return True
    if len(segments) == 2 and segments[0] in DIR_EXTS:
        ext = "." + segments[1].rsplit(".", 1)[-1].lower() if "." in segments[1] else ""
        return ext in DIR_EXTS[segments[0]]
    return False


def build_deploy_plan(revision_paths: list[dict]) -> dict:
    """Split revision files into deployables (catalog LAST) and skipped.

    ``revision_paths`` items are the ``{"path", "size", "sha256"}`` dicts
    from ``SkillRegistry.detail``.  ``SKILL.md`` is registry metadata and is
    never deployed to the gallery root; non-whitelisted paths are skipped
    and reported.  Deploy order is: individual files first, ``catalog.yaml``
    last, so the live gallery starts reading new content only after every
    catalog-referenced file is already in place.
    """
    deployable: list[dict] = []
    skipped: list[dict] = []
    for entry in revision_paths:
        path = entry.get("path", "")
        if path == SKILL_DOC:
            skipped.append({"path": path, "reason": "registry metadata (SKILL.md) is never deployed"})
            continue
        if not is_exportable_path(path):
            skipped.append({"path": path, "reason": "not in the gallery layout whitelist"})
            continue
        deployable.append(entry)
    individual = sorted(
        (entry for entry in deployable if entry["path"] != CATALOG_NAME),
        key=lambda entry: entry["path"],
    )
    catalog = [entry for entry in deployable if entry["path"] == CATALOG_NAME]
    return {
        "deploy_order": individual + catalog,
        "catalog_last": bool(catalog) and (not individual or individual[-1]["path"] != CATALOG_NAME),
        "skipped": skipped,
        "catalog_present": bool(catalog),
    }


def _atomic_write(target: Path, data: bytes) -> None:
    """Write ``data`` to ``target`` atomically (temp + rename, mode 0644).

    The temp file is created in the target's own directory so the rename
    never crosses a filesystem; a crash can never leave a half-written live
    file (at worst an orphan ``.galtmp-*`` dotfile, which the gallery's
    path validation never serves).
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=".galtmp-")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, _FILE_MODE)
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            tmp.unlink()


def _resolve_export_target(gallery_root: Path, rel: str) -> Path:
    """Resolve one deploy target, refusing symlinked path components."""
    if not is_exportable_path(rel):
        raise BridgeError(f"refusing to deploy non-whitelisted path: {rel!r}")
    current = gallery_root
    for segment in rel.split("/"):
        current = current / segment
        if current.is_symlink():
            raise BridgeError(
                f"refusing to write through symlinked path component: {current}"
            )
    target = gallery_root / rel
    resolved = target.resolve()
    root_resolved = gallery_root.resolve()
    if resolved != root_resolved and root_resolved not in resolved.parents:
        raise BridgeError(f"deploy path escapes the gallery root: {rel}")
    return target


def run_export(
    *,
    gallery_root: str | Path,
    sync_root: str | Path,
    agent: str,
    apply: bool,
    revision: int | None = None,
    atomic_write=_atomic_write,
) -> dict:
    """Deploy the accepted ``viz-templates`` revision into the gallery root.

    Default is a dry run (plan only).  ``apply=True`` deploys whitelisted
    files atomically — individual files first, ``catalog.yaml`` LAST — and
    never deletes anything.  The registry is only read; the revision's
    stored bytes are re-verified against their recorded sha256 by the
    registry itself on retrieval, and every deployed file is re-hashed on
    disk after the rename.
    """
    gallery = Path(gallery_root).expanduser().resolve()
    if not gallery.is_dir():
        raise BridgeError(f"gallery root is not a directory: {gallery}")
    registry = SkillRegistry(Path(sync_root).expanduser(), limits=BUNDLE_REGISTRY_LIMITS)
    try:
        try:
            detail = registry.detail(SKILL_ID)
        except SkillNotFound as exc:
            raise BridgeError(
                f"skill {SKILL_ID!r} is not registered under {sync_root}; "
                "run import first"
            ) from exc
        rev = int(revision) if revision is not None else int(detail["current_revision"])
        if rev < 1:
            raise BridgeError(f"revision must be a positive integer, got {rev}")
        try:
            rev_detail = registry.detail(SKILL_ID, revision=rev)
        except SkillNotFound as exc:
            raise BridgeError(f"revision not found: {SKILL_ID} r{rev}") from exc

        plan = build_deploy_plan(rev_detail["files"])
        report: dict[str, Any] = {
            "command": "export-to-gallery",
            "applied": False,
            "skill_id": SKILL_ID,
            "revision": rev,
            "revision_agent": rev_detail.get("revision_agent"),
            "revision_published_at": rev_detail.get("revision_published_at"),
            "current_revision": int(detail["current_revision"]),
            "gallery_root": str(gallery),
            "sync_root": str(Path(sync_root).expanduser().resolve()),
            "agent": agent,
            "plan": {
                "file_count": len(plan["deploy_order"]),
                "total_bytes": sum(int(e.get("size") or 0) for e in plan["deploy_order"]),
                "deploy_order": [e["path"] for e in plan["deploy_order"]],
                "catalog_last": plan["catalog_last"] and plan["catalog_present"],
                "skipped": plan["skipped"],
            },
            "deleted": [],  # export never deletes: not-in-revision files stay
        }
        if not apply:
            report["note"] = "dry run: pass --apply to deploy this revision"
            return report

        deployed: list[str] = []
        expected: dict[str, str] = {}
        for entry in plan["deploy_order"]:  # catalog.yaml is last
            rel = entry["path"]
            target = _resolve_export_target(gallery, rel)
            fetched = registry.file(SKILL_ID, rel, revision=rev)
            data = base64.b64decode(fetched["content_base64"])
            if hashlib.sha256(data).hexdigest() != entry["sha256"]:
                raise BridgeError(f"content hash mismatch before deploy: {rel}")
            atomic_write(target, data)
            on_disk = hashlib.sha256(target.read_bytes()).hexdigest()
            if on_disk != entry["sha256"]:
                raise BridgeError(f"deployed file does not match recorded hash: {rel}")
            deployed.append(rel)
            expected[rel] = entry["sha256"]
            # catalog.yaml must never be deployed before the last individual file
            if rel == CATALOG_NAME and len(deployed) != len(plan["deploy_order"]):
                raise BridgeError("internal ordering error: catalog deployed too early")
        report["applied"] = True
        report["deployed"] = deployed
        report["verified"] = {
            "files_rehashed": len(expected),
            "catalog_deployed_last": deployed[-1] == CATALOG_NAME if deployed else False,
        }
        return report
    finally:
        registry.close()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _first_nonempty(*values: str) -> str:
    for value in values:
        if value and value.strip():
            return value.strip()
    return ""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gallery_skill_bridge.py",
        description=(
            "Bridge the private plotting gallery catalog and the private Brain "
            "skill registry as the immutable 'viz-templates' bundle "
            "(owned source private:viz-skills). Default is always a dry run; "
            "pass --apply to write."
        ),
    )
    parser.add_argument(
        "--gallery-root",
        default=_first_nonempty(
            os.environ.get("GALLERY_SKILL_BRIDGE_GALLERY_ROOT", ""), DEFAULT_GALLERY_ROOT
        ),
        help=f"private plotting gallery root (default: {DEFAULT_GALLERY_ROOT})",
    )
    parser.add_argument(
        "--sync-root",
        default=_first_nonempty(
            os.environ.get("GALLERY_SKILL_BRIDGE_SYNC_ROOT", ""), DEFAULT_SYNC_ROOT
        ),
        help=f"Brain skill registry sync root (default: {DEFAULT_SYNC_ROOT})",
    )
    parser.add_argument(
        "--agent",
        default=_first_nonempty(os.environ.get("GALLERY_SKILL_BRIDGE_AGENT", ""), DEFAULT_AGENT),
        help=f"agent identity recorded on publish (default: {DEFAULT_AGENT})",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    imp = sub.add_parser(
        "import",
        help="import the gallery catalog as a new viz-templates registry revision",
    )
    imp.add_argument(
        "--apply", action="store_true",
        help="publish the immutable revision (default: plan only)",
    )
    exp = sub.add_parser(
        "export-to-gallery",
        help="deploy the accepted registry revision into the gallery root",
    )
    exp.add_argument(
        "--apply", action="store_true",
        help="write files atomically, catalog.yaml last (default: plan only)",
    )
    exp.add_argument(
        "--revision", type=int, default=None,
        help="revision to deploy (default: the accepted current revision)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    base = {
        "gallery_root": args.gallery_root,
        "sync_root": args.sync_root,
        "agent": args.agent,
    }
    try:
        if args.command == "import":
            report = run_import(**base, apply=args.apply)
        elif args.command == "export-to-gallery":
            report = run_export(
                **base, apply=args.apply, revision=args.revision
            )
        else:  # pragma: no cover - argparse enforces the choices
            raise BridgeError(f"unknown command: {args.command}")
    except BridgeError as exc:
        print(json.dumps({
            "command": args.command,
            "ok": False,
            "error": str(exc),
            "gallery_root": args.gallery_root,
            "sync_root": args.sync_root,
            "agent": args.agent,
        }, ensure_ascii=False, indent=2))
        return 1
    report.setdefault("ok", True)
    print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
