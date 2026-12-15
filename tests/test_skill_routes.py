"""Tests for hermes.skill_routes — the HTTP/UI layer over SkillRegistry.

Covers the client contract used by scripts/skill_sync.py, error/status
mapping, write caps, failure isolation (previous publication preserved),
safe raw file downloads, revision-pinned reads, scoped-token rejection,
page rendering/escaping, JS validity, and the auth/CSRF middleware stack
mounted exactly the way hermes.app.create_app mounts it. All storage lives
in tmp_path: no production writes anywhere.
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hermes.auth import CSRFMiddleware, TokenAuthMiddleware
from hermes.scoped_auth import ScopedPrincipalRegistry
from hermes.skill_registry import (
    DEFAULT_LIMITS,
    LIMIT_CEILINGS,
    SKILL_REGISTRY_LIMITS_ENV,
    SkillRegistry,
)
from hermes.skill_routes import _max_body_bytes, register_skill_routes

AUTH_TOKEN = "route-test-token"
NODE = shutil.which("node")

ROUTES_HTML_HEADERS = {"Accept": "text/html"}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _b64(text: str) -> str:
    return base64.b64encode(text.encode()).decode()


def _files_for(name: str, marker: str = "See the") -> dict:
    skill_md = (
        "---\n"
        f"name: {name}\n"
        'description: Demo skill <script>alert(1)</script> & "quotes"\n'
        "---\n\n"
        f"# Demo\n\n{marker} the [protocol](references/protocol.md).\n"
    )
    return {
        "SKILL.md": _b64(skill_md),
        "references/protocol.md": _b64("# Protocol\n\nSteps.\n"),
    }


def _publish(client: TestClient, name: str, files: dict, **extra):
    payload = {
        "kind": "owned",
        "source": "",
        "agent": "operator",
        "base_revision": "",
        "files": files,
    }
    payload.update(extra)
    return client.post(f"/api/skills/{name}/revisions", json=payload)


def _scoped_registry_file(path: Path, token: str, permissions: list) -> Path:
    digest = hashlib.sha256(token.encode()).hexdigest()
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "tokens": [
                    {
                        "token_sha256": digest,
                        "actor": "scoped-agent",
                        "workspace": "ws-1",
                        "projects": ["*"],
                        "permissions": permissions,
                    }
                ],
            }
        )
    )
    return path


def _build_app(
    tmp_path: Path,
    *,
    registry: SkillRegistry | None = None,
    scoped_file: Path | None = None,
    auth: bool = False,
    token: str = AUTH_TOKEN,
):
    app = FastAPI()
    store = registry if registry is not None else SkillRegistry(tmp_path / "registry")
    scoped = ScopedPrincipalRegistry(scoped_file) if scoped_file else None
    register_skill_routes(app, tmp_path / "registry", registry=store, scoped_registry=scoped)
    if auth:
        app.add_middleware(
            CSRFMiddleware,
            auth_token=token,
            csrf_secret="route-test-csrf-secret",
            scoped_registry=scoped,
        )
        app.add_middleware(
            TokenAuthMiddleware, auth_token=token, scoped_registry=scoped
        )
    return app, store


@pytest.fixture
def client(tmp_path):
    app, store = _build_app(tmp_path)
    test_client = TestClient(app)
    yield test_client
    store.close()


# ---------------------------------------------------------------------------
# Route surface
# ---------------------------------------------------------------------------


def test_register_skill_routes_exposes_pages_and_api(tmp_path):
    app, store = _build_app(tmp_path)
    store.close()
    paths = {getattr(route, "path", "") for route in app.routes}
    methods = {
        (getattr(route, "path", ""), method)
        for route in app.routes
        for method in getattr(route, "methods", set()) or []
    }
    for path in (
        "/skills",
        "/skills/{name}",
        "/api/skills",
        "/api/skills/{name}",
        "/api/skills/{name}/revisions",
        "/api/skills/{name}/files/{file_path:path}",
        "/api/skills/{name}/usage",
        "/api/skills/{name}/installations",
        "/api/skills/{name}/diff",
    ):
        assert path in paths, path
    assert ("/api/skills/{name}/revisions", "POST") in methods
    assert ("/api/skills/{name}", "DELETE") in methods
    assert app.state.skill_registry is not None


# ---------------------------------------------------------------------------
# Publish round-trip (CLI contract)
# ---------------------------------------------------------------------------


def test_publish_new_skill_roundtrip(client):
    files = _files_for("demo-skill")
    response = _publish(client, "demo-skill", files)
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "published"
    assert body["revision"] == 1
    assert body["skill_id"] == "demo-skill"
    assert body["file_count"] == 2

    listing = client.get("/api/skills").json()
    assert listing["count"] == 1
    row = listing["skills"][0]
    assert row["name"] == "demo-skill"  # CLI pull alias
    assert row["latest_revision"] == 1  # CLI pull alias

    detail = client.get("/api/skills/demo-skill").json()
    assert detail["latest_revision"] == 1
    assert detail["files"][0]["path"] == "SKILL.md"
    assert "sha256" in detail["files"][0]

    raw = client.get("/api/skills/demo-skill/files/SKILL.md")
    assert raw.status_code == 200
    assert raw.content == base64.b64decode(files["SKILL.md"])

    revisions = client.get("/api/skills/demo-skill/revisions").json()
    assert revisions["count"] == 1
    assert revisions["revisions"][0]["revision"] == 1


def test_publish_accepts_revision_string_forms(client):
    files = _files_for("demo-skill")
    assert _publish(client, "demo-skill", files).status_code == 200
    response = _publish(client, "demo-skill", files, base_revision="r1")
    assert response.status_code == 200
    assert response.json()["revision"] == 2


def test_publish_name_mismatch_rejected(client):
    response = _publish(client, "other-skill", _files_for("demo-skill"))
    assert response.status_code == 400
    assert "does not match" in response.json()["detail"]
    assert client.get("/api/skills").json()["count"] == 0


def test_publish_conflict_preserves_previous_publication(client):
    files = _files_for("demo-skill")
    assert _publish(client, "demo-skill", files).status_code == 200
    files_v2 = _files_for("demo-skill", "Check")
    assert _publish(client, "demo-skill", files_v2, base_revision=1).status_code == 200

    # Stale base → 409; empty base on an existing skill → 409 (CLI only sends
    # an empty base for brand-new skills).
    stale = _publish(client, "demo-skill", files_v2, base_revision=1)
    assert stale.status_code == 409
    assert "does not match current revision" in stale.json()["detail"]
    empty_base = _publish(client, "demo-skill", files_v2, base_revision="")
    assert empty_base.status_code == 409

    # The published revision is untouched by the failed writes.
    detail = client.get("/api/skills/demo-skill").json()
    assert detail["current_revision"] == 2
    assert len(detail["files"]) == 2
    raw = client.get("/api/skills/demo-skill/files/SKILL.md")
    assert "Check the" in raw.text


def test_publish_validation_failure_preserves_previous_publication(client):
    files = _files_for("demo-skill")
    assert _publish(client, "demo-skill", files).status_code == 200
    before = client.get("/api/skills/demo-skill/files/SKILL.md").content

    # SKILL.md references a file that this revision does not carry.
    broken = {
        "SKILL.md": files["SKILL.md"],
    }
    response = _publish(client, "demo-skill", broken, base_revision=1)
    assert response.status_code == 400
    assert "missing from the revision" in response.json()["detail"]

    assert client.get("/api/skills/demo-skill").json()["current_revision"] == 1
    assert client.get("/api/skills/demo-skill/revisions").json()["count"] == 1
    after = client.get("/api/skills/demo-skill/files/SKILL.md").content
    assert after == before


def test_invalid_bodies_rejected(client):
    base = f"/api/skills/demo-skill/revisions"
    assert (
        client.post(
            base, content="not json", headers={"Content-Type": "application/json"}
        ).status_code
        == 400
    )
    assert (
        client.post(
            base, content="[]", headers={"Content-Type": "application/json"}
        ).status_code
        == 400
    )
    assert client.post(base, json={"kind": "owned"}).status_code == 400
    assert client.post(base, json={"files": {"SKILL.md": "???"}}).status_code == 400


def test_body_too_large_rejected_413(tmp_path):
    store = SkillRegistry(
        tmp_path / "small",
        limits={"max_total_bytes": 2000, "max_file_bytes": 1500},
    )
    app, _ = _build_app(tmp_path, registry=store)
    client = TestClient(app)
    cap = 2000 * 4 // 3 + 65536
    payload = {
        "kind": "owned",
        "agent": "operator",
        "base_revision": 0,
        "files": {"SKILL.md": "A" * (cap + 1)},
    }
    response = client.post(
        "/api/skills/demo-skill/revisions",
        content=json.dumps(payload),
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 413
    assert "exceeds" in response.json()["detail"]
    assert client.get("/api/skills").json()["count"] == 0
    store.close()


# ---------------------------------------------------------------------------
# File endpoint: raw bytes, pinned revisions, safe downloads
# ---------------------------------------------------------------------------


def test_file_download_is_raw_attachment_with_nosniff(client):
    files = _files_for("demo-skill")
    binary = base64.b64encode(bytes(range(256))).decode()
    files["assets/blob.bin"] = binary
    assert _publish(client, "demo-skill", files).status_code == 200

    response = client.get("/api/skills/demo-skill/files/assets/blob.bin")
    assert response.status_code == 200
    assert response.content == bytes(range(256))
    assert response.headers["content-type"] == "application/octet-stream"
    assert response.headers["content-disposition"].startswith("attachment;")
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["etag"].strip('"') == hashlib.sha256(
        bytes(range(256))
    ).hexdigest()

    # Stored HTML is served as a safe attachment — never inline HTML.
    files["evil.html"] = _b64("<html><script>alert(1)</script></html>")
    assert _publish(client, "demo-skill", files, base_revision=1).status_code == 200
    html_response = client.get("/api/skills/demo-skill/files/evil.html")
    assert html_response.status_code == 200
    assert html_response.headers["content-type"] == "application/octet-stream"
    assert html_response.headers["content-disposition"].startswith("attachment;")
    assert html_response.headers["x-content-type-options"] == "nosniff"


def test_file_read_is_pinned_to_query_revision(client):
    files = _files_for("demo-skill", "See the")
    assert _publish(client, "demo-skill", files).status_code == 200
    files_v2 = _files_for("demo-skill", "Check the")
    assert _publish(client, "demo-skill", files_v2, base_revision=1).status_code == 200

    assert "See the" in client.get("/api/skills/demo-skill/files/SKILL.md?revision=1").text
    assert "Check the" in client.get("/api/skills/demo-skill/files/SKILL.md").text
    assert "Check the" in client.get("/api/skills/demo-skill/files/SKILL.md?revision=2").text
    assert "Check the" in client.get("/api/skills/demo-skill/files/SKILL.md?revision=r2").text

    detail_pinned = client.get("/api/skills/demo-skill?revision=1").json()
    assert detail_pinned["revision"] == 1
    assert detail_pinned["latest_revision"] == 2


def test_file_traversal_and_bad_paths_rejected(client):
    assert _publish(client, "demo-skill", _files_for("demo-skill")).status_code == 200
    for url in (
        "/api/skills/demo-skill/files/..%2f..%2fetc%2fpasswd",
        "/api/skills/demo-skill/files/%2e%2e/conf",
        "/api/skills/demo-skill/files/references%2f..%2f..%2fx",
        "/api/skills/demo-skill/files/~root/x",
        "/api/skills/demo-skill/files/a\\b",
        "/api/skills/demo-skill/files//abs",
        "/api/skills/demo-skill/files/",
    ):
        assert client.get(url).status_code == 400, url
    for name in ("bad name", "$x", "-leading", ".dot", "x" * 200):
        assert client.get(f"/api/skills/{name}").status_code == 400, name


def test_file_and_detail_not_found(client):
    assert client.get("/api/skills/missing-skill").status_code == 404
    assert client.get("/api/skills/missing-skill/files/SKILL.md").status_code == 404
    assert _publish(client, "demo-skill", _files_for("demo-skill")).status_code == 200
    assert client.get("/api/skills/demo-skill/files/nope.md").status_code == 404
    bad_revision = client.get("/api/skills/demo-skill/files/SKILL.md?revision=9")
    assert bad_revision.status_code == 404
    malformed = client.get("/api/skills/demo-skill/files/SKILL.md?revision=abc")
    assert malformed.status_code == 400


# ---------------------------------------------------------------------------
# Usage and installation telemetry (CLI shapes)
# ---------------------------------------------------------------------------


def test_usage_records_cli_kind_and_is_idempotent(client):
    assert _publish(client, "demo-skill", _files_for("demo-skill")).status_code == 200
    response = client.post(
        "/api/skills/demo-skill/usage",
        json={"event_id": "e-1", "agent": "codex", "kind": "read"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["kind"] == "read"
    assert body["action"] == "read"
    assert body["recorded"] is True
    assert body["first"] is True

    replay = client.post(
        "/api/skills/demo-skill/usage",
        json={"event_id": "e-1", "agent": "codex", "kind": "read"},
    )
    assert replay.status_code == 200
    assert replay.json()["first"] is False

    client.post(
        "/api/skills/demo-skill/usage",
        json={"event_id": "e-2", "agent": "codex", "kind": "execute", "revision": 1},
    )
    usage = client.get("/api/skills/demo-skill").json()["usage"]
    assert usage["read"] == 1
    assert usage["execute"] == 1

    bad = client.post(
        "/api/skills/demo-skill/usage",
        json={"event_id": "e-3", "agent": "codex", "kind": "dance"},
    )
    assert bad.status_code == 400
    missing = client.post(
        "/api/skills/demo-skill/usage", json={"agent": "codex", "kind": "read"}
    )
    assert missing.status_code == 400


def test_installations_accept_cli_status_and_native_action(client):
    assert _publish(client, "demo-skill", _files_for("demo-skill")).status_code == 200

    installed = client.post(
        "/api/skills/demo-skill/installations",
        json={"agent": "claude", "revision": 1, "status": "installed"},
    )
    assert installed.status_code == 200
    assert installed.json()["status"] == "installed"
    assert installed.json()["reported_status"] == "installed"
    assert installed.json()["recorded"] is True

    partial = client.post(
        "/api/skills/demo-skill/installations",
        json={"agent": "codex", "revision": 1, "status": "partial"},
    )
    assert partial.status_code == 200
    assert partial.json()["reported_status"] == "partial"

    native = client.post(
        "/api/skills/demo-skill/installations",
        json={"agent": "gemini", "action": "install", "revision": 1},
    )
    assert native.status_code == 200
    assert "reported_status" not in native.json()

    uninstalled = client.post(
        "/api/skills/demo-skill/installations",
        json={"agent": "claude", "action": "uninstall"},
    )
    assert uninstalled.status_code == 200
    assert uninstalled.json()["status"] == "uninstalled"

    rows = {
        row["agent"]: row
        for row in client.get("/api/skills/demo-skill").json()["installations"]
    }
    assert rows["claude"]["status"] == "uninstalled"
    assert rows["codex"]["status"] == "installed"
    assert rows["gemini"]["status"] == "installed"

    for payload in (
        {"agent": "x", "status": "weird"},
        {"agent": "x", "action": "reinstall"},
        {},
    ):
        response = client.post("/api/skills/demo-skill/installations", json=payload)
        assert response.status_code == 400, payload


# ---------------------------------------------------------------------------
# Delete
# ---------------------------------------------------------------------------


def test_delete_blocked_while_installed_then_succeeds(client):
    assert _publish(client, "demo-skill", _files_for("demo-skill")).status_code == 200
    client.post(
        "/api/skills/demo-skill/installations",
        json={"agent": "claude", "revision": 1, "status": "installed"},
    )

    blocked = client.request(
        "DELETE", "/api/skills/demo-skill", json={"agent": "web", "base_revision": 1}
    )
    assert blocked.status_code == 400
    assert "still have" in blocked.json()["detail"]

    client.post(
        "/api/skills/demo-skill/installations", json={"agent": "claude", "action": "uninstall"}
    )
    deleted = client.request(
        "DELETE", "/api/skills/demo-skill", json={"agent": "web", "base_revision": 1}
    )
    assert deleted.status_code == 200
    assert deleted.json()["status"] == "deleted"
    assert deleted.json()["revisions_kept"] == 1
    # The registry reports how many agents had uninstalled before deletion.
    assert deleted.json()["uninstalled_agents"] == 1

    assert client.get("/api/skills/demo-skill").status_code == 404
    assert client.get("/api/skills").json()["count"] == 0
    archived = client.get("/api/skills?include_deleted=true").json()["skills"]
    assert [row["skill_id"] for row in archived] == ["demo-skill"]


def test_delete_requires_agent_and_base_revision(client):
    assert _publish(client, "demo-skill", _files_for("demo-skill")).status_code == 200
    no_agent = client.request(
        "DELETE", "/api/skills/demo-skill", json={"base_revision": 1}
    )
    assert no_agent.status_code == 400
    no_base = client.request(
        "DELETE", "/api/skills/demo-skill", json={"agent": "web"}
    )
    assert no_base.status_code == 400
    wrong_base = client.request(
        "DELETE", "/api/skills/demo-skill", json={"agent": "web", "base_revision": 9}
    )
    assert wrong_base.status_code == 409
    assert client.get("/api/skills/demo-skill").status_code == 200


# ---------------------------------------------------------------------------
# Diff
# ---------------------------------------------------------------------------


def test_diff_between_revisions(client):
    assert _publish(client, "demo-skill", _files_for("demo-skill", "See the")).status_code == 200
    assert _publish(
        client, "demo-skill", _files_for("demo-skill", "Check"), base_revision=1
    ).status_code == 200

    response = client.get("/api/skills/demo-skill/diff?from_revision=1&to_revision=2")
    assert response.status_code == 200
    body = response.json()
    assert body["summary"] == {"added": 0, "removed": 0, "modified": 1, "unchanged": 1}
    modified = [entry for entry in body["files"] if entry["status"] == "modified"]
    assert modified and modified[0]["path"] == "SKILL.md"
    assert modified[0]["text_diff"]

    assert (
        client.get("/api/skills/demo-skill/diff?from_revision=1&to_revision=1").status_code
        == 400
    )
    assert (
        client.get("/api/skills/demo-skill/diff?from_revision=1&to_revision=99").status_code
        == 404
    )
    assert (
        client.get("/api/skills/demo-skill/diff?from_revision=&to_revision=2").status_code
        == 400
    )


# ---------------------------------------------------------------------------
# Listing
# ---------------------------------------------------------------------------


def test_list_kind_filters_and_validation(client):
    assert _publish(client, "owned-skill", _files_for("owned-skill")).status_code == 200
    assert (
        _publish(
            client, "ext-skill", _files_for("ext-skill"), kind="external", source="upstream"
        ).status_code
        == 200
    )
    everything = client.get("/api/skills").json()["skills"]
    assert {row["skill_id"] for row in everything} == {"owned-skill", "ext-skill"}
    owned = client.get("/api/skills?kind=owned").json()["skills"]
    assert {row["skill_id"] for row in owned} == {"owned-skill"}
    external = client.get("/api/skills?kind=external").json()["skills"]
    assert {row["skill_id"] for row in external} == {"ext-skill"}
    assert external[0]["source"] == "upstream"
    assert client.get("/api/skills?kind=xyz").status_code == 400


# ---------------------------------------------------------------------------
# Scoped tokens
# ---------------------------------------------------------------------------


def test_scoped_token_rejected_without_explicit_skill_authority(tmp_path):
    scoped_file = _scoped_registry_file(
        tmp_path / "scoped.json", "scoped-tok-1", ["proposals:read"]
    )
    app, store = _build_app(tmp_path, scoped_file=scoped_file)
    client = TestClient(app)
    headers = {"Authorization": "Bearer scoped-tok-1"}

    read = client.get("/api/skills", headers=headers)
    assert read.status_code == 403
    assert "no explicit authority" in read.json()["detail"]
    write = client.post(
        "/api/skills/demo-skill/revisions",
        headers=headers,
        json={"kind": "owned", "agent": "scoped-agent", "files": _files_for("demo-skill")},
    )
    assert write.status_code == 403
    page = client.get("/skills", headers={**headers, **ROUTES_HTML_HEADERS})
    assert page.status_code == 403
    store.close()


def test_scoped_token_read_and_write_authority(tmp_path):
    scoped_file = _scoped_registry_file(
        tmp_path / "scoped.json", "scoped-tok-2", ["skills:read"]
    )
    app, store = _build_app(tmp_path, scoped_file=scoped_file)
    client = TestClient(app)
    headers = {"Authorization": "Bearer scoped-tok-2"}
    assert client.get("/api/skills", headers=headers).status_code == 200
    denied = client.post(
        "/api/skills/demo-skill/revisions",
        headers=headers,
        json={"kind": "owned", "agent": "scoped-agent", "files": _files_for("demo-skill")},
    )
    assert denied.status_code == 403
    store.close()

    scoped_file = _scoped_registry_file(
        tmp_path / "scoped-2.json", "scoped-tok-3", ["skills:write"]
    )
    app, store = _build_app(tmp_path, scoped_file=scoped_file)
    client = TestClient(app)
    headers = {"Authorization": "Bearer scoped-tok-3"}
    assert client.get("/api/skills", headers=headers).status_code == 200
    granted = client.post(
        "/api/skills/demo-skill/revisions",
        headers=headers,
        json={
            "kind": "owned",
            "agent": "scoped-agent",
            "base_revision": 0,
            "files": _files_for("demo-skill"),
        },
    )
    assert granted.status_code == 200
    store.close()


def test_global_token_ignored_by_scoped_guard(tmp_path):
    scoped_file = _scoped_registry_file(
        tmp_path / "scoped.json", "scoped-tok-4", ["proposals:read"]
    )
    app, store = _build_app(tmp_path, scoped_file=scoped_file)
    client = TestClient(app)
    response = client.get(
        "/api/skills", headers={"Authorization": "Bearer some-other-token"}
    )
    assert response.status_code == 200
    store.close()


def test_scoped_token_fails_closed_under_real_middleware(tmp_path):
    scoped_file = _scoped_registry_file(
        tmp_path / "scoped.json", "scoped-tok-5", ["proposals:read", "proposals:write"]
    )
    app, store = _build_app(
        tmp_path, scoped_file=scoped_file, auth=True, token=AUTH_TOKEN
    )
    client = TestClient(app)
    scoped_headers = {"Authorization": "Bearer scoped-tok-5"}

    # The scoped principal registry grants nothing under /api/skills, so the
    # global TokenAuthMiddleware rejects the request outright.
    rejected = client.get("/api/skills", headers=scoped_headers)
    assert rejected.status_code == 401
    assert rejected.json()["detail"] == "unauthorized"
    store.close()


# ---------------------------------------------------------------------------
# Browser pages
# ---------------------------------------------------------------------------


def test_list_page_renders_filters_usage_and_escapes(client):
    assert _publish(client, "demo-skill", _files_for("demo-skill")).status_code == 200
    assert _publish(
        client, "demo-skill", _files_for("demo-skill", "Check"), base_revision=1
    ).status_code == 200
    client.post(
        "/api/skills/demo-skill/usage", json={"event_id": "e-1", "agent": "codex", "kind": "read"}
    )
    client.post(
        "/api/skills/demo-skill/usage",
        json={"event_id": "e-2", "agent": "codex", "kind": "execute"},
    )
    client.post(
        "/api/skills/demo-skill/installations",
        json={"agent": "claude", "revision": 2, "status": "installed"},
    )
    assert (
        _publish(
            client, "ext-skill", _files_for("ext-skill"), kind="external", source="upstream"
        ).status_code
        == 200
    )

    response = client.get("/skills", headers=ROUTES_HTML_HEADERS)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert response.headers.get("cache-control") in (None, "no-store") or "no-store" in (
        response.headers.get("cache-control") or ""
    )
    html = response.text
    assert "demo-skill" in html and "ext-skill" in html
    for label in ("全部", "自有", "外部"):
        assert label in html
    assert "读 1" in html and "执行 1" in html
    assert "1 安装" in html
    assert "2 个版本" in html
    # Escaping: the description contains <script>alert(1)</script> verbatim.
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert "<script>alert" not in html

    owned_only = client.get("/skills?kind=owned", headers=ROUTES_HTML_HEADERS).text
    assert "ext-skill" not in owned_only and "demo-skill" in owned_only
    external_only = client.get("/skills?kind=external", headers=ROUTES_HTML_HEADERS).text
    assert "ext-skill" in external_only and "demo-skill" not in external_only
    assert client.get("/skills?kind=zzz", headers=ROUTES_HTML_HEADERS).status_code == 400


def test_detail_page_renders_editor_history_install_and_escapes(client):
    files = _files_for("demo-skill")
    files["assets/blob.bin"] = base64.b64encode(bytes(range(64))).decode()
    assert _publish(client, "demo-skill", files).status_code == 200
    assert _publish(
        client,
        "demo-skill",
        files,
        base_revision=1,
        note="note with <b>markup</b> & 'quotes'",
        agent="web-editor",
    ).status_code == 200
    client.post(
        "/api/skills/demo-skill/installations",
        json={"agent": "claude", "revision": 2, "status": "installed"},
    )
    client.post(
        "/api/skills/demo-skill/usage", json={"event_id": "e-1", "agent": "codex", "kind": "execute"}
    )

    response = client.get("/skills/demo-skill", headers=ROUTES_HTML_HEADERS)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    html = response.text
    for element_id in (
        "file-select",
        "file-editor",
        "revision-note",
        "publish-agent",
        "save-btn",
        "download-link",
        "binary-note",
        "diff-from",
        "diff-to",
        "diff-btn",
        "diff-output",
        "install-agent",
        "install-btn",
        "uninstall-btn",
        "delete-agent",
        "delete-btn",
    ):
        assert f'id="{element_id}"' in html, element_id
    assert "assets/blob.bin" in html  # binary file is selectable/downloadable
    assert "版本历史" in html and "r2 ← 基于 r1" in html
    assert "web-editor" in html
    assert "note with &lt;b&gt;markup&lt;/b&gt;" in html
    assert "data-agent=\"claude\"" in html and "data-skill-agent-action=\"uninstall\"" in html
    assert "安装情况" in html and "使用记录" in html and "危险操作" in html
    assert "读 0" in html and "执行 1" in html
    # Escaping of the hostile description everywhere it appears.
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert "<script>alert" not in html


def test_detail_page_pinned_revision_banner(client):
    assert _publish(client, "demo-skill", _files_for("demo-skill")).status_code == 200
    assert _publish(
        client, "demo-skill", _files_for("demo-skill", "Check"), base_revision=1
    ).status_code == 200
    pinned = client.get("/skills/demo-skill?revision=1", headers=ROUTES_HTML_HEADERS)
    assert pinned.status_code == 200
    assert "正在查看历史版本 r1" in pinned.text
    assert "当前最新版本是 r2" in pinned.text
    assert "回到最新" in pinned.text
    latest = client.get("/skills/demo-skill", headers=ROUTES_HTML_HEADERS).text
    assert "正在查看历史版本" not in latest


def test_detail_page_not_found_renders_html_404(client):
    response = client.get("/skills/missing-skill", headers=ROUTES_HTML_HEADERS)
    assert response.status_code == 404
    assert response.headers["content-type"].startswith("text/html")
    assert "技能不存在" in response.text
    assert "missing-skill" in response.text


def test_page_javascript_is_valid_and_data_blob_pinned(client):
    if NODE is None:
        pytest.skip("node is not available for JS syntax validation")
    assert _publish(client, "demo-skill", _files_for("demo-skill")).status_code == 200
    assert _publish(
        client, "demo-skill", _files_for("demo-skill", "Check"), base_revision=1
    ).status_code == 200

    pages = (
        client.get("/skills", headers=ROUTES_HTML_HEADERS).text
        + client.get("/skills/demo-skill", headers=ROUTES_HTML_HEADERS).text
        + client.get("/skills/demo-skill?revision=1", headers=ROUTES_HTML_HEADERS).text
        + client.get("/skills/missing-skill", headers=ROUTES_HTML_HEADERS).text
    )
    scripts = re.findall(r"<script>(.*?)</script>", pages, re.S)
    assert scripts, "no inline scripts found"
    script = "\n;\n".join(scripts)
    assert "window.SKILL_DATA" in script
    assert "</script" not in script.split("window.SKILL_DATA = ")[-1].split("\n")[0]
    import tempfile

    script_path = Path(tempfile.mkdtemp()) / "page.js"
    script_path.write_text(script)
    check = subprocess.run(
        ["node", "--check", str(script_path)], capture_output=True, text=True
    )
    assert check.returncode == 0, check.stderr
    blob = json.loads(
        re.search(r"window\.SKILL_DATA = (\{.*?\});\n", script, re.S).group(1)
    )
    assert blob["name"] == "demo-skill"
    assert blob["baseRevision"] == 2
    assert blob["currentRevision"] == 2
    assert {entry["path"] for entry in blob["files"]} == {"SKILL.md", "references/protocol.md"}


# ---------------------------------------------------------------------------
# Auth + CSRF integration (stack mounted the way create_app mounts it)
# ---------------------------------------------------------------------------


def test_pages_and_api_require_authentication(tmp_path):
    app, store = _build_app(tmp_path, auth=True)
    client = TestClient(app)

    page = client.get("/skills", headers=ROUTES_HTML_HEADERS, follow_redirects=False)
    assert page.status_code == 303
    assert page.headers["location"] == "/login"
    api = client.get("/api/skills")
    assert api.status_code == 401
    assert api.json() == {"detail": "unauthorized"}
    detail_page = client.get(
        "/skills/demo-skill", headers=ROUTES_HTML_HEADERS, follow_redirects=False
    )
    assert detail_page.status_code == 303

    headers = {"Authorization": f"Bearer {AUTH_TOKEN}"}
    assert client.get("/skills", headers={**headers, **ROUTES_HTML_HEADERS}).status_code == 200
    assert client.get("/api/skills", headers=headers).status_code == 200
    store.close()


def test_cookie_login_grants_page_and_api_access(tmp_path):
    app, store = _build_app(tmp_path, auth=True)
    client = TestClient(app)
    cookie_value = hashlib.sha256(AUTH_TOKEN.encode()).hexdigest()

    page = client.get(
        "/skills",
        headers={**ROUTES_HTML_HEADERS, "Cookie": f"hermes_auth={cookie_value}"},
    )
    assert page.status_code == 200
    api = client.get("/api/skills", headers={"Cookie": f"hermes_auth={cookie_value}"})
    assert api.status_code == 200
    store.close()


def test_csrf_allows_bearer_and_same_origin_and_blocks_cross_origin(tmp_path):
    app, store = _build_app(tmp_path, auth=True)
    client = TestClient(app)
    files = _files_for("demo-skill")
    payload = {
        "kind": "owned",
        "agent": "operator",
        "base_revision": "",
        "files": files,
    }

    # CLI style: valid bearer token passes the CSRF middleware.
    bearer = {"Authorization": f"Bearer {AUTH_TOKEN}"}
    response = client.post("/api/skills/demo-skill/revisions", headers=bearer, json=payload)
    assert response.status_code == 200
    assert response.json()["revision"] == 1

    # Browser style: cookie principal + same-origin Origin header.
    cookie_value = hashlib.sha256(AUTH_TOKEN.encode()).hexdigest()
    cookie = {"Cookie": f"hermes_auth={cookie_value}"}
    files_v2 = _files_for("demo-skill", "Check")
    same_origin = client.post(
        "/api/skills/demo-skill/revisions",
        headers={**cookie, "Origin": "http://testserver"},
        json={**payload, "base_revision": 1, "files": files_v2},
    )
    assert same_origin.status_code == 200

    # Cross-site Origin is rejected with 403 and changes nothing.
    cross = client.post(
        "/api/skills/demo-skill/revisions",
        headers={**cookie, "Origin": "http://evil.example"},
        json={**payload, "base_revision": 2, "files": files_v2},
    )
    assert cross.status_code == 403
    assert "csrf" in cross.json()["detail"].lower()
    assert client.get("/api/skills/demo-skill", headers=bearer).json()["current_revision"] == 2

    # Neither bearer nor Origin: rejected too.
    bare = client.post(
        "/api/skills/demo-skill/revisions", headers=cookie, json={**payload, "base_revision": 2}
    )
    assert bare.status_code == 403
    store.close()


# ---------------------------------------------------------------------------
# Parent app integration (skips until create_app registers skill routes)
# ---------------------------------------------------------------------------


def test_parent_app_registration_integration(tmp_path):
    try:
        from hermes.app import create_app
        from hermes.config import HermesConfig
        from hermes.repository import HermesRepository
    except Exception as exc:  # pragma: no cover - environment dependent
        pytest.skip(f"hermes.app unavailable: {exc}")

    config = HermesConfig(
        sync_root=tmp_path / "sync",
        db_path=tmp_path / "brain.sqlite3",
        auth_token=AUTH_TOKEN,
    )
    app = create_app(
        repo=HermesRepository(config.db_path),
        sync_root=config.sync_root,
        config=config,
    )
    paths = {getattr(route, "path", "") for route in app.routes}
    if "/api/skills" not in paths:
        pytest.skip("parent create_app has not registered skill routes yet")

    client = TestClient(app)
    headers = {"Authorization": f"Bearer {AUTH_TOKEN}"}
    listing = client.get("/api/skills", headers=headers)
    assert listing.status_code == 200
    assert listing.json()["count"] == 0
    page = client.get("/skills", headers={**headers, **ROUTES_HTML_HEADERS})
    assert page.status_code == 200
    assert "技能库" in page.text


# ---------------------------------------------------------------------------
# Configurable route limits: editing a large existing gallery revision
# ---------------------------------------------------------------------------


def _gallery_bundle() -> dict[str, str]:
    """A ``viz-templates``-shaped bundle for the registry.

    14 files, ~13.9 MB total, one file above the 1 MB default per-file
    limit — the same shape as the production gallery bundle (118 files /
    ~15.9 MB / largest demo ~1.9 MB) while staying test-fast.
    """
    files = _files_for("viz-templates")
    files["demo_fig/poster.bin"] = base64.b64encode(b"\x89" + b"P" * 1_900_000).decode()
    for i in range(12):
        files[f"templates/tpl{i}.r"] = base64.b64encode(
            b"# template\n" + b"x" * 1_000_000
        ).decode()
    return files


def _seed_gallery_revision(tmp_path: Path) -> None:
    """Publish the oversized revision the way the production gallery bridge
    does: directly through a bundle-scoped registry (no HTTP), so revision 1
    already exists before any route is registered."""
    seed = SkillRegistry(tmp_path / "registry", limits=dict(LIMIT_CEILINGS))
    try:
        seed.publish(
            files=_gallery_bundle(),
            kind="owned",
            agent="gallery-skill-bridge/1.0",
            base_revision=0,
            source="private:viz-skills",
            name="viz-templates",
            note="gallery bundle import: 14 files",
        )
    finally:
        seed.close()


def test_edit_oversized_gallery_revision_via_http_with_explicit_env_limits(
    tmp_path, monkeypatch
):
    """Editing a >10 MB existing gallery revision over HTTP succeeds only
    when the operator set the explicit registry limits config parameter
    (BRAIN_SKILL_REGISTRY_LIMITS, clamped to the gallery-bridge ceilings)."""
    _seed_gallery_revision(tmp_path)
    monkeypatch.setenv(SKILL_REGISTRY_LIMITS_ENV, json.dumps(dict(LIMIT_CEILINGS)))

    app = FastAPI()
    register_skill_routes(app, tmp_path / "registry")  # routes own construction
    store = app.state.skill_registry
    try:
        for key, ceiling in LIMIT_CEILINGS.items():
            assert store.limits[key] == ceiling
        client = TestClient(app)

        files = _gallery_bundle()
        files["references/protocol.md"] = _b64("# Protocol\n\nEdited via HTTP.\n")
        response = client.post(
            "/api/skills/viz-templates/revisions",
            json={
                "kind": "owned",
                "source": "private:viz-skills",
                "agent": "web-ui",
                "base_revision": 1,
                "files": files,
            },
        )
        assert response.status_code == 200, response.text
        assert response.json()["revision"] == 2
        assert response.json()["file_count"] == len(files)

        detail = client.get("/api/skills/viz-templates").json()
        assert detail["current_revision"] == 2
        latest = next(r for r in detail["revisions"] if r["revision"] == 2)
        assert latest["total_bytes"] > 10_000_000  # still an oversized revision
    finally:
        store.close()


def test_edit_oversized_gallery_revision_rejected_under_default_limits(
    tmp_path, monkeypatch
):
    """Without the explicit env parameter the conservative defaults apply:
    the full-bundle edit body is refused with 413 (request caps stay
    protected) and revision 1 remains untouched."""
    _seed_gallery_revision(tmp_path)
    monkeypatch.delenv(SKILL_REGISTRY_LIMITS_ENV, raising=False)

    app = FastAPI()
    register_skill_routes(app, tmp_path / "registry")
    store = app.state.skill_registry
    try:
        assert store.limits["max_total_bytes"] == DEFAULT_LIMITS["max_total_bytes"]
        client = TestClient(app)
        response = client.post(
            "/api/skills/viz-templates/revisions",
            json={
                "kind": "owned",
                "source": "private:viz-skills",
                "agent": "web-ui",
                "base_revision": 1,
                "files": _gallery_bundle(),
            },
        )
        assert response.status_code == 413
        assert "exceeds" in response.json()["detail"]
        detail = client.get("/api/skills/viz-templates").json()
        assert detail["current_revision"] == 1
    finally:
        store.close()


def test_route_env_limits_clamped_to_ceilings(tmp_path, monkeypatch):
    """An absurd env raise is clamped to the ceilings and the request-body
    cap scales with the clamped total (never beyond it)."""
    monkeypatch.setenv(
        SKILL_REGISTRY_LIMITS_ENV,
        json.dumps({"max_files": 9999, "max_file_bytes": 2**30, "max_total_bytes": 2**30}),
    )
    app = FastAPI()
    register_skill_routes(app, tmp_path / "registry")
    store = app.state.skill_registry
    try:
        for key, ceiling in LIMIT_CEILINGS.items():
            assert store.limits[key] == ceiling
        expected_cap = LIMIT_CEILINGS["max_total_bytes"] * 4 // 3 + 65_536
        assert _max_body_bytes(store) == expected_cap
    finally:
        store.close()


def test_route_env_limits_garbage_fails_loudly(tmp_path, monkeypatch):
    """A malformed limits config must fail at registration, never silently
    widen what the routes accept."""
    monkeypatch.setenv(SKILL_REGISTRY_LIMITS_ENV, "{not json")
    with pytest.raises(ValueError, match="not valid JSON"):
        register_skill_routes(FastAPI(), tmp_path / "registry")

