"""End-to-end scoped-token authorization tests for the skill registry.

Exercises the real ``TokenAuthMiddleware`` + ``CSRFMiddleware`` stack mounted
exactly the way ``hermes.app.create_app`` mounts it, on top of the actual
skill registry routes, with a synthetic scoped token shaped like the existing
production credentials (actor/workspace/projects/permissions plus the new
optional ``skills`` allowlist — the token value itself is synthetic, no
production secret is touched).

Security contract under test:

* a scoped token sees ONLY its allowlisted skills — the list endpoint
  filters rows (and ``count``), so unlisted skills never leak metadata;
* files, revisions, detail and diff of allowlisted skills are readable;
* any other skill is denied (middleware fails closed with 401, and the
  handler-level guard denies with 403 when the outer middleware is absent);
* DELETE is never granted to a scoped token, even for an allowlisted skill;
* old-style tokens (no ``skills:*`` permissions) and unknown tokens are
  denied;
* usage/install/publish must report the authenticated actor — impersonating
  another agent is rejected, and recorded events keep the actor identity;
* browser pages under ``/skills`` are denied to scoped tokens;
* a record without a ``skills`` allowlist gets no skill asset access even
  when all four skills permissions are set (default deny);
* registry validation accepts records without the allowlist (preserved) and
  rejects malformed allowlists.
"""
from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from hermes.auth import CSRFMiddleware, TokenAuthMiddleware
from hermes.scoped_auth import ScopedAuthError, ScopedPrincipalRegistry
from hermes.skill_registry import SkillRegistry
from hermes.skill_routes import register_skill_routes

AUTH_TOKEN = "scoped-suite-owner-token"
SCOPED_TOKEN = "synthetic-hpc-scoped-token-1749"
READONLY_TOKEN = "synthetic-readonly-token-1749"
OLD_TOKEN = "synthetic-legacy-token-1749"
NOALLOW_TOKEN = "synthetic-noallowlist-token-1749"
ACTOR = "hpc-plot-bridge"
ALLOWED_SKILLS = ("viz-templates", "beta-skill")  # exactly two
DENIED_SKILL = "gamma-skill"

OWNER_HEADERS = {"Authorization": f"Bearer {AUTH_TOKEN}"}
SCOPED_HEADERS = {"Authorization": f"Bearer {SCOPED_TOKEN}"}
HTML_HEADERS = {"Accept": "text/html"}


def _b64(text: str) -> str:
    return base64.b64encode(text.encode()).decode()


def _files_for(name: str, marker: str = "See the") -> dict:
    skill_md = (
        "---\n"
        f"name: {name}\n"
        f"description: Scoped test skill {name}\n"
        "---\n\n"
        f"# Demo\n\n{marker} the [protocol](references/protocol.md).\n"
    )
    return {
        "SKILL.md": _b64(skill_md),
        "references/protocol.md": _b64("# Protocol\n\nSteps.\n"),
    }


def _scoped_registry_file(
    path: Path,
    *,
    token: str,
    permissions: list[str],
    skills: list[str] | None = None,
    actor: str = ACTOR,
) -> Path:
    """Write a scoped principal registry with one synthetic credential."""
    record = {
        "name": actor,
        "token_sha256": ScopedPrincipalRegistry.token_digest(token),
        "actor": actor,
        "workspace": "ws-hpc",
        "projects": ["general"],
        "permissions": permissions,
    }
    if skills is not None:
        record["skills"] = skills
    path.write_text(json.dumps({"version": 1, "tokens": [record]}))
    return path


def _build_app(
    base_dir: Path,
    *,
    scoped_file: Path,
    registry: SkillRegistry | None = None,
    auth: bool = True,
) -> tuple[FastAPI, SkillRegistry]:
    """Mount the skill routes with the production middleware stack."""
    app = FastAPI()
    store = registry if registry is not None else SkillRegistry(base_dir / "registry")
    scoped = ScopedPrincipalRegistry(scoped_file)
    register_skill_routes(app, base_dir / "registry", registry=store, scoped_registry=scoped)
    if auth:
        # Same order as hermes.app.create_app: CSRF first, TokenAuth last,
        # so TokenAuthMiddleware is the outermost gate.
        app.add_middleware(
            CSRFMiddleware,
            auth_token=AUTH_TOKEN,
            csrf_secret="scoped-suite-csrf-secret",
            scoped_registry=scoped,
        )
        app.add_middleware(TokenAuthMiddleware, auth_token=AUTH_TOKEN, scoped_registry=scoped)
    return app, store


def _seed(store: SkillRegistry, *names: str) -> None:
    for name in names:
        store.publish(
            files=_files_for(name),
            kind="owned",
            agent="operator",
            base_revision=0,
            name=name,
        )


@pytest.fixture()
def env(tmp_path: Path):
    """Full stack + a middleware-less app sharing the same registry."""
    scoped_file = _scoped_registry_file(
        tmp_path / "scoped.json",
        token=SCOPED_TOKEN,
        permissions=["skills:read", "skills:write", "skills:usage", "skills:install"],
        skills=list(ALLOWED_SKILLS),
    )
    app, store = _build_app(tmp_path, scoped_file=scoped_file)
    _seed(store, "viz-templates", "beta-skill", "gamma-skill")
    client = TestClient(app, follow_redirects=False)
    # Same registry, no outer middleware: exercises the handler-level guard.
    direct_app, _ = _build_app(
        tmp_path, scoped_file=scoped_file, registry=store, auth=False
    )
    direct = TestClient(direct_app)
    return client, direct, store


# ---------------------------------------------------------------------------
# Middleware contract (ScopedPrincipalRegistry.authorize_http)
# ---------------------------------------------------------------------------


def _request(method: str, path: str, token: str) -> Request:
    return Request(
        scope={
            "type": "http",
            "method": method,
            "path": path,
            "query_string": b"",
            "headers": [(b"authorization", f"Bearer {token}".encode())],
        }
    )


def test_authorize_http_skill_authority_matrix(tmp_path):
    scoped_file = _scoped_registry_file(
        tmp_path / "scoped.json",
        token=SCOPED_TOKEN,
        permissions=["skills:read", "skills:write", "skills:usage", "skills:install"],
        skills=list(ALLOWED_SKILLS),
    )
    registry = ScopedPrincipalRegistry(scoped_file)
    allowed = [
        ("GET", "/api/skills"),
        ("GET", "/api/skills/viz-templates"),
        ("GET", "/api/skills/beta-skill/revisions"),
        ("GET", "/api/skills/viz-templates/files/SKILL.md"),
        ("GET", "/api/skills/viz-templates/files/references/protocol.md"),
        ("GET", "/api/skills/beta-skill/diff"),
        ("POST", "/api/skills/viz-templates/revisions"),
        ("POST", "/api/skills/viz-templates/usage"),
        ("POST", "/api/skills/beta-skill/installations"),
    ]
    for method, path in allowed:
        assert registry.authorize_http(_request(method, path, SCOPED_TOKEN)), (method, path)
    denied = [
        ("GET", "/api/skills/gamma-skill"),  # not in the allowlist
        ("GET", "/api/skills/gamma-skill/files/SKILL.md"),
        ("POST", "/api/skills/gamma-skill/usage"),
        ("DELETE", "/api/skills/viz-templates"),  # never for scoped tokens
        ("PUT", "/api/skills/viz-templates"),
        ("GET", "/skills"),  # browser UI never granted
        ("GET", "/skills/viz-templates"),
        ("POST", "/api/skills"),  # only the GET list is granted
        ("GET", "/api/skills/"),
    ]
    for method, path in denied:
        assert not registry.authorize_http(_request(method, path, SCOPED_TOKEN)), (method, path)


def test_authorize_http_operation_specific_permissions(tmp_path):
    scoped_file = _scoped_registry_file(
        tmp_path / "scoped.json",
        token=READONLY_TOKEN,
        permissions=["skills:read"],
        skills=list(ALLOWED_SKILLS),
    )
    registry = ScopedPrincipalRegistry(scoped_file)
    assert registry.authorize_http(_request("GET", "/api/skills", READONLY_TOKEN))
    assert registry.authorize_http(_request("GET", "/api/skills/viz-templates", READONLY_TOKEN))
    assert not registry.authorize_http(
        _request("POST", "/api/skills/viz-templates/revisions", READONLY_TOKEN)
    )
    assert not registry.authorize_http(
        _request("POST", "/api/skills/viz-templates/usage", READONLY_TOKEN)
    )
    assert not registry.authorize_http(
        _request("POST", "/api/skills/viz-templates/installations", READONLY_TOKEN)
    )


# ---------------------------------------------------------------------------
# End-to-end: list filtering and reads
# ---------------------------------------------------------------------------


def test_list_returns_exactly_the_two_allowed_skills(env):
    client, _, _ = env
    response = client.get("/api/skills", headers=SCOPED_HEADERS)
    assert response.status_code == 200
    body = response.json()
    assert body["count"] == 2
    assert {row["skill_id"] for row in body["skills"]} == set(ALLOWED_SKILLS)
    # No metadata of the unlisted skill leaks anywhere in the response.
    assert DENIED_SKILL not in response.text
    assert "upstream" not in response.text


def test_allowed_skill_detail_files_and_revisions(env):
    client, _, _ = env
    detail = client.get("/api/skills/viz-templates", headers=SCOPED_HEADERS)
    assert detail.status_code == 200
    assert detail.json()["skill_id"] == "viz-templates"

    revisions = client.get("/api/skills/viz-templates/revisions", headers=SCOPED_HEADERS)
    assert revisions.status_code == 200
    assert revisions.json()["count"] == 1
    assert revisions.json()["revisions"][0]["revision"] == 1

    file_response = client.get(
        "/api/skills/viz-templates/files/SKILL.md", headers=SCOPED_HEADERS
    )
    assert file_response.status_code == 200
    assert file_response.headers["content-type"].startswith("application/octet-stream")
    assert file_response.headers["x-content-type-options"] == "nosniff"
    assert file_response.headers["content-disposition"].startswith("attachment")
    assert b"name: viz-templates" in file_response.content

    nested = client.get(
        "/api/skills/viz-templates/files/references/protocol.md",
        headers=SCOPED_HEADERS,
    )
    assert nested.status_code == 200
    assert nested.content == b"# Protocol\n\nSteps.\n"

    assert client.get("/api/skills/beta-skill", headers=SCOPED_HEADERS).status_code == 200


# ---------------------------------------------------------------------------
# End-to-end: denials
# ---------------------------------------------------------------------------


def test_unlisted_skill_denied_at_middleware_and_handler(env):
    client, direct, _ = env
    paths = (
        f"/api/skills/{DENIED_SKILL}",
        f"/api/skills/{DENIED_SKILL}/revisions",
        f"/api/skills/{DENIED_SKILL}/files/SKILL.md",
    )
    for path in paths:
        # Real stack: TokenAuthMiddleware fails closed before the handler.
        rejected = client.get(path, headers=SCOPED_HEADERS)
        assert rejected.status_code == 401, path
        assert rejected.json()["detail"] == "unauthorized"
        # Defense in depth: handler guard denies even without middleware.
        direct_rejected = direct.get(path, headers=SCOPED_HEADERS)
        assert direct_rejected.status_code == 403, path
        assert "allowlist" in direct_rejected.json()["detail"]


def test_deletion_denied_for_scoped_tokens_ever(env):
    client, direct, store = env
    body = {"agent": ACTOR, "base_revision": 1}
    # Middleware never grants DELETE to a scoped token...
    rejected = client.request(
        "DELETE", "/api/skills/viz-templates", headers=SCOPED_HEADERS, json=body
    )
    assert rejected.status_code == 401
    # ...and the handler refuses it even without the outer middleware.
    direct_rejected = direct.request(
        "DELETE", "/api/skills/viz-templates", headers=SCOPED_HEADERS, json=body
    )
    assert direct_rejected.status_code == 403
    assert "delete" in direct_rejected.json()["detail"]
    # The skill survives.
    assert store.list()["count"] == 3
    assert client.get("/api/skills/viz-templates", headers=SCOPED_HEADERS).status_code == 200


def test_old_style_and_unknown_tokens_denied(tmp_path):
    old_file = _scoped_registry_file(
        tmp_path / "old.json",
        token=OLD_TOKEN,
        permissions=["proposals:read", "proposals:write"],  # legacy, no skills:*
    )
    app, store = _build_app(tmp_path / "old", scoped_file=old_file)
    _seed(store, "demo-skill")
    client = TestClient(app, follow_redirects=False)
    old_headers = {"Authorization": f"Bearer {OLD_TOKEN}"}
    # Legacy tokens gain nothing on the skill registry through the real stack.
    assert client.get("/api/skills", headers=old_headers).status_code == 401
    assert (
        client.post(
            "/api/skills/demo-skill/usage",
            headers=old_headers,
            json={"event_id": "e-old", "agent": ACTOR, "kind": "read"},
        ).status_code
        == 401
    )
    # Unknown tokens are rejected the same way.
    assert (
        client.get("/api/skills", headers={"Authorization": "Bearer no-such-token"}).status_code
        == 401
    )
    # Handler-level defense for the legacy record without skills permissions.
    direct_app, _ = _build_app(tmp_path / "old", scoped_file=old_file, registry=store, auth=False)
    direct = TestClient(direct_app)
    denied = direct.get("/api/skills", headers=old_headers)
    assert denied.status_code == 403
    assert "no explicit authority" in denied.json()["detail"]


def test_ui_browser_paths_denied_for_scoped_tokens(env):
    client, direct, _ = env
    # Browser page requests are redirected to /login by the outer middleware.
    listing_page = client.get("/skills", headers={**SCOPED_HEADERS, **HTML_HEADERS})
    assert listing_page.status_code == 303
    assert listing_page.headers["location"].endswith("/login")
    detail_page = client.get(
        "/skills/viz-templates", headers={**SCOPED_HEADERS, **HTML_HEADERS}
    )
    assert detail_page.status_code == 303
    assert detail_page.headers["location"].endswith("/login")
    # Non-page (no text/html Accept) requests are also bounced to /login.
    bounced = client.get("/skills", headers=SCOPED_HEADERS)
    assert bounced.status_code == 303
    assert bounced.headers["location"].endswith("/login")
    # Handler-level defense: the UI pages reject scoped tokens outright.
    assert direct.get("/skills", headers={**SCOPED_HEADERS, **HTML_HEADERS}).status_code == 403
    assert (
        direct.get("/skills/viz-templates", headers={**SCOPED_HEADERS, **HTML_HEADERS}).status_code
        == 403
    )


# ---------------------------------------------------------------------------
# End-to-end: actor binding and event identity
# ---------------------------------------------------------------------------


def test_actor_spoofing_denied_for_usage_install_and_publish(env):
    client, _, store = env
    spoof = "operator"  # claiming to be someone else
    usage = client.post(
        "/api/skills/viz-templates/usage",
        headers=SCOPED_HEADERS,
        json={"event_id": "evt-spoof-1", "agent": spoof, "kind": "read"},
    )
    assert usage.status_code == 403
    assert "actor" in usage.json()["detail"]
    install = client.post(
        "/api/skills/viz-templates/installations",
        headers=SCOPED_HEADERS,
        json={"agent": spoof, "action": "install", "revision": 1},
    )
    assert install.status_code == 403
    publish = client.post(
        "/api/skills/viz-templates/revisions",
        headers=SCOPED_HEADERS,
        json={
            "kind": "owned",
            "agent": spoof,
            "base_revision": 1,
            "files": _files_for("viz-templates", "Spoofed"),
        },
    )
    assert publish.status_code == 403
    # Nothing was recorded and no revision appeared.
    detail = store.detail("viz-templates")
    assert (detail["usage"] or {}).get("read", 0) == 0
    assert not (detail["usage"] or {}).get("events")
    assert len(detail["revisions"]) == 1
    assert not detail["installations"]


def test_usage_installation_and_publish_record_authenticated_identity(env):
    client, _, _ = env
    usage = client.post(
        "/api/skills/viz-templates/usage",
        headers=SCOPED_HEADERS,
        json={"event_id": "evt-identity-1", "agent": ACTOR, "kind": "read"},
    )
    assert usage.status_code == 200, usage.text
    assert usage.json()["agent"] == ACTOR
    assert usage.json()["first"] is True

    install = client.post(
        "/api/skills/viz-templates/installations",
        headers=SCOPED_HEADERS,
        json={"agent": ACTOR, "action": "install", "revision": 1},
    )
    assert install.status_code == 200, install.text
    assert install.json()["agent"] == ACTOR

    publish = client.post(
        "/api/skills/viz-templates/revisions",
        headers=SCOPED_HEADERS,
        json={
            "kind": "owned",
            "agent": ACTOR,
            "base_revision": 1,
            "files": _files_for("viz-templates", "Second"),
        },
    )
    assert publish.status_code == 200, publish.text
    assert publish.json()["revision"] == 2

    # The scoped reader sees its own events, installations and revisions.
    detail = client.get("/api/skills/viz-templates", headers=SCOPED_HEADERS).json()
    events = detail["usage"]["events"]
    assert events and events[0]["agent"] == ACTOR
    assert events[0]["action"] == "read"
    assert any(
        entry["agent"] == ACTOR and entry["status"] == "installed"
        for entry in detail["installations"]
    )
    revision_two = client.get(
        "/api/skills/viz-templates/files/SKILL.md?revision=2", headers=SCOPED_HEADERS
    )
    assert revision_two.status_code == 200
    assert b"Second" in revision_two.content
    revisions = client.get("/api/skills/viz-templates/revisions", headers=SCOPED_HEADERS).json()
    assert revisions["count"] == 2


# ---------------------------------------------------------------------------
# Default deny: permissions without an allowlist
# ---------------------------------------------------------------------------


def test_no_allowlist_denies_all_assets_even_with_permissions(tmp_path):
    scoped_file = _scoped_registry_file(
        tmp_path / "noallow.json",
        token=NOALLOW_TOKEN,
        permissions=["skills:read", "skills:write", "skills:usage", "skills:install"],
        skills=None,  # no allowlist on the record
    )
    app, store = _build_app(tmp_path / "noallow", scoped_file=scoped_file)
    _seed(store, "demo-skill")
    client = TestClient(app, follow_redirects=False)
    headers = {"Authorization": f"Bearer {NOALLOW_TOKEN}"}
    # The list still answers, filtered down to nothing (no metadata leak)...
    listing = client.get("/api/skills", headers=headers)
    assert listing.status_code == 200
    assert listing.json() == {"count": 0, "skills": []}
    assert "demo-skill" not in listing.text
    # ...but every individual skill is denied at the middleware...
    assert client.get("/api/skills/demo-skill", headers=headers).status_code == 401
    assert (
        client.post(
            "/api/skills/demo-skill/usage",
            headers=headers,
            json={"event_id": "e-1", "agent": ACTOR, "kind": "read"},
        ).status_code
        == 401
    )
    # ...and at the handler (defense in depth, no middleware mounted).
    direct_app, _ = _build_app(
        tmp_path / "noallow", scoped_file=scoped_file, registry=store, auth=False
    )
    direct = TestClient(direct_app)
    assert direct.get("/api/skills/demo-skill", headers=headers).status_code == 403
    assert "allowlist" in direct.get("/api/skills/demo-skill", headers=headers).json()["detail"]
    assert (
        direct.post(
            "/api/skills/demo-skill/usage",
            headers=headers,
            json={"event_id": "e-1", "agent": ACTOR, "kind": "read"},
        ).status_code
        == 403
    )


# ---------------------------------------------------------------------------
# Registry validation: optional allowlist, preserved records
# ---------------------------------------------------------------------------


def test_registry_validation_preserves_and_rejects_allowlists(tmp_path):
    # Records without the skills field keep loading (preserved validation).
    legacy_file = _scoped_registry_file(
        tmp_path / "legacy.json", token=OLD_TOKEN, permissions=["proposals:read"]
    )
    registry = ScopedPrincipalRegistry(legacy_file)
    record = registry.record_for_request(_request("GET", "/api/skills", OLD_TOKEN))
    assert record is not None
    assert record["actor"] == ACTOR
    assert record["skills"] == frozenset()

    # A well-formed allowlist loads and grants bounded authority.
    scoped_file = _scoped_registry_file(
        tmp_path / "scoped.json",
        token=SCOPED_TOKEN,
        permissions=["skills:read"],
        skills=["viz-templates", "beta-skill"],
    )
    registry = ScopedPrincipalRegistry(scoped_file)
    record = registry.record_for_request(_request("GET", "/api/skills", SCOPED_TOKEN))
    assert record["skills"] == frozenset(ALLOWED_SKILLS)

    # Malformed allowlists fail closed for the whole registry file.
    for bad_skills in (["*"], ["viz-templates", "viz-templates"], ["bad id!"], "viz-templates"):
        path = tmp_path / "bad.json"
        path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "tokens": [
                        {
                            "token_sha256": hashlib.sha256(b"x" * 40).hexdigest(),
                            "actor": ACTOR,
                            "workspace": "ws-hpc",
                            "projects": ["general"],
                            "permissions": ["skills:read"],
                            "skills": bad_skills,
                        }
                    ],
                }
            )
        )
        broken = ScopedPrincipalRegistry(path)
        with pytest.raises(ScopedAuthError):
            broken._load()
