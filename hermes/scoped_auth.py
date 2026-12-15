"""Server-owned scoped token registry for Brain multi-agent access."""
from __future__ import annotations

import hashlib
import hmac
import json
import re
from pathlib import Path
from threading import RLock
from typing import Any
from urllib.parse import unquote

from fastapi import Request

from hermes.event_store import Principal


class ScopedAuthError(RuntimeError):
    pass


# Skill registry ids this registry may allowlist (same shape as the route
# name validation in hermes.skill_routes; no wildcards — matching is exact).
_SKILL_ID_RE = re.compile(r"^[A-Za-z0][A-Za-z0-9._-]{0,127}$")


class ScopedPrincipalRegistry:
    """Resolve bearer tokens to bounded actor/workspace/project principals.

    Registry files store SHA-256 token digests only. The request may select a
    project through ``X-Brain-Project`` only when that project is explicitly
    listed or the trusted registry grants ``*``. The header selects scope; it
    never grants scope.
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._lock = RLock()
        self._file_signature: tuple[int, int, int] | None = None
        self._records: tuple[dict[str, Any], ...] = ()

    @staticmethod
    def token_digest(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def _load(self) -> tuple[dict[str, Any], ...]:
        with self._lock:
            try:
                stat = self.path.stat()
            except OSError as exc:
                raise ScopedAuthError("scoped principal registry unavailable") from exc
            signature = (stat.st_ino, stat.st_size, stat.st_mtime_ns)
            if signature == self._file_signature:
                return self._records
            try:
                payload = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise ScopedAuthError("invalid scoped principal registry") from exc
            if not isinstance(payload, dict) or payload.get("version") != 1:
                raise ScopedAuthError("unsupported scoped principal registry")
            rows = payload.get("tokens")
            if not isinstance(rows, list):
                raise ScopedAuthError("scoped principal registry tokens must be a list")
            records: list[dict[str, Any]] = []
            seen: set[str] = set()
            for raw in rows:
                if not isinstance(raw, dict):
                    raise ScopedAuthError("invalid scoped principal record")
                digest = raw.get("token_sha256")
                actor = raw.get("actor")
                workspace = raw.get("workspace")
                projects = raw.get("projects")
                permissions = raw.get("permissions")
                # Optional per-record skill allowlist. Existing records
                # without the field stay valid (preserved validation); an
                # absent or empty allowlist simply grants no skill asset —
                # permissions alone never unlock the skill registry.
                skills = raw.get("skills", [])
                if (
                    not isinstance(digest, str)
                    or len(digest) != 64
                    or not isinstance(actor, str)
                    or not actor
                    or not isinstance(workspace, str)
                    or not workspace
                    or not isinstance(projects, list)
                    or not projects
                    or not all(isinstance(x, str) and x for x in projects)
                    or not isinstance(permissions, list)
                    or not all(isinstance(x, str) and x for x in permissions)
                    or not isinstance(skills, list)
                    or not all(
                        isinstance(x, str) and _SKILL_ID_RE.match(x) for x in skills
                    )
                    or len(set(skills)) != len(skills)
                ):
                    raise ScopedAuthError("invalid scoped principal fields")
                if digest in seen:
                    raise ScopedAuthError("duplicate scoped token digest")
                seen.add(digest)
                records.append(
                    {
                        "name": str(raw.get("name") or actor),
                        "token_sha256": digest.lower(),
                        "actor": actor,
                        "workspace": workspace,
                        "projects": tuple(projects),
                        "permissions": frozenset(permissions),
                        "skills": frozenset(skills),
                        "default_project": str(raw.get("default_project") or projects[0]),
                    }
                )
            self._records = tuple(records)
            self._file_signature = signature
            return self._records

    @staticmethod
    def _bearer(request: Request) -> str | None:
        value = request.headers.get("authorization", "")
        if not value.startswith("Bearer "):
            return None
        token = value[7:].strip()
        return token or None

    def record_for_request(self, request: Request) -> dict[str, Any] | None:
        token = self._bearer(request)
        if token is None:
            return None
        digest = self.token_digest(token)
        try:
            rows = self._load()
        except ScopedAuthError:
            return None
        for row in rows:
            if hmac.compare_digest(row["token_sha256"], digest):
                return row
        return None

    def authenticate(self, request: Request, *, permission: str) -> Principal | None:
        row = self.record_for_request(request)
        if row is None or permission not in row["permissions"]:
            return None
        selected = request.headers.get("x-brain-project", "").strip()
        project = selected or row["default_project"]
        projects = row["projects"]
        if project not in projects and "*" not in projects:
            return None
        return Principal(actor=row["actor"], workspace=row["workspace"], project=project)

    @staticmethod
    def _skill_http_authority(row: dict[str, Any], path: str, method: str) -> bool:
        """Bounded authority for the private skill registry API.

        Scoped principals only ever reach the JSON API — browser pages under
        ``/skills`` are never granted here, so the outer middleware keeps
        redirecting/denying them. ``GET /api/skills`` needs read authority
        (the handler still filters rows down to the allowlist). Every
        individual-skill path requires the exact skill id to be listed in
        the record's ``skills`` allowlist plus the matching operation
        permission: reads take ``skills:read``/``skills:write``, publishing
        takes ``skills:write``, usage telemetry takes ``skills:usage``,
        install reports take ``skills:install``. DELETE (and any other
        method) is never granted to a scoped token, and an absent or empty
        allowlist denies every individual skill even when permissions are
        set.
        """
        permissions = row["permissions"]
        if path == "/api/skills":
            if method != "GET":
                return False
            return "skills:read" in permissions or "skills:write" in permissions
        rest = path[len("/api/skills/"):]
        raw_name, _, raw_tail = rest.partition("/")
        skill_id = unquote(raw_name)
        if not skill_id or skill_id not in row["skills"]:
            return False  # exact id match; no allowlist ⇒ no asset access
        if method == "GET":
            return "skills:read" in permissions or "skills:write" in permissions
        if method != "POST":
            return False  # DELETE/PUT/PATCH never granted to scoped tokens
        if raw_tail == "revisions":
            return "skills:write" in permissions
        if raw_tail == "usage":
            return "skills:usage" in permissions
        if raw_tail == "installations":
            return "skills:install" in permissions
        return False

    def authorize_http(self, request: Request) -> bool:
        """Allow outer auth middleware to pass only explicitly permitted calls."""
        row = self.record_for_request(request)
        if row is None:
            return False
        path = request.url.path
        method = request.method.upper()
        if path == "/api/skills" or path.startswith("/api/skills/"):
            return self._skill_http_authority(row, path, method)
        permission: str | None = None
        if path.startswith("/api/v2/brain/events"):
            permission = "events:write" if method in {"POST", "PUT", "PATCH", "DELETE"} else "events:read"
        elif path.startswith("/api/v2/brain/proposals"):
            if path.endswith("/transition") and method == "POST":
                permission = "proposals:review"
            else:
                permission = "proposals:write" if method in {"POST", "PUT", "PATCH", "DELETE"} else "proposals:read"
        elif path == "/api/v1/brain/outcome":
            permission = "outcomes:write"
        elif path == "/api/v1/brain/health" and method == "GET":
            permission = "knowledge:read"
        elif method == "GET" and (path.startswith("/skills/brain-loop/") or path.startswith("/exports/global/")):
            permission = "knowledge:read"
        elif path.startswith("/api/v1/brain/proposals/") and method == "GET":
            permission = "proposals:read"
        elif path == "/api/v1/brain/propose":
            permission = "proposals:write"
        elif (path == '/api/v1/brain/evidence-requests' and method == 'GET') or (
            path.startswith('/api/v1/brain/evidence-requests/') and path.endswith('/reply') and method == 'POST'
        ):
            permission = 'proposals:write'
        elif path == "/api/v1/brain/finalize":
            permission = "outcomes:write"
        elif path == "/api/v1/brain/sources/retrieve":
            permission = "sources:read"
        elif path in {"/api/v1/brain/retrieve", "/api/v1/brain/environment-export"} and method == "POST":
            permission = "knowledge:read"
        return permission is not None and permission in row["permissions"]

    def can_reply(self, *, actor: str, workspace: str, project: str) -> bool:
        try:
            records = self._load()
        except ScopedAuthError:
            return False
        return any(row['actor'] == actor and row['workspace'] == workspace and
                   'proposals:write' in row['permissions'] and
                   (project in row['projects'] or '*' in row['projects']) for row in records)
