"""Private Skills asset registry for Brain.

This module is generic architecture code and contains no private content.
All skill assets (``SKILL.md`` plus scripts/templates/references) live in a
private SQLite store and file tree **under ``sync_root``**, which the repo
``.gitignore`` keeps out of source control (``sync/``, ``*.sqlite3``), so
private scripts and templates are never pushed.

Lifecycle contract
------------------
- ``publish`` accepts a full file set as a base64 dict (the HTTP boundary
  shape) plus metadata (``kind``/``source``/``agent``/``base_revision``).
  It runs post-check validation — safe relative paths, size limits, secret
  filename block, ``SKILL.md`` frontmatter, local reference resolution —
  and **auto-publishes** a new immutable revision on success. There is no
  human approval step; publication is automatic once post-checks pass, and
  failed validation keeps the previous revision untouched.
- ``base_revision`` provides optimistic concurrency: it must equal the
  skill's current revision (0 for a new skill), otherwise the publish fails
  with :class:`SkillRevisionConflict`.
- Revisions are immutable: files are written exactly once (read-only mode
  0444, never executable), content hashes are recorded and re-verified on
  retrieval; tampering raises :class:`SkillIntegrityError`.
- ``usage`` records read/execute events keyed by client-supplied idempotent
  event ids. Recording an ``execute`` event never executes anything: the
  registry has no execution surface — it never spawns a process, never
  loads skill code dynamically, and never writes executable bits.
- ``installation`` tracks per-agent install state (skill revision +
  status). Uninstalling only updates that agent's installation row — the
  original asset and its immutable revisions remain. Deleting the original
  asset is a separate ``delete`` operation and requires that no agent still
  has the skill installed.

HTTP boundary mapping for the parent's web integration
------------------------------------------------------
- POST publish: ``{"files": {"<relative path>": "<base64>"}, "kind":
  "owned"|"external", "source": "...", "agent": "...", "base_revision": N,
  "note": "..."}``
- GET list / detail / diff / file (file returns ``content_base64``)
- POST usage: ``{"event_id": "...", "action": "read"|"execute", "agent":
  "...", "revision": N}``
- POST installation: ``{"agent": "...", "action": "install"|"uninstall",
  "revision": N}``
- Error mapping: :data:`HTTP_STATUS` (validation 400, conflict 409,
  not-found 404, integrity 409).
"""
from __future__ import annotations

import base64
import binascii
import difflib
import hashlib
import json
import os
import re
import shutil
import sqlite3
import threading
import uuid
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path

import yaml

__all__ = [
    "SkillRegistry",
    "SkillRegistryError",
    "SkillValidationError",
    "SkillRevisionConflict",
    "SkillNotFound",
    "SkillIntegrityError",
    "HTTP_STATUS",
    "DEFAULT_LIMITS",
    "LIMIT_CEILINGS",
    "SKILL_REGISTRY_LIMITS_ENV",
    "limits_from_env",
]

# --- Limits (overridable via SkillRegistry(..., limits={...})) -------------

DEFAULT_LIMITS = {
    "max_files": 200,            # files per revision
    "max_file_bytes": 1_000_000,  # 1 MB per file
    "max_total_bytes": 10_000_000,  # 10 MB per revision
    "max_path_len": 200,          # characters per relative path
    "max_depth": 8,               # path segments
    "max_segment_len": 128,
    "max_diff_lines": 200,        # unified diff lines per changed file
}

# Absolute ceilings for the three asset-scale limits. No configuration path —
# environment or constructor — may lift a limit above these. The values
# mirror the production gallery bridge bundle scope
# (``scripts/gallery_skill_bridge.py`` ``BUNDLE_REGISTRY_LIMITS``) so a
# route-side raise can never outpace what the bridge itself may publish.
LIMIT_CEILINGS = {
    "max_files": 1000,                 # files per revision
    "max_file_bytes": 4 * 1024 * 1024,      # 4 MiB per file
    "max_total_bytes": 64 * 1024 * 1024,    # 64 MiB per revision
}

# Only these limit keys are configurable through the environment.
_ENV_LIMIT_KEYS = frozenset(LIMIT_CEILINGS)

# Trusted, explicit, opt-in limit overrides for registries owned by the HTTP
# layer (``hermes.skill_routes``): a JSON object of the three keys above, e.g.
# ``BRAIN_SKILL_REGISTRY_LIMITS='{"max_files":1000,"max_file_bytes":4194304,
# "max_total_bytes":67108864}'``. Values are clamped to ``LIMIT_CEILINGS``
# (fail-safe: a typo can never widen limits beyond the gallery-bridge scope),
# and the request-body caps in ``hermes.skill_routes`` scale with the
# effective limits, so oversized requests stay rejected (413). Unset →
# conservative ``DEFAULT_LIMITS``.
SKILL_REGISTRY_LIMITS_ENV = "BRAIN_SKILL_REGISTRY_LIMITS"


def limits_from_env(env: Mapping[str, str] | None = None) -> dict[str, int]:
    """Parse explicit registry limit overrides from the environment.

    Returns ``{}`` when :data:`SKILL_REGISTRY_LIMITS_ENV` is unset or blank
    (the conservative ``DEFAULT_LIMITS`` then apply unchanged). Raises
    ``ValueError`` on malformed JSON, unknown keys, or non-positive or
    non-integer values — a misconfigured raise must fail loudly at startup,
    never silently widen what the registry accepts. Values above
    :data:`LIMIT_CEILINGS` are clamped down, not rejected.
    """
    source = os.environ if env is None else env
    raw = source.get(SKILL_REGISTRY_LIMITS_ENV, "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{SKILL_REGISTRY_LIMITS_ENV} is not valid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"{SKILL_REGISTRY_LIMITS_ENV} must be a JSON object")
    unknown = sorted(set(parsed) - _ENV_LIMIT_KEYS)
    if unknown:
        raise ValueError(
            f"{SKILL_REGISTRY_LIMITS_ENV} allows only {sorted(_ENV_LIMIT_KEYS)}, "
            f"got unknown keys {unknown}"
        )
    overrides: dict[str, int] = {}
    for key, value in parsed.items():
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ValueError(
                f"{SKILL_REGISTRY_LIMITS_ENV} key {key!r} must be a positive integer"
            )
        overrides[key] = min(value, LIMIT_CEILINGS[key])
    return overrides


# --- Validation tables ------------------------------------------------------

SKILL_DOC = "SKILL.md"
# Skill ids are the frontmatter name kept verbatim (never lowercased); ASCII
# uppercase is allowed so real names such as "de-AI-writing" publish as-is.
_SKILL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,63}$")
_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_. \-]*$")
_URI_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*:")
# markdown link / image targets, e.g. ](references/protocol.md); targets
# wrapped in angle brackets (paths containing spaces) are captured whole
_LINK_TARGET_RE = re.compile(r"\]\((<[^>\n]*>|[^)\s]+)\)")
# fenced code blocks (``` or ~~~) hold illustrative examples, commands and
# template placeholders; they are stripped before reference extraction
_FENCE_LINE_RE = re.compile(r"^(`{3,}|~{3,})")
# inline code spans hold illustrative commands and paths to files that live
# outside the bundle (other packages, host paths, template placeholders);
# their content is never a required reference
_INLINE_CODE_RE = re.compile(r"`+([^`\n]+?)`+")

# Fail-closed secret filename block: exact names, exact stems, secret file
# extensions, and explicit secret words inside compound names.  Matches must
# stay exact (never substrings) so documentation such as
# credential-protection.md or tokenize.md is not blocked, while .env,
# token.json, agent-token.txt, credentials.json and keys/api-key.txt are.
_SECRET_EXACT = {
    "id_rsa", "id_dsa", "id_ed25519", "id_ecdsa", "authorized_keys", "netrc",
    ".env", ".env.local", ".env.production", ".git-credentials", ".htpasswd",
}
# whole filename stems (case-insensitive, extension ignored)
_SECRET_STEMS = {
    "token", "tokens", "secret", "secrets", "credential", "credentials",
    "password", "passwords", "passwd", "pwd", "passphrase", "apikey",
    "apikeys", "api-key", "api_key", "key", "keys", "keystore", "keyring",
    "vault",
}
# secret words that block when they appear as a complete hyphen-, underscore-
# or dot-separated token of a compound name (agent-token.txt).  Ambiguous
# words such as "credential" or "key" are deliberately exact-stem-only, so
# credential-protection.md, key-metrics.md and keyboard.py stay publishable.
_SECRET_COMPOUND_TOKENS = {
    "token", "tokens", "secret", "secrets", "password", "passwords",
    "passwd", "pwd", "passphrase", "apikey", "apikeys", "keystore",
    "keyring", "vault",
}
_SECRET_EXTENSIONS = {
    "pem", "key", "env", "p12", "pfx", "kdbx", "gpg", "ppk", "asc",
}

KINDS = ("owned", "external")
USAGE_ACTIONS = ("read", "execute")
INSTALL_ACTIONS = ("install", "uninstall")

# --- Schema -----------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS skill_assets (
  skill_id TEXT PRIMARY KEY,
  kind TEXT NOT NULL CHECK (kind IN ('owned','external')),
  source TEXT NOT NULL DEFAULT '',
  description TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','deleted')),
  current_revision INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS skill_revisions (
  skill_id TEXT NOT NULL REFERENCES skill_assets(skill_id),
  revision INTEGER NOT NULL,
  base_revision INTEGER NOT NULL,
  kind TEXT NOT NULL,
  source TEXT NOT NULL DEFAULT '',
  agent TEXT NOT NULL,
  note TEXT NOT NULL DEFAULT '',
  description TEXT NOT NULL DEFAULT '',
  published_at TEXT NOT NULL,
  file_count INTEGER NOT NULL,
  total_bytes INTEGER NOT NULL,
  PRIMARY KEY (skill_id, revision)
);
CREATE TABLE IF NOT EXISTS skill_revision_files (
  skill_id TEXT NOT NULL,
  revision INTEGER NOT NULL,
  path TEXT NOT NULL,
  size INTEGER NOT NULL,
  sha256 TEXT NOT NULL,
  PRIMARY KEY (skill_id, revision, path),
  FOREIGN KEY (skill_id, revision) REFERENCES skill_revisions(skill_id, revision)
);
CREATE TABLE IF NOT EXISTS skill_usage_events (
  event_id TEXT PRIMARY KEY,
  skill_id TEXT NOT NULL REFERENCES skill_assets(skill_id),
  revision INTEGER NOT NULL,
  action TEXT NOT NULL CHECK (action IN ('read','execute')),
  agent TEXT NOT NULL,
  recorded_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS skill_installations (
  skill_id TEXT NOT NULL REFERENCES skill_assets(skill_id),
  agent TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('installed','uninstalled')),
  revision INTEGER NOT NULL,
  installed_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (skill_id, agent)
);
CREATE INDEX IF NOT EXISTS idx_skill_usage_skill ON skill_usage_events(skill_id, action);
"""

# --- Errors -----------------------------------------------------------------


class SkillRegistryError(Exception):
    """Base class for skill registry failures."""


class SkillValidationError(SkillRegistryError):
    """Post-check validation failed; nothing was published or changed."""


class SkillRevisionConflict(SkillRegistryError):
    """base_revision does not match the skill's current revision."""

    def __init__(self, message: str, *, current_revision: int) -> None:
        super().__init__(message)
        self.current_revision = current_revision


class SkillNotFound(SkillRegistryError):
    """Skill, revision, file or installation not found (or deleted)."""


class SkillIntegrityError(SkillRegistryError):
    """Stored revision content does not match its recorded hash."""


HTTP_STATUS = {
    SkillValidationError: 400,
    SkillRevisionConflict: 409,
    SkillNotFound: 404,
    SkillIntegrityError: 409,
}


# --- Helpers ----------------------------------------------------------------


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _clean_text(value: object, field: str, *, max_len: int, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise SkillValidationError(f"{field} must be a string")
    text = value.strip()
    if len(text) > max_len:
        raise SkillValidationError(f"{field} exceeds {max_len} characters")
    if any(ord(ch) < 32 for ch in text):
        raise SkillValidationError(f"{field} contains control characters")
    if not text and not allow_empty:
        raise SkillValidationError(f"{field} is required")
    return text


def _segment_is_secret(segment: str) -> bool:
    lowered = segment.lower()
    if lowered in _SECRET_EXACT:
        return True
    stem, sep, ext = lowered.rpartition(".")
    if ext in _SECRET_EXTENSIONS:
        return True
    base = stem if sep else lowered
    if base in _SECRET_STEMS:
        return True
    tokens = re.split(r"[^a-z0-9]+", base)
    return any(token in _SECRET_COMPOUND_TOKENS for token in tokens)


def _validate_relative_path(path: object, limits: dict) -> str:
    if not isinstance(path, str) or not path:
        raise SkillValidationError("file path must be a non-empty string")
    if len(path) > limits["max_path_len"]:
        raise SkillValidationError(f"file path exceeds {limits['max_path_len']} characters: {path}")
    if "\\" in path:
        raise SkillValidationError(f"backslash separators are not allowed: {path}")
    if any(ord(ch) < 32 for ch in path):
        raise SkillValidationError(f"control characters in file path: {path!r}")
    if path.startswith("/") or path.startswith("~"):
        raise SkillValidationError(f"file path must be relative: {path}")
    if re.match(r"^[A-Za-z]:", path):
        raise SkillValidationError(f"drive-letter paths are not allowed: {path}")
    segments = path.split("/")
    if len(segments) > limits["max_depth"]:
        raise SkillValidationError(f"file path nesting exceeds {limits['max_depth']} levels: {path}")
    for segment in segments:
        if not segment:
            raise SkillValidationError(f"empty path segment in {path}")
        if len(segment) > limits["max_segment_len"]:
            raise SkillValidationError(f"path segment exceeds {limits['max_segment_len']} characters: {path}")
        if not _SEGMENT_RE.match(segment):
            raise SkillValidationError(f"unsafe characters in path segment: {segment}")
        if segment.startswith(".") or segment.endswith("."):
            raise SkillValidationError(f"dot-prefixed or dot-suffixed segments are not allowed: {segment}")
        if segment in (".", ".."):
            raise SkillValidationError(f"traversal segments are not allowed: {path}")
        if _segment_is_secret(segment):
            raise SkillValidationError(f"secret-looking filename is blocked: {segment}")
    return path


def _decode_files(files: object, limits: dict) -> dict[str, bytes]:
    if not isinstance(files, dict) or not files:
        raise SkillValidationError("files must be a non-empty {relative path: base64} dict")
    if len(files) > limits["max_files"]:
        raise SkillValidationError(f"more than {limits['max_files']} files in one revision")
    decoded: dict[str, bytes] = {}
    total = 0
    for raw_path, encoded in files.items():
        path = _validate_relative_path(raw_path, limits)
        if path in decoded:
            raise SkillValidationError(f"duplicate file path after validation: {path}")
        if not isinstance(encoded, str):
            raise SkillValidationError(f"file content for {path} must be a base64 string")
        try:
            data = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError):
            raise SkillValidationError(f"invalid base64 content for {path}") from None
        if len(data) > limits["max_file_bytes"]:
            raise SkillValidationError(
                f"file {path} is {len(data)} bytes, above the {limits['max_file_bytes']} byte limit"
            )
        total += len(data)
        if total > limits["max_total_bytes"]:
            raise SkillValidationError(
                f"revision total {total} bytes exceeds the {limits['max_total_bytes']} byte limit"
            )
        decoded[path] = data
    if SKILL_DOC not in decoded:
        raise SkillValidationError(f"{SKILL_DOC} is required at the skill root")
    return decoded


def _split_frontmatter(text: str) -> tuple[dict, str]:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        raise SkillValidationError(f"{SKILL_DOC} must begin with a '---' YAML frontmatter block")
    for index in range(1, len(lines)):
        if lines[index].strip() == "---":
            block = "\n".join(lines[1:index])
            body = "\n".join(lines[index + 1:])
            break
    else:
        raise SkillValidationError(f"{SKILL_DOC} frontmatter is not terminated by '---'")
    try:
        data = yaml.safe_load(block) or {}
    except yaml.YAMLError:
        raise SkillValidationError(f"{SKILL_DOC} frontmatter is not valid YAML") from None
    if not isinstance(data, dict):
        raise SkillValidationError(f"{SKILL_DOC} frontmatter must be a YAML mapping")
    return data, body


def _validate_frontmatter(text: str) -> tuple[str, str]:
    data, _body = _split_frontmatter(text)
    name = data.get("name")
    if not isinstance(name, str) or not _SKILL_NAME_RE.match(name):
        raise SkillValidationError(
            f"{SKILL_DOC} frontmatter 'name' must match "
            "^[A-Za-z0-9][A-Za-z0-9-]{0,63}$ (kept verbatim as the skill id)"
        )
    description = data.get("description")
    if not isinstance(description, str) or not description.strip():
        raise SkillValidationError(f"{SKILL_DOC} frontmatter 'description' is required")
    if len(description) > 1024:
        raise SkillValidationError(f"{SKILL_DOC} frontmatter 'description' exceeds 1024 characters")
    return name, description.strip()


def _strip_fenced_code_blocks(text: str) -> str:
    """Drop fenced code blocks (``` or ~~~ fences) from ``text``.

    Fenced blocks hold illustrative examples, commands and placeholder
    snippets; nothing inside them counts as a reference.  Blank placeholder
    lines keep line structure so surrounding prose stays intact.
    """
    lines: list[str] = []
    fence: str | None = None
    for line in text.splitlines():
        stripped = line.lstrip()
        if fence is None:
            opening = _FENCE_LINE_RE.match(stripped)
            if opening:
                fence = opening.group(1)[:3]
                lines.append("")
            else:
                lines.append(line)
        else:
            if stripped.startswith(fence):
                fence = None
            lines.append("")
    return "\n".join(lines)


def _normalize_reference(raw: str) -> str | None:
    target = raw.strip()
    if target.startswith("<") and target.endswith(">"):
        target = target[1:-1].strip()
    target = target.split("#", 1)[0].split("?", 1)[0].strip()
    # terminal sentence punctuation absorbed into prose mentions
    target = target.rstrip(".,;:!?\"'")
    if not target:
        return None
    while target.startswith("./"):
        target = target[2:]
    if not target or target.startswith(("/", "\\")):
        return None
    if _URI_SCHEME_RE.match(target) or target.startswith("#"):
        return None
    return target


def _is_required_file_reference(reference: str) -> bool:
    """True when ``reference`` points at a local file rather than a directory
    (``references/protocol.md`` yes, ``references/workflows/`` and bare
    placeholder words such as ``URL`` no)."""
    last_segment = reference.rsplit("/", 1)[-1]
    return "." in last_segment


def _extract_local_references(skill_md_text: str) -> set[str]:
    """Collect local file references that must ship in the same revision.

    Only explicit relative Markdown links written as running prose are
    required, e.g. ``[protocol](references/protocol.md)``.  Precision beats
    recall here: real SKILL.md files routinely *describe* paths that are not
    part of the bundle (template placeholders, files living in another
    package, on the host, or in a separate registry bundle), so anything
    that is not a real link in prose is treated as illustrative text and
    never blocks publication:

    * fenced code blocks are stripped first, and inline code spans are
      stripped second — commands such as ``Rscript templates/volcano.R``,
      stock authoring examples like ``scripts/run_tests.sh`` and
      placeholders like ``templates/{name}.R`` / ``templates/xxx.py`` are
      examples, not references;
    * bare prose mentions (``references/protocol.md`` without a link, with
      or without trailing sentence punctuation) are text, not references;
    * remote links, anchors, mailto: and placeholder targets such as
      ``[Title](URL)`` are not local references;
    * directory references (``references/workflows/``) resolve whenever the
      revision ships files under them and are ignored otherwise — they never
      block publication on their own.

    A genuinely missing *link* target still fails validation, so a broken
    skill cannot publish (see the registry tests for both directions).
    """
    prose = _INLINE_CODE_RE.sub(" ", _strip_fenced_code_blocks(skill_md_text))
    references: set[str] = set()
    for match in _LINK_TARGET_RE.finditer(prose):
        reference = _normalize_reference(match.group(1))
        if reference and _is_required_file_reference(reference):
            references.add(reference)
    return references


# --- Registry ---------------------------------------------------------------


class SkillRegistry:
    """Private skills asset registry backed by SQLite under ``sync_root``."""

    def __init__(self, sync_root: str | Path, *, limits: dict | None = None) -> None:
        self.sync_root = Path(sync_root)
        self.root = self.sync_root / "skill_registry"
        self.db_path = self.root / "skills.sqlite3"
        self.files_root = self.root / "files"
        self.limits = dict(DEFAULT_LIMITS)
        if limits:
            self.limits.update(limits)
        # Fail-safe ceiling: no construction path (env override, injected
        # limits, gallery bridge) may lift the three asset-scale limits above
        # LIMIT_CEILINGS; tightening below the defaults stays allowed.
        for key, ceiling in LIMIT_CEILINGS.items():
            value = self.limits.get(key)
            if isinstance(value, int) and not isinstance(value, bool) and value > ceiling:
                self.limits[key] = ceiling
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.files_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        for existing in (self.root, self.files_root):
            os.chmod(existing, 0o700)  # tighten pre-existing dirs too
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            self.db_path, isolation_level=None, check_same_thread=False
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        with self._lock:
            self._conn.executescript(SCHEMA)
        # Private content: skill bodies never enter version control, so the
        # database and its WAL sidecars must not depend on the process umask
        # or the home directory boundary for confidentiality. SQLite
        # re-creates -wal/-shm files, hence re-applying on every open.
        for suffix in ("", "-wal", "-shm"):
            sidecar = Path(f"{self.db_path}{suffix}")
            if sidecar.exists():
                os.chmod(sidecar, 0o600)

    # -- lifecycle -----------------------------------------------------------

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> "SkillRegistry":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def _active_skill_row(self, skill_id: object) -> sqlite3.Row:
        if not isinstance(skill_id, str) or not skill_id:
            raise SkillValidationError("skill_id must be a non-empty string")
        row = self._conn.execute(
            "SELECT * FROM skill_assets WHERE skill_id=?", (skill_id,)
        ).fetchone()
        if row is None or row["status"] != "active":
            raise SkillNotFound(f"skill not found: {skill_id}")
        return row

    def _revision_row(self, skill_id: str, revision: object) -> sqlite3.Row:
        if type(revision) is not int or revision < 1:
            raise SkillValidationError("revision must be a positive integer")
        row = self._conn.execute(
            "SELECT * FROM skill_revisions WHERE skill_id=? AND revision=?",
            (skill_id, revision),
        ).fetchone()
        if row is None:
            raise SkillNotFound(f"revision not found: {skill_id} r{revision}")
        return row

    # -- validation (pure; no writes) ----------------------------------------

    def validate(
        self, *, files: dict[str, str], kind: str, source: str = ""
    ) -> dict:
        """Run the publish post-checks without writing anything.

        Returns the summary a successful publish would produce (skill_id,
        name, description, file_count, total_bytes).
        """
        decoded = self._validate_payload(files=files, kind=kind, source=source)
        name, description = _validate_frontmatter(decoded[SKILL_DOC].decode("utf-8"))
        missing = sorted(
            ref
            for ref in _extract_local_references(decoded[SKILL_DOC].decode("utf-8"))
            if ref not in decoded
        )
        if missing:
            raise SkillValidationError(
                f"{SKILL_DOC} references files missing from the revision: {', '.join(missing)}"
            )
        return {
            "skill_id": name,
            "name": name,
            "kind": kind,
            "description": description,
            "file_count": len(decoded),
            "total_bytes": sum(len(data) for data in decoded.values()),
        }

    def _validate_payload(
        self, *, files: object, kind: object, source: object
    ) -> dict[str, bytes]:
        if kind not in KINDS:
            raise SkillValidationError(f"kind must be one of {KINDS}")
        source = _clean_text(source, "source", max_len=300, allow_empty=True)
        if kind == "external" and not source:
            raise SkillValidationError("source is required for external skills")
        return _decode_files(files, self.limits)

    # -- publish -------------------------------------------------------------

    def publish(
        self,
        *,
        files: dict[str, str],
        kind: str,
        agent: str,
        base_revision: int,
        source: str = "",
        name: str | None = None,
        note: str = "",
    ) -> dict:
        """Post-check validate then auto-publish an immutable new revision.

        ``base_revision`` must equal the skill's current revision (0 for a
        new skill) or :class:`SkillRevisionConflict` is raised. On any
        validation failure the previous revision is kept untouched.
        """
        agent = _clean_text(agent, "agent", max_len=64)
        note = _clean_text(note, "note", max_len=200, allow_empty=True)
        if type(base_revision) is not int or base_revision < 0:
            raise SkillValidationError("base_revision must be a non-negative integer")
        if name is not None:
            name = _clean_text(name, "name", max_len=64)
        decoded = self._validate_payload(files=files, kind=kind, source=source)
        skill_md_text = decoded[SKILL_DOC].decode("utf-8")
        front_name, description = _validate_frontmatter(skill_md_text)
        if name is not None and name != front_name:
            raise SkillValidationError(
                f"explicit name {name!r} does not match {SKILL_DOC} frontmatter name {front_name!r}"
            )
        skill_id = front_name
        missing = sorted(
            ref for ref in _extract_local_references(skill_md_text) if ref not in decoded
        )
        if missing:
            raise SkillValidationError(
                f"{SKILL_DOC} references files missing from the revision: {', '.join(missing)}"
            )
        note = note or ""
        source = source.strip() if isinstance(source, str) else ""
        now = _now()
        new_revision = 0
        total_bytes = sum(len(data) for data in decoded.values())
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            tmp_dir: Path | None = None
            try:
                row = self._conn.execute(
                    "SELECT status, current_revision FROM skill_assets WHERE skill_id=?",
                    (skill_id,),
                ).fetchone()
                current = row["current_revision"] if row else 0
                if row is not None and row["status"] == "deleted":
                    raise SkillValidationError(
                        f"skill {skill_id} is deleted; publish under a new name"
                    )
                if base_revision != current:
                    raise SkillRevisionConflict(
                        f"base_revision {base_revision} does not match current revision "
                        f"{current} for {skill_id}",
                        current_revision=current,
                    )
                new_revision = current + 1
                # Immutable write: temp dir, then atomic rename into r<rev>.
                skill_dir = self.files_root / skill_id
                skill_dir.mkdir(parents=True, exist_ok=True)
                tmp_dir = skill_dir / f".tmp-r{new_revision}-{uuid.uuid4().hex}"
                tmp_dir.mkdir()
                for path, data in decoded.items():
                    target = tmp_dir / path
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with open(target, "xb") as handle:
                        handle.write(data)
                    os.chmod(target, 0o444)  # read-only, not executable
                final_dir = skill_dir / f"r{new_revision}"
                if final_dir.exists():
                    # Orphaned directory left by a publish that crashed after
                    # the atomic rename but before COMMIT: no committed row
                    # can reference r<new_revision> (revision rows exist only
                    # for committed revisions <= current_revision, and holding
                    # BEGIN IMMEDIATE excludes concurrent publishers), so it
                    # is safe to replace — otherwise rename() fails with
                    # ENOTEMPTY forever.
                    shutil.rmtree(final_dir)
                os.rename(tmp_dir, final_dir)
                tmp_dir = None
                if row is None:
                    self._conn.execute(
                        "INSERT INTO skill_assets VALUES (?,?,?,?, 'active', ?, ?, ?)",
                        (skill_id, kind, source, description, new_revision, now, now),
                    )
                else:
                    updated = self._conn.execute(
                        """UPDATE skill_assets SET kind=?, source=?, description=?,
                           current_revision=?, updated_at=?
                           WHERE skill_id=? AND current_revision=?""",
                        (kind, source, description, new_revision, now, skill_id, current),
                    )
                    if updated.rowcount != 1:
                        raise SkillRevisionConflict(
                            f"concurrent modification of {skill_id}",
                            current_revision=current + 1,
                        )
                self._conn.execute(
                    """INSERT INTO skill_revisions VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        skill_id, new_revision, base_revision, kind, source,
                        agent, note, description, now, len(decoded), total_bytes,
                    ),
                )
                for path, data in decoded.items():
                    self._conn.execute(
                        "INSERT INTO skill_revision_files VALUES (?,?,?,?,?)",
                        (
                            skill_id, new_revision, path, len(data),
                            hashlib.sha256(data).hexdigest(),
                        ),
                    )
                self._conn.execute("COMMIT")
            except BaseException:
                self._conn.execute("ROLLBACK")
                if tmp_dir is not None and tmp_dir.exists():
                    shutil.rmtree(tmp_dir, ignore_errors=True)
                raise
        return {
            "skill_id": skill_id,
            "name": skill_id,
            "revision": new_revision,
            "base_revision": base_revision,
            "kind": kind,
            "source": source,
            "agent": agent,
            "note": note,
            "description": description,
            "published_at": now,
            "file_count": len(decoded),
            "total_bytes": total_bytes,
            "status": "published",
        }

    # -- retrieval -----------------------------------------------------------

    def list(self, *, kind: str | None = None, include_deleted: bool = False) -> dict:
        """Summaries of all registered skills (private registry inventory)."""
        if kind is not None and kind not in KINDS:
            raise SkillValidationError(f"kind must be one of {KINDS}")
        query = "SELECT * FROM skill_assets"
        conditions, params = [], []
        if kind:
            conditions.append("kind=?")
            params.append(kind)
        if not include_deleted:
            conditions.append("status='active'")
        if conditions:
            query += " WHERE " + " AND ".join(conditions)
        query += " ORDER BY skill_id"
        skills = []
        with self._lock:
            for row in self._conn.execute(query, params):
                skills.append(self._skill_summary(row))
        return {"count": len(skills), "skills": skills}

    def _skill_summary(self, row: sqlite3.Row) -> dict:
        skill_id = row["skill_id"]
        stats = self._conn.execute(
            """SELECT COUNT(*) file_count, COALESCE(SUM(size),0) total_bytes
               FROM skill_revision_files WHERE skill_id=? AND revision=?""",
            (skill_id, row["current_revision"]),
        ).fetchone()
        usage = self._usage_counts(skill_id)
        active = self._conn.execute(
            "SELECT COUNT(*) c FROM skill_installations WHERE skill_id=? AND status='installed'",
            (skill_id,),
        ).fetchone()["c"]
        return {
            "skill_id": skill_id,
            "kind": row["kind"],
            "source": row["source"],
            "status": row["status"],
            "current_revision": row["current_revision"],
            "description": row["description"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "file_count": stats["file_count"],
            "total_bytes": stats["total_bytes"],
            "usage": usage,
            "active_installations": active,
        }

    def _usage_counts(self, skill_id: str) -> dict:
        counts = {"read": 0, "execute": 0}
        for row in self._conn.execute(
            "SELECT action, COUNT(*) c FROM skill_usage_events WHERE skill_id=? GROUP BY action",
            (skill_id,),
        ):
            counts[row["action"]] = row["c"]
        return counts

    def detail(self, skill_id: str, *, revision: int | None = None) -> dict:
        """Full metadata, revision history, files, usage and installations."""
        with self._lock:
            row = self._active_skill_row(skill_id)
            rev = revision if revision is not None else row["current_revision"]
            revision_row = self._revision_row(skill_id, rev)
            files = [
                {"path": f["path"], "size": f["size"], "sha256": f["sha256"]}
                for f in self._conn.execute(
                    "SELECT path, size, sha256 FROM skill_revision_files "
                    "WHERE skill_id=? AND revision=? ORDER BY path",
                    (skill_id, rev),
                )
            ]
            revisions = [
                {
                    "revision": r["revision"],
                    "base_revision": r["base_revision"],
                    "kind": r["kind"],
                    "source": r["source"],
                    "agent": r["agent"],
                    "note": r["note"],
                    "published_at": r["published_at"],
                    "file_count": r["file_count"],
                    "total_bytes": r["total_bytes"],
                }
                for r in self._conn.execute(
                    "SELECT * FROM skill_revisions WHERE skill_id=? ORDER BY revision DESC",
                    (skill_id,),
                )
            ]
            events = [
                {
                    "event_id": e["event_id"],
                    "action": e["action"],
                    "agent": e["agent"],
                    "revision": e["revision"],
                    "recorded_at": e["recorded_at"],
                }
                for e in self._conn.execute(
                    "SELECT * FROM skill_usage_events WHERE skill_id=? ORDER BY rowid DESC LIMIT 20",
                    (skill_id,),
                )
            ]
            installations = [
                {
                    "agent": i["agent"],
                    "status": i["status"],
                    "revision": i["revision"],
                    "installed_at": i["installed_at"],
                    "updated_at": i["updated_at"],
                }
                for i in self._conn.execute(
                    "SELECT * FROM skill_installations WHERE skill_id=? ORDER BY agent",
                    (skill_id,),
                )
            ]
        return {
            "skill_id": skill_id,
            "kind": row["kind"],
            "source": row["source"],
            "status": row["status"],
            "description": row["description"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "current_revision": row["current_revision"],
            "revision": revision_row["revision"],
            "revision_agent": revision_row["agent"],
            "revision_published_at": revision_row["published_at"],
            "files": files,
            "revisions": revisions,
            "usage": {**self._usage_counts(skill_id), "events": events},
            "installations": installations,
        }

    def file(self, skill_id: str, path: str, *, revision: int | None = None) -> dict:
        """Retrieve one file's content (base64) from an immutable revision.

        The stored bytes are re-hashed against the recorded sha256; any
        mismatch (tampering) raises :class:`SkillIntegrityError`.
        """
        with self._lock:
            row = self._active_skill_row(skill_id)
            rev = revision if revision is not None else row["current_revision"]
            self._revision_row(skill_id, rev)
            file_row = self._conn.execute(
                "SELECT size, sha256 FROM skill_revision_files WHERE skill_id=? AND revision=? AND path=?",
                (skill_id, rev, path),
            ).fetchone()
        if file_row is None:
            raise SkillNotFound(f"file not found in {skill_id} r{rev}: {path}")
        disk_path = self.files_root / skill_id / f"r{rev}" / path
        try:
            resolved = disk_path.resolve()
            revision_root = (self.files_root / skill_id / f"r{rev}").resolve()
            if revision_root != resolved and revision_root not in resolved.parents:
                raise SkillIntegrityError(f"stored path escaped revision directory: {path}")
            data = resolved.read_bytes()
        except FileNotFoundError:
            raise SkillIntegrityError(
                f"stored file missing for {skill_id} r{rev}: {path}"
            ) from None
        if len(data) != file_row["size"] or hashlib.sha256(data).hexdigest() != file_row["sha256"]:
            raise SkillIntegrityError(
                f"stored file does not match recorded hash: {skill_id} r{rev} {path}"
            )
        return {
            "skill_id": skill_id,
            "revision": rev,
            "path": path,
            "size": len(data),
            "sha256": file_row["sha256"],
            "content_base64": base64.b64encode(data).decode("ascii"),
        }

    def diff(self, skill_id: str, *, from_revision: int, to_revision: int) -> dict:
        """Per-file diff between two immutable revisions of a skill."""
        with self._lock:
            self._active_skill_row(skill_id)
            self._revision_row(skill_id, from_revision)
            self._revision_row(skill_id, to_revision)
            if from_revision == to_revision:
                raise SkillValidationError("from_revision and to_revision must differ")
            old = {
                f["path"]: f
                for f in self._conn.execute(
                    "SELECT path, size, sha256 FROM skill_revision_files "
                    "WHERE skill_id=? AND revision=?",
                    (skill_id, from_revision),
                )
            }
            new = {
                f["path"]: f
                for f in self._conn.execute(
                    "SELECT path, size, sha256 FROM skill_revision_files "
                    "WHERE skill_id=? AND revision=?",
                    (skill_id, to_revision),
                )
            }
        entries = []
        summary = {"added": 0, "removed": 0, "modified": 0, "unchanged": 0}
        for path in sorted(set(old) | set(new)):
            old_row, new_row = old.get(path), new.get(path)
            if old_row is None:
                status = "added"
            elif new_row is None:
                status = "removed"
            elif old_row["sha256"] != new_row["sha256"]:
                status = "modified"
            else:
                summary["unchanged"] += 1
                continue
            summary[status] += 1
            entry = {
                "path": path,
                "status": status,
                "old_size": old_row["size"] if old_row else None,
                "new_size": new_row["size"] if new_row else None,
                "old_sha256": old_row["sha256"] if old_row else None,
                "new_sha256": new_row["sha256"] if new_row else None,
            }
            if status == "modified" and (
                entry["old_size"] or entry["new_size"] or 0
            ) <= 200_000:
                entry["text_diff"] = self._text_diff(
                    skill_id, path, from_revision, to_revision
                )
            entries.append(entry)
        return {
            "skill_id": skill_id,
            "from_revision": from_revision,
            "to_revision": to_revision,
            "summary": summary,
            "files": entries,
        }

    def _text_diff(
        self, skill_id: str, path: str, from_revision: int, to_revision: int
    ) -> list[str]:
        limit = self.limits["max_diff_lines"]
        try:
            old_text = self._read_revision_text(skill_id, path, from_revision)
            new_text = self._read_revision_text(skill_id, path, to_revision)
        except (SkillIntegrityError, UnicodeDecodeError):
            return []
        lines = list(
            difflib.unified_diff(
                old_text.splitlines(),
                new_text.splitlines(),
                fromfile=f"r{from_revision}:{path}",
                tofile=f"r{to_revision}:{path}",
                lineterm="",
            )
        )
        if len(lines) > limit:
            lines = lines[:limit]
            lines.append(f"... diff truncated at {limit} lines ...")
        return lines

    def _read_revision_text(self, skill_id: str, path: str, revision: int) -> str:
        result = self.file(skill_id, path, revision=revision)
        return base64.b64decode(result["content_base64"]).decode("utf-8")

    # -- usage ---------------------------------------------------------------

    def usage(
        self,
        *,
        skill_id: str,
        event_id: str,
        action: str,
        agent: str,
        revision: int | None = None,
    ) -> dict:
        """Record a read/execute usage event, idempotent on ``event_id``.

        Recording an ``execute`` event never executes anything — the
        registry has no execution surface; events are telemetry only.
        """
        event_id = _clean_text(event_id, "event_id", max_len=128)
        agent = _clean_text(agent, "agent", max_len=64)
        if action not in USAGE_ACTIONS:
            raise SkillValidationError(f"action must be one of {USAGE_ACTIONS}")
        now = _now()
        with self._lock:
            row = self._active_skill_row(skill_id)
            rev = revision if revision is not None else row["current_revision"]
            self._revision_row(skill_id, rev)
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                existing = self._conn.execute(
                    "SELECT * FROM skill_usage_events WHERE event_id=?", (event_id,)
                ).fetchone()
                if existing is not None:
                    self._conn.execute("COMMIT")
                    return {
                        "event_id": existing["event_id"],
                        "skill_id": existing["skill_id"],
                        "action": existing["action"],
                        "agent": existing["agent"],
                        "revision": existing["revision"],
                        "recorded_at": existing["recorded_at"],
                        "first": False,
                    }
                self._conn.execute(
                    "INSERT INTO skill_usage_events VALUES (?,?,?,?,?,?)",
                    (event_id, skill_id, rev, action, agent, now),
                )
                self._conn.execute("COMMIT")
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
        return {
            "event_id": event_id,
            "skill_id": skill_id,
            "action": action,
            "agent": agent,
            "revision": rev,
            "recorded_at": now,
            "first": True,
        }

    # -- installations -------------------------------------------------------

    def installation(
        self,
        *,
        skill_id: str,
        agent: str,
        action: str,
        revision: int | None = None,
    ) -> dict:
        """Install or uninstall a skill revision for one agent.

        Uninstall only updates the agent's installation row; the original
        asset and its immutable revisions are untouched. Deleting the asset
        is the separate :meth:`delete` operation.
        """
        agent = _clean_text(agent, "agent", max_len=64)
        if action not in INSTALL_ACTIONS:
            raise SkillValidationError(f"action must be one of {INSTALL_ACTIONS}")
        now = _now()
        with self._lock:
            row = self._active_skill_row(skill_id)
            if action == "install":
                rev = revision if revision is not None else row["current_revision"]
                self._revision_row(skill_id, rev)
                existing = self._conn.execute(
                    "SELECT * FROM skill_installations WHERE skill_id=? AND agent=?",
                    (skill_id, agent),
                ).fetchone()
                installed_at = existing["installed_at"] if existing else now
                changed = not existing or (
                    existing["status"] != "installed" or existing["revision"] != rev
                )
                with self._conn:
                    self._conn.execute(
                        """INSERT INTO skill_installations VALUES (?,?,?,?,?,?)
                           ON CONFLICT(skill_id, agent) DO UPDATE SET
                           status='installed', revision=excluded.revision,
                           installed_at=excluded.installed_at, updated_at=excluded.updated_at""",
                        (skill_id, agent, "installed", rev, installed_at, now),
                    )
                status = "installed"
            else:
                existing = self._conn.execute(
                    "SELECT * FROM skill_installations WHERE skill_id=? AND agent=?",
                    (skill_id, agent),
                ).fetchone()
                if existing is None:
                    raise SkillNotFound(
                        f"skill {skill_id} is not installed by agent {agent}"
                    )
                changed = existing["status"] != "uninstalled"
                with self._conn:
                    self._conn.execute(
                        """UPDATE skill_installations SET status='uninstalled',
                           updated_at=? WHERE skill_id=? AND agent=?""",
                        (now, skill_id, agent),
                    )
                rev = existing["revision"]
                installed_at = existing["installed_at"]
                status = "uninstalled"
        return {
            "skill_id": skill_id,
            "agent": agent,
            "status": status,
            "revision": rev,
            "installed_at": installed_at,
            "updated_at": now,
            "changed": changed,
        }

    # -- delete (separate from uninstall) -------------------------------------

    def delete(self, *, skill_id: str, agent: str, base_revision: int) -> dict:
        """Delete the original asset from the registry.

        Requires that no agent still has the skill installed (uninstall
        first). Revision files stay on disk — revisions are immutable —
        but the skill disappears from list/detail/file/usage/installation.
        """
        agent = _clean_text(agent, "agent", max_len=64)
        if type(base_revision) is not int or base_revision < 0:
            raise SkillValidationError("base_revision must be a non-negative integer")
        now = _now()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT status, current_revision FROM skill_assets WHERE skill_id=?",
                    (skill_id,),
                ).fetchone()
                if row is None or row["status"] != "active":
                    raise SkillNotFound(f"skill not found: {skill_id}")
                if base_revision != row["current_revision"]:
                    raise SkillRevisionConflict(
                        f"base_revision {base_revision} does not match current revision "
                        f"{row['current_revision']} for {skill_id}",
                        current_revision=row["current_revision"],
                    )
                active = self._conn.execute(
                    "SELECT COUNT(*) c FROM skill_installations "
                    "WHERE skill_id=? AND status='installed'",
                    (skill_id,),
                ).fetchone()["c"]
                if active:
                    raise SkillValidationError(
                        f"{active} agent(s) still have {skill_id} installed; "
                        "uninstall before deleting the original asset"
                    )
                revisions = self._conn.execute(
                    "SELECT COUNT(*) c FROM skill_revisions WHERE skill_id=?",
                    (skill_id,),
                ).fetchone()["c"]
                uninstalled = self._conn.execute(
                    "SELECT COUNT(*) c FROM skill_installations "
                    "WHERE skill_id=? AND status='uninstalled'",
                    (skill_id,),
                ).fetchone()["c"]
                self._conn.execute(
                    "UPDATE skill_assets SET status='deleted', updated_at=? WHERE skill_id=?",
                    (now, skill_id),
                )
                self._conn.execute("COMMIT")
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
        return {
            "skill_id": skill_id,
            "status": "deleted",
            "deleted_by": agent,
            "deleted_at": now,
            "revisions_kept": revisions,
            "uninstalled_agents": uninstalled,
        }
