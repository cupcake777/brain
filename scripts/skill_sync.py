#!/usr/bin/env python3
"""Generic portable skill sync CLI for the Hermes Brain HTTP API.

Commands:
  list    — list skills available on the server
  import  — upload a local skill directory as a new skill revision
  pull    — download a skill revision; writes files only with --apply
  usage   — report a read/execute usage event for a skill

Design and safety rules:
  * stdlib only; no subprocess, no shell execution, no git commands.
    This tool never pushes repository content and never runs skill code.
  * Brain-standard config/auth: BRAIN_URL / BRAIN_TOKEN / BRAIN_TOKEN_FILE /
    BRAIN_CA_BUNDLE env vars over ~/.config/brain/{url,token,ca-bundle}.
    HTTPS is required off-loopback. Writes always require a bearer token.
  * Path security: server-supplied and local relative paths are validated
    (no absolute paths, no "..", no backslashes, no NUL, no leading "~");
    import never follows symlinks; pull never writes or deletes through
    symlinked path components.
  * pull is explicit: without --apply it only prints a plan. With --apply
    it refuses to overwrite locally-modified files unless --force is given,
    and it never deletes remotely-removed files unless --prune is given.
    The last-pulled baseline is stored in ~/.config/brain/skill-sync/<name>.json.

The API contract is documented in docs/skills-management.md. Response shapes
are assumptions made client-side; see that document before relying on them.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import ssl
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import quote

DEFAULT_URL = "http://127.0.0.1:8083"
USER_AGENT = "skill-sync/1.0"
DEFAULT_AGENT = "skill-sync/1.0"

# Size guards so a mistyped path cannot accidentally upload huge trees.
MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_TOTAL_BYTES = 64 * 1024 * 1024
MAX_FILES = 2000

VALID_NAME_CHARS = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-")


# ---------------------------------------------------------------------------
# Config / auth (same conventions as skills/brain-loop/scripts/brain.py)
# ---------------------------------------------------------------------------

def config_dir() -> Path:
    if os.name == "nt":
        return Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming")) / "brain"
    return Path.home() / ".config" / "brain"


def _read_config(name: str) -> str:
    try:
        return (config_dir() / name).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _first_nonempty(*values: str) -> str:
    for value in values:
        if value and value.strip():
            return value.strip()
    return ""


def resolve_token() -> str:
    token_file = os.environ.get("BRAIN_TOKEN_FILE", "").strip()
    if token_file:
        try:
            token = Path(token_file).expanduser().read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise RuntimeError(f"BRAIN_TOKEN_FILE could not be read: {token_file}") from exc
        if token:
            return token
        raise RuntimeError(f"BRAIN_TOKEN_FILE is empty: {token_file}")
    return _first_nonempty(os.environ.get("BRAIN_TOKEN", ""), _read_config("token"))


def resolve_ca_bundle() -> Path | None:
    value = _first_nonempty(
        os.environ.get("BRAIN_CA_BUNDLE", ""),
        _read_config("ca-bundle"),
        os.environ.get("SSL_CERT_FILE", ""),
    )
    if not value:
        return None
    path = Path(value).expanduser()
    if not path.is_file():
        raise RuntimeError(f"configured Brain CA bundle is not a file: {path}")
    return path


def api_url() -> str:
    from urllib.parse import urlparse
    value = _first_nonempty(os.environ.get("BRAIN_URL", ""), _read_config("url"), DEFAULT_URL).rstrip("/")
    try:
        parsed = urlparse(value)
        local = parsed.hostname in ("localhost", "127.0.0.1", "::1")
        if (parsed.scheme not in ("http", "https") or not parsed.hostname
                or parsed.username or parsed.password or parsed.query or parsed.fragment
                or parsed.path or (parsed.scheme == "http" and not local)):
            raise ValueError
        _ = parsed.port
    except ValueError:
        raise RuntimeError("BRAIN_URL must be an HTTPS origin (HTTP is allowed only on loopback), without credentials/path/query") from None
    return value


def resolve_agent(explicit: str = "") -> str:
    return _first_nonempty(explicit, os.environ.get("BRAIN_AGENT", ""), DEFAULT_AGENT)


def resolve_event_id(explicit: str = "") -> str:
    return _first_nonempty(
        explicit,
        os.environ.get("BRAIN_SESSION_ID", ""),
        os.environ.get("CODEX_THREAD_ID", ""),
    )


# ---------------------------------------------------------------------------
# HTTP transport
# ---------------------------------------------------------------------------

def _dispatch(path: str, *, payload: dict[str, Any] | None, write: bool,
              optional_auth: bool, accept: str, timeout: float) -> bytes:
    from urllib.parse import urlparse
    origin = api_url()
    use_tls = urlparse(origin).scheme.casefold() == "https"
    headers = {"Accept": accept, "User-Agent": USER_AGENT}
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload, ensure_ascii=False).encode()
    if write:
        token = resolve_token()
        if not token:
            raise RuntimeError("BRAIN_TOKEN is required for skill writes (import/usage/installation reports)")
        headers["Authorization"] = f"Bearer {token}"
    elif optional_auth:
        token = resolve_token()
        if token:
            headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(f"{origin}{path}", data=data, headers=headers,
                                 method="POST" if payload is not None else "GET")
    try:
        kwargs: dict[str, Any] = {"timeout": timeout}
        if use_tls:
            ca_bundle = resolve_ca_bundle()
            if ca_bundle is not None:
                kwargs["context"] = ssl.create_default_context(cafile=str(ca_bundle))
        with urllib.request.urlopen(req, **kwargs) as response:
            return response.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")[:1000]
        raise RuntimeError(f"Brain HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Brain unavailable: {exc.reason}") from exc


def request_json(path: str, *, payload: dict[str, Any] | None = None, write: bool = False,
                 optional_auth: bool = False, timeout: float = 30) -> Any:
    body = _dispatch(path, payload=payload, write=write, optional_auth=optional_auth,
                     accept="application/json", timeout=timeout)
    return json.loads(body.decode())


def request_raw(path: str, *, write: bool = False, optional_auth: bool = False,
                timeout: float = 120) -> bytes:
    return _dispatch(path, payload=None, write=write, optional_auth=optional_auth,
                     accept="*/*", timeout=timeout)


# ---------------------------------------------------------------------------
# Path security
# ---------------------------------------------------------------------------

def validate_skill_name(name: str) -> str:
    if not name or not name[0].isalnum() or len(name) > 128:
        raise RuntimeError(f"invalid skill name: {name!r} (must start alphanumeric, max 128 chars)")
    if not set(name) <= VALID_NAME_CHARS:
        raise RuntimeError(f"invalid skill name: {name!r} (allowed: letters, digits, '.', '_', '-')")
    return name


def validate_relpath(relpath: str) -> str:
    """Validate a portable relative path from either local or server input."""
    if not relpath or "\x00" in relpath:
        raise RuntimeError(f"invalid file path: {relpath!r}")
    if relpath.startswith("~") or relpath.startswith("/") or relpath.startswith("\\"):
        raise RuntimeError(f"invalid file path (must be relative): {relpath!r}")
    if "\\" in relpath or os.path.isabs(relpath) or (len(relpath) >= 2 and relpath[1] == ":"):
        raise RuntimeError(f"invalid file path (POSIX separators only): {relpath!r}")
    parts = relpath.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise RuntimeError(f"invalid file path (traversal or empty segment): {relpath!r}")
    return relpath


def _checked_target_path(target: Path, relpath: str) -> Path:
    """Join relpath under target, refusing symlinked parent components.

    The final component may be a symlink (os.replace/unlink replace the link
    entry itself, which stays inside target), but any symlinked directory
    component above it would redirect writes outside the target and is refused.
    """
    validate_relpath(relpath)
    current = target
    parts = relpath.split("/")
    for part in parts[:-1]:
        current = current / part
        if current.is_symlink():
            raise RuntimeError(f"refusing to write through symlinked path component: {current}")
    return target.joinpath(*parts)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".skill-sync.tmp")
    if tmp.is_symlink() or tmp.exists():
        tmp.unlink()
    tmp.write_bytes(data)
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# Local skill packaging (import)
# ---------------------------------------------------------------------------

def collect_files(root: Path) -> tuple[dict[str, bytes], list[str]]:
    """Collect regular files under root. Never follows symlinks.

    Returns (files, skipped) where skipped lists relative paths of symlinks
    that were excluded for safety.
    """
    files: dict[str, bytes] = {}
    skipped: list[str] = []
    total = 0
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        filenames.sort()
        kept: list[str] = []
        for dirname in dirnames:
            candidate = Path(dirpath) / dirname
            if candidate.is_symlink():
                skipped.append(candidate.relative_to(root).as_posix())
                continue
            kept.append(dirname)
        dirnames[:] = kept
        for filename in filenames:
            candidate = Path(dirpath) / filename
            rel = candidate.relative_to(root).as_posix()
            if candidate.is_symlink():
                skipped.append(rel)
                continue
            if not candidate.is_file():
                continue
            data = candidate.read_bytes()
            if len(data) > MAX_FILE_BYTES:
                raise RuntimeError(f"file exceeds {MAX_FILE_BYTES} byte limit: {rel}")
            total += len(data)
            if total > MAX_TOTAL_BYTES:
                raise RuntimeError(f"skill directory exceeds {MAX_TOTAL_BYTES} byte total limit")
            files[validate_relpath(rel)] = data
    if not files:
        raise RuntimeError(f"no regular files found under {root}")
    if len(files) > MAX_FILES:
        raise RuntimeError(f"skill directory exceeds {MAX_FILES} file limit")
    return files, skipped


def command_import(args: argparse.Namespace) -> dict[str, Any]:
    name = validate_skill_name(args.name)
    root = Path(args.path).expanduser()
    if not root.is_dir():
        raise RuntimeError(f"skill source is not a directory: {root}")
    files, skipped = collect_files(root)
    payload = {
        "kind": args.kind,
        "source": args.source,
        "agent": resolve_agent(args.agent),
        "base_revision": args.base_revision,
        "files": {rel: base64.b64encode(data).decode("ascii") for rel, data in sorted(files.items())},
    }
    result = request_json(f"/api/skills/{quote(name, safe='')}/revisions", payload=payload, write=True)
    return {
        "status": "imported",
        "skill": name,
        "file_count": len(files),
        "skipped_links": sorted(skipped),
        "server": result,
    }


# ---------------------------------------------------------------------------
# Server manifest parsing (pull)
# ---------------------------------------------------------------------------

def parse_files_manifest(value: Any) -> dict[str, str | None]:
    """Parse the files manifest from a skill detail response.

    Accepts a list of {"path", "sha256"?} entries or a mapping
    path -> sha256 string / {"sha256": ...} entry. Returns path -> sha256-or-None.
    """
    manifest: dict[str, str | None] = {}
    if isinstance(value, dict):
        for path, meta in value.items():
            sha: str | None = None
            if isinstance(meta, str):
                sha = meta or None
            elif isinstance(meta, dict):
                sha = meta.get("sha256") or meta.get("hash") or None
            manifest[path] = sha
    elif isinstance(value, list):
        for item in value:
            if not isinstance(item, dict) or not item.get("path"):
                raise RuntimeError("files manifest entry missing 'path'")
            manifest[item["path"]] = item.get("sha256") or item.get("hash") or None
    else:
        raise RuntimeError("skill detail 'files' must be a list or mapping of paths")
    if not manifest:
        raise RuntimeError("skill detail listed no files")
    return manifest


# ---------------------------------------------------------------------------
# Pull state (baseline for local-change detection)
# ---------------------------------------------------------------------------

def _state_path(name: str) -> Path:
    return config_dir() / "skill-sync" / f"{name}.json"


def _load_state(name: str) -> dict[str, Any]:
    try:
        return json.loads(_state_path(name).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _save_state(name: str, state: dict[str, Any]) -> None:
    path = _state_path(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(path, json.dumps(state, indent=2, ensure_ascii=False).encode())


def command_pull(args: argparse.Namespace) -> dict[str, Any]:
    name = validate_skill_name(args.name)
    target = Path(args.target).expanduser() if args.target else Path.cwd() / name
    target = Path(os.path.abspath(target))
    quoted = quote(name, safe="")

    detail_path = f"/api/skills/{quoted}"
    if args.revision:
        detail_path += f"?revision={quote(args.revision, safe='')}"
    detail = request_json(detail_path, optional_auth=True)
    if not isinstance(detail, dict):
        raise RuntimeError("skill detail response was not a JSON object")
    revision = args.revision or detail.get("latest_revision") or detail.get("revision")
    if not revision:
        raise RuntimeError("skill detail did not include a revision identifier")
    revision = str(revision)
    manifest = parse_files_manifest(detail.get("files"))

    # Validate every server-supplied path before any network fetch or write.
    for path in manifest:
        validate_relpath(path)

    state = _load_state(name)
    baseline: dict[str, str] = {}
    if state.get("target") == str(target) and isinstance(state.get("files"), dict):
        baseline = {str(k): str(v) for k, v in state["files"].items()}

    downloaded: dict[str, bytes] = {}
    remote_hashes: dict[str, str] = {}
    for path in sorted(manifest):
        # Pin every file download to the same revision the manifest came
        # from: without ?revision= the server serves its current revision, so
        # a pinned pull of an older revision would fetch newer bytes (and
        # then fail the integrity check whenever the content differs).
        file_url = (
            f"/api/skills/{quoted}/files/{quote(path, safe='/')}"
            f"?revision={quote(revision, safe='')}"
        )
        data = request_raw(file_url, optional_auth=True)

        digest = _sha256(data)
        expected = manifest[path]
        if expected and expected.lower() != digest:
            raise RuntimeError(f"integrity mismatch for {path}: manifest {expected}, downloaded {digest}")
        downloaded[path] = data
        remote_hashes[path] = digest

    # Classify every local/remote file against the baseline.
    write: list[str] = []
    up_to_date: list[str] = []
    conflicts: list[dict[str, str]] = []
    existing_local = {p.as_posix() for p in _iter_local_files(target)} if target.is_dir() else set()
    for path in sorted(remote_hashes):
        local = target.joinpath(*path.split("/"))
        if not local.is_file():
            write.append(path)
            continue
        local_hash = _sha256(local.read_bytes())
        if local_hash == remote_hashes[path]:
            up_to_date.append(path)
        elif baseline.get(path) == local_hash:
            # Unchanged since the last pull of a recorded baseline: safe to update.
            write.append(path)
        else:
            # Locally modified (or unknown local content with no baseline): conflict.
            conflicts.append({"path": path, "local_sha256": local_hash, "remote_sha256": remote_hashes[path]})

    remote_deleted = sorted(set(baseline) - set(remote_hashes))
    pruned: list[str] = []
    kept_modified: list[str] = []
    for path in remote_deleted:
        local = target.joinpath(*path.split("/"))
        if not local.is_file():
            continue
        if _sha256(local.read_bytes()) == baseline.get(path):
            if args.prune and args.apply:
                _checked_target_path(target, path).unlink()
                pruned.append(path)
        else:
            kept_modified.append(path)
    untracked = sorted(existing_local - set(remote_hashes) - set(baseline))

    forced = bool(args.force and args.apply)
    result: dict[str, Any] = {
        "status": "planned" if not args.apply else "applied",
        "skill": name,
        "revision": revision,
        "target": str(target),
        "write": write,
        "up_to_date": up_to_date,
        "conflict": conflicts,
        "remote_deleted": remote_deleted,
        "pruned": pruned,
        "kept_modified": kept_modified,
        "untracked": untracked,
    }

    if not args.apply:
        return result

    # Explicit apply: write only safe files; conflicts require --force.
    written: list[str] = []
    for path in write:
        _atomic_write(_checked_target_path(target, path), downloaded[path])
        written.append(path)
    overwritten = 0
    for conflict in conflicts:
        path = conflict["path"]
        if forced:
            _atomic_write(_checked_target_path(target, path), downloaded[path])
            overwritten += 1
    result["written"] = written
    result["conflicts_overwritten"] = overwritten
    result["status"] = "applied"

    # Honest installation report: claim "installed" only when the working copy
    # now matches the revision; report "partial" when any local state was left
    # divergent — conflicting files not overwritten, or remotely-deleted files
    # kept because they were locally modified (kept_modified).
    pending = bool(written or pruned or overwritten)
    diverged = bool(kept_modified) or (bool(conflicts) and overwritten < len(conflicts))
    result["installation_reported"] = False
    if not args.no_installation_report:
        if pending or diverged:
            status = "partial" if diverged else "installed"
            try:
                request_json(f"/api/skills/{quoted}/installations", payload={
                    "agent": resolve_agent(args.agent),
                    "revision": revision,
                    "status": status,
                }, write=True)
                result["installation_reported"] = True
                result["installation_status"] = status
            except RuntimeError as exc:
                result["installation_error"] = str(exc)
        else:
            result["installation_skipped"] = "no changes applied"

    _save_state(name, {
        "name": name,
        "revision": revision,
        "target": str(target),
        "files": remote_hashes,
    })
    return result


def _iter_local_files(target: Path):
    for dirpath, dirnames, filenames in os.walk(target, followlinks=False):
        dirnames.sort()
        filenames.sort()
        for filename in filenames:
            yield Path(dirpath).relative_to(target) / filename


# ---------------------------------------------------------------------------
# usage / list
# ---------------------------------------------------------------------------

def command_usage(args: argparse.Namespace) -> dict[str, Any]:
    name = validate_skill_name(args.name)
    event_id = resolve_event_id(args.event_id)
    if not event_id:
        raise RuntimeError("event_id is required (pass --event-id or set BRAIN_SESSION_ID)")
    payload = {
        "event_id": event_id,
        "agent": resolve_agent(args.agent),
        "kind": args.kind,
    }
    result = request_json(f"/api/skills/{quote(name, safe='')}/usage", payload=payload, write=True)
    return {"status": "recorded", "skill": name, "payload": payload, "server": result}


def command_list(_: argparse.Namespace) -> Any:
    return request_json("/api/skills", optional_auth=True)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description="Generic portable Brain skill sync client")
    sub = root.add_subparsers(dest="command", required=True)

    listing = sub.add_parser("list", help="list skills available on the server")
    listing.set_defaults(handler=command_list)

    imp = sub.add_parser("import", help="upload a local skill directory as a new revision")
    imp.add_argument("name", help="skill name on the server")
    imp.add_argument("path", help="local skill directory")
    imp.add_argument("--kind", choices=["owned", "external"], default="owned",
                     help="revision kind: owned (private content) or external (third-party)")
    imp.add_argument("--source", default="", help="upstream source label/URL for external skills")
    imp.add_argument("--agent", default="", help="reporting agent (default: BRAIN_AGENT or skill-sync/1.0)")
    imp.add_argument("--base-revision", default="", help="parent revision this revision builds on")
    imp.set_defaults(handler=command_import)

    pull = sub.add_parser("pull", help="download a skill revision; apply explicitly")
    pull.add_argument("name", help="skill name on the server")
    pull.add_argument("--target", default="", help="local target directory (default: ./<name>)")
    pull.add_argument("--revision", default="", help="revision to pull (default: server's latest)")
    pull.add_argument("--apply", action="store_true", help="write files (default: plan only)")
    pull.add_argument("--force", action="store_true", help="with --apply: overwrite locally-modified files")
    pull.add_argument("--prune", action="store_true", help="with --apply: delete remotely-removed files that are locally unchanged")
    pull.add_argument("--no-installation-report", action="store_true",
                      help="skip the installation report POST after applying")
    pull.add_argument("--agent", default="", help="agent identity for the installation report")
    pull.set_defaults(handler=command_pull)

    usage = sub.add_parser("usage", help="report a skill read/execute event")
    usage.add_argument("name", help="skill name on the server")
    usage.add_argument("--event-id", default="", help="triggering event/session id (default: BRAIN_SESSION_ID)")
    usage.add_argument("--kind", choices=["read", "execute"], default="read")
    usage.add_argument("--agent", default="", help="reporting agent (default: BRAIN_AGENT or skill-sync/1.0)")
    usage.set_defaults(handler=command_usage)
    return root


def main() -> int:
    args = parser().parse_args()
    try:
        result = args.handler(args)
    except (RuntimeError, OSError, json.JSONDecodeError, ValueError) as exc:
        print(json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
