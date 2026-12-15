"""Tests for scripts/skill_sync.py — generic portable skill sync CLI.

All network interaction is mocked by installing a FakeServer over
urllib.request.urlopen; no test touches a live Brain service. These tests
verify the CLI against the *assumed* API contract documented in
docs/skills-management.md (server endpoints were not yet implemented when
these tests were written — see the honest-coverage note in that document).
"""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import io
import json
import sys
import urllib.error
from pathlib import Path
from urllib.parse import parse_qsl, quote, unquote, urlsplit

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "skill_sync.py"


def load():
    spec = importlib.util.spec_from_file_location("skill_sync", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Reply:
    def __init__(self, data: bytes) -> None:
        self._data = data

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def read(self):
        return self._data


class FakeServer:
    """In-memory stand-in for the Brain /api/skills endpoints."""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.skills: dict[str, dict] = {}
        self.installations: list[dict] = []
        self.usages: list[dict] = []
        self.revisions: list[dict] = []

    def add_skill(self, name: str, files: dict[str, bytes], revision: str = "r1", kind: str = "owned") -> None:
        self.skills[name] = {
            "kind": kind, "latest_revision": revision, "files": dict(files),
            "history": {revision: dict(files)},
        }

    def _detail(self, name: str, revision: str | None = None) -> dict:
        skill = self.skills[name]
        pinned = revision if revision and revision in skill.get("history", {}) else None
        files = skill["history"][pinned] if pinned else skill["files"]
        return {
            "name": name,
            "kind": skill["kind"],
            "revision": pinned or skill["latest_revision"],
            "latest_revision": skill["latest_revision"],
            "files": [
                {"path": path, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
                for path, data in sorted(files.items())
            ],
        }

    def _not_found(self, req) -> None:
        raise urllib.error.HTTPError(
            req.full_url, 404, "not found", None, io.BytesIO(b'{"error": "not found"}'))

    def __call__(self, req, **_kwargs):
        parts = urlsplit(req.full_url)
        path, query = unquote(parts.path), parts.query
        method = req.get_method()
        body = req.data.decode() if req.data else ""
        self.requests.append({
            "method": method,
            "path": path,
            "raw_path": parts.path,
            "query": query,
            "headers": dict(req.headers),
            "body": body,
        })
        segments = path.strip("/").split("/")
        if segments[:2] != ["api", "skills"]:
            self._not_found(req)
        name = segments[2] if len(segments) > 2 else ""
        if not name:
            if method == "GET":
                return _Reply(json.dumps(
                    {"skills": [{"name": n, "kind": s["kind"], "latest_revision": s["latest_revision"]}
                                for n, s in sorted(self.skills.items())]}).encode())
            self._not_found(req)
        if name not in self.skills:
            if method == "POST" and len(segments) > 3 and segments[3] == "revisions":
                # Import to a new skill name: server creates it.
                self.skills[name] = {"kind": "owned", "latest_revision": "", "files": {}}
            else:
                self._not_found(req)
        skill = self.skills[name]
        rest = segments[3:]
        pinned = dict(parse_qsl(query)).get("revision")
        if not rest:
            if method == "GET":
                return _Reply(json.dumps(self._detail(name, pinned)).encode())
            self._not_found(req)
        if rest[0] == "files":
            rel = unquote(parts.path.split("/files/", 1)[1])
            history = skill.get("history", {})
            source = history[pinned] if pinned and pinned in history else skill["files"]
            data = source.get(rel)
            if data is None or method != "GET":
                self._not_found(req)
            return _Reply(data)
        payload = json.loads(body) if body else {}
        if rest[0] == "revisions" and method == "POST":
            assert set(payload) >= {"kind", "source", "agent", "base_revision", "files"}
            revision = f"r{len(self.revisions) + 2}"
            skill["files"] = {p: base64.b64decode(b64) for p, b64 in payload["files"].items()}
            skill["kind"] = payload["kind"]
            skill["latest_revision"] = revision
            skill.setdefault("history", {})[revision] = dict(skill["files"])
            self.revisions.append({"skill": name, "revision": revision, "payload": payload})
            return _Reply(json.dumps({"status": "created", "revision": revision}).encode())
        if rest[0] == "usage" and method == "POST":
            self.usages.append({"skill": name, "payload": payload})
            return _Reply(json.dumps({"status": "recorded"}).encode())
        if rest[0] == "installations" and method == "POST":
            self.installations.append({"skill": name, "payload": payload})
            return _Reply(json.dumps({"status": "recorded"}).encode())
        self._not_found(req)


@pytest.fixture
def client(monkeypatch, tmp_path):
    module = load()
    config = tmp_path / "brain-config"
    monkeypatch.setattr(module, "config_dir", lambda: config)
    for name in ("BRAIN_URL", "BRAIN_TOKEN", "BRAIN_TOKEN_FILE", "BRAIN_CA_BUNDLE",
                 "SSL_CERT_FILE", "BRAIN_AGENT", "BRAIN_SESSION_ID", "CODEX_THREAD_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("BRAIN_TOKEN", "test-token")
    server = FakeServer()
    monkeypatch.setattr(module.urllib.request, "urlopen", server)
    return module, server, tmp_path, config


def run(module, argv):
    args = module.parser().parse_args(argv)
    return args.handler(args)


def last_post(server):
    posts = [r for r in server.requests if r["method"] == "POST"]
    assert posts, "no POST request was made"
    return posts[-1]


# ---------------------------------------------------------------------------
# Source-level safety guarantees
# ---------------------------------------------------------------------------

def test_source_never_shells_out_or_touches_git():
    text = SCRIPT.read_text(encoding="utf-8")
    for forbidden in ("import subprocess", "os.system", "shell=True", "popen", "git push", "git commit"):
        assert forbidden not in text.lower(), f"forbidden operation in skill_sync.py: {forbidden}"


# ---------------------------------------------------------------------------
# Config / auth conventions (mirror skills/brain-loop/scripts/brain.py)
# ---------------------------------------------------------------------------

def test_api_url_enforces_https_off_loopback(monkeypatch):
    module = load()
    monkeypatch.setattr(module, "config_dir", lambda: Path("/nonexistent-skill-sync"))
    monkeypatch.setenv("BRAIN_URL", "http://brain.example")
    with pytest.raises(RuntimeError, match="HTTPS"):
        module.api_url()
    monkeypatch.setenv("BRAIN_URL", "https://brain.example")
    assert module.api_url() == "https://brain.example"
    monkeypatch.setenv("BRAIN_URL", "http://127.0.0.1:8083")
    assert module.api_url() == "http://127.0.0.1:8083"


def test_token_file_is_fail_closed(monkeypatch, tmp_path):
    module = load()
    monkeypatch.setattr(module, "config_dir", lambda: tmp_path / "cfg")
    (tmp_path / "cfg").mkdir(exist_ok=True)
    (tmp_path / "cfg" / "token").write_text("fallback-token\n")
    monkeypatch.delenv("BRAIN_TOKEN", raising=False)
    monkeypatch.setenv("BRAIN_TOKEN_FILE", str(tmp_path / "missing"))
    with pytest.raises(RuntimeError, match="BRAIN_TOKEN_FILE"):
        module.resolve_token()
    good = tmp_path / "good-token"
    good.write_text("file-secret\n")
    monkeypatch.setenv("BRAIN_TOKEN_FILE", str(good))
    assert module.resolve_token() == "file-secret"


def test_list_sends_token_when_present_and_plain_when_absent(client, monkeypatch):
    module, server, tmp_path, _ = client
    server.add_skill("demo", {"SKILL.md": b"# demo\n"})
    result = module.command_list(None)
    gets = [r for r in server.requests if r["method"] == "GET"]
    assert gets[0]["path"] == "/api/skills"
    assert gets[0]["headers"].get("Authorization") == "Bearer test-token"
    assert result["skills"][0]["name"] == "demo"
    monkeypatch.delenv("BRAIN_TOKEN", raising=False)
    module.command_list(None)
    assert server.requests[-1]["headers"].get("Authorization") is None


def test_import_requires_token_for_writes(client, monkeypatch):
    module, server, tmp_path, _ = client
    monkeypatch.delenv("BRAIN_TOKEN", raising=False)
    skill_dir = tmp_path / "src"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text("# x\n")
    with pytest.raises(RuntimeError, match="BRAIN_TOKEN"):
        run(module, ["import", "demo", str(skill_dir)])
    assert server.requests == []


# ---------------------------------------------------------------------------
# Path security
# ---------------------------------------------------------------------------

def test_skill_name_validation():
    module = load()
    assert module.validate_skill_name("my-skill.v2") == "my-skill.v2"
    for bad in ("", "../evil", "a/b", "C:x", ".hidden", "a b", "a:b", "x" * 129):
        with pytest.raises(RuntimeError, match="invalid skill name"):
            module.validate_skill_name(bad)


def test_relpath_validation_rejects_traversal_and_windows_forms():
    module = load()
    assert module.validate_relpath("scripts/run.py") == "scripts/run.py"
    for bad in ("", "..", "a/../b", "/etc/passwd", "C:/x", "a\\b", "a//b", "~root/x",
                "a/./b", "x\x00y"):
        with pytest.raises(RuntimeError, match="invalid file path"):
            module.validate_relpath(bad)


def test_checked_target_path_refuses_symlinked_parent(client, tmp_path):
    module, *_ = client
    target = tmp_path / "target"
    target.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (target / "sub").symlink_to(outside)
    with pytest.raises(RuntimeError, match="refusing to write through symlink"):
        module._checked_target_path(target, "sub/f.txt")


def test_import_skips_symlinks(client, tmp_path):
    module, server, tmp_path, _ = client
    src = tmp_path / "src"
    (src / "scripts").mkdir(parents=True)
    (src / "SKILL.md").write_text("# real\n")
    (src / "scripts" / "run.py").write_text("print('hi')\n")
    secret = tmp_path / "secret.txt"
    secret.write_text("private\n")
    (src / "leak.txt").symlink_to(secret)
    (src / "linked-dir").symlink_to(tmp_path / "elsewhere")
    result = run(module, ["import", "demo", str(src)])
    body = json.loads(last_post(server)["body"])
    assert set(body["files"]) == {"SKILL.md", "scripts/run.py"}
    assert result["skipped_links"] == ["leak.txt", "linked-dir"]
    assert base64.b64decode(body["files"]["scripts/run.py"]) == b"print('hi')\n"
    assert "secret" not in json.dumps(body)


# ---------------------------------------------------------------------------
# import
# ---------------------------------------------------------------------------

def test_import_posts_revision_contract(client, tmp_path):
    module, server, tmp_path, _ = client
    src = tmp_path / "src"
    (src / "scripts").mkdir(parents=True)
    (src / "SKILL.md").write_bytes(b"# demo\nutf8: \xc3\xbcber\n")
    (src / "scripts" / "run.py").write_bytes(b"print(1)\n")
    result = run(module, ["import", "demo", str(src)])
    post = last_post(server)
    assert post["method"] == "POST"
    assert post["path"] == "/api/skills/demo/revisions"
    assert post["headers"].get("Authorization") == "Bearer test-token"
    body = json.loads(post["body"])
    assert body["kind"] == "owned"
    assert body["source"] == ""
    assert body["agent"] == "skill-sync/1.0"
    assert body["base_revision"] == ""
    assert body["files"]["SKILL.md"] == base64.b64encode(b"# demo\nutf8: \xc3\xbcber\n").decode()
    assert base64.b64decode(body["files"]["scripts/run.py"]) == b"print(1)\n"
    assert result["status"] == "imported" and result["file_count"] == 2
    assert server.skills["demo"]["files"]["SKILL.md"] == b"# demo\nutf8: \xc3\xbcber\n"


def test_import_external_kind_and_base_revision(client, tmp_path):
    module, server, tmp_path, _ = client
    src = tmp_path / "src"
    src.mkdir()
    (src / "SKILL.md").write_text("# external\n")
    run(module, ["import", "vendor-skill", str(src), "--kind", "external",
                 "--source", "https://example.com/vendor", "--base-revision", "r3",
                 "--agent", "claude-code"])
    body = json.loads(last_post(server)["body"])
    assert body["kind"] == "external"
    assert body["source"] == "https://example.com/vendor"
    assert body["base_revision"] == "r3"
    assert body["agent"] == "claude-code"


def test_import_rejects_empty_directory(client, tmp_path):
    module, server, tmp_path, _ = client
    src = tmp_path / "src"
    src.mkdir()
    with pytest.raises(RuntimeError, match="no regular files"):
        run(module, ["import", "demo", str(src)])
    assert server.requests == []


# ---------------------------------------------------------------------------
# usage
# ---------------------------------------------------------------------------

def test_usage_posts_contract_fields(client):
    module, server, *_ = client
    server.add_skill("demo", {"SKILL.md": b"# demo\n"})
    result = run(module, ["usage", "demo", "--event-id", "ev-42", "--kind", "execute"])
    post = last_post(server)
    assert post["path"] == "/api/skills/demo/usage"
    body = json.loads(post["body"])
    assert body == {"event_id": "ev-42", "agent": "skill-sync/1.0", "kind": "execute"}
    assert result["status"] == "recorded"
    assert server.usages[-1]["skill"] == "demo"


def test_usage_resolves_event_id_from_session_env(client, monkeypatch):
    module, server, *_ = client
    server.add_skill("demo", {"SKILL.md": b"# demo\n"})
    monkeypatch.setenv("BRAIN_SESSION_ID", "sess-7")
    run(module, ["usage", "demo", "--kind", "read"])
    assert json.loads(last_post(server)["body"])["event_id"] == "sess-7"
    monkeypatch.delenv("BRAIN_SESSION_ID", raising=False)
    with pytest.raises(RuntimeError, match="event_id"):
        run(module, ["usage", "demo"])


# ---------------------------------------------------------------------------
# pull: plan vs apply, overwrite protection, prune, integrity
# ---------------------------------------------------------------------------

def make_skill_dir(base: Path) -> Path:
    src = base / "src"
    (src / "scripts").mkdir(parents=True)
    (src / "SKILL.md").write_bytes(b"# v1\n")
    (src / "scripts" / "run.py").write_bytes(b"print('v1')\n")
    return src


def test_pull_plan_writes_nothing(client, tmp_path):
    module, server, tmp_path, config = client
    server.add_skill("demo", {"SKILL.md": b"# v1\n", "scripts/run.py": b"print('v1')\n"})
    target = tmp_path / "target"
    target.mkdir()
    (target / "unrelated.txt").write_text("local\n")
    result = run(module, ["pull", "demo", "--target", str(target)])
    assert result["status"] == "planned"
    assert result["write"] == ["SKILL.md", "scripts/run.py"]
    assert sorted(p.name for p in target.iterdir()) == ["unrelated.txt"]
    assert not (config / "skill-sync").exists()
    assert not any(r["method"] == "POST" for r in server.requests)


def test_pull_apply_writes_files_state_and_installation(client, tmp_path):
    module, server, tmp_path, config = client
    server.add_skill("demo", {"SKILL.md": b"# v1\n", "scripts/run.py": b"print('v1')\n"})
    target = tmp_path / "target"
    result = run(module, ["pull", "demo", "--target", str(target), "--apply"])
    assert result["status"] == "applied"
    assert (target / "SKILL.md").read_bytes() == b"# v1\n"
    assert (target / "scripts" / "run.py").read_bytes() == b"print('v1')\n"
    state = json.loads((config / "skill-sync" / "demo.json").read_text())
    assert state["revision"] == "r1"
    assert state["target"] == str(target)
    assert state["files"]["SKILL.md"] == hashlib.sha256(b"# v1\n").hexdigest()
    assert server.installations[-1]["payload"] == {
        "agent": "skill-sync/1.0", "revision": "r1", "status": "installed"}
    assert result["installation_reported"] is True


def test_pull_refuses_to_overwrite_locally_modified_file(client, tmp_path):
    module, server, tmp_path, _ = client
    server.add_skill("demo", {"SKILL.md": b"# v1\n"})
    target = tmp_path / "target"
    run(module, ["pull", "demo", "--target", str(target), "--apply"])
    (target / "SKILL.md").write_bytes(b"# local edit\n")
    server.skills["demo"]["files"]["SKILL.md"] = b"# v2 remote\n"
    server.skills["demo"]["latest_revision"] = "r2"
    result = run(module, ["pull", "demo", "--target", str(target), "--apply"])
    assert (target / "SKILL.md").read_bytes() == b"# local edit\n"
    assert result["conflict"][0]["path"] == "SKILL.md"
    assert server.installations[-1]["payload"]["status"] == "partial"
    assert result["installation_reported"] is True


def test_pull_force_overwrites_conflict(client, tmp_path):
    module, server, tmp_path, _ = client
    server.add_skill("demo", {"SKILL.md": b"# v1\n"})
    target = tmp_path / "target"
    run(module, ["pull", "demo", "--target", str(target), "--apply"])
    (target / "SKILL.md").write_bytes(b"# local edit\n")
    server.skills["demo"]["files"]["SKILL.md"] = b"# v2 remote\n"
    server.skills["demo"]["latest_revision"] = "r2"
    result = run(module, ["pull", "demo", "--target", str(target), "--apply", "--force"])
    assert (target / "SKILL.md").read_bytes() == b"# v2 remote\n"
    assert result["conflicts_overwritten"] == 1
    assert server.installations[-1]["payload"]["status"] == "installed"


def test_pull_without_baseline_never_clobbers_existing_local_content(client, tmp_path):
    module, server, tmp_path, _ = client
    server.add_skill("demo", {"SKILL.md": b"# remote\n"})
    target = tmp_path / "target"
    target.mkdir()
    (target / "SKILL.md").write_bytes(b"# pre-existing local\n")
    result = run(module, ["pull", "demo", "--target", str(target), "--apply"])
    assert (target / "SKILL.md").read_bytes() == b"# pre-existing local\n"
    assert result["conflict"][0]["path"] == "SKILL.md"
    assert result["untracked"] == []


def test_pull_prune_deletes_only_unchanged_remote_removed_files(client, tmp_path):
    module, server, tmp_path, _ = client
    server.add_skill("demo", {"SKILL.md": b"# v1\n", "old.txt": b"old\n"})
    target = tmp_path / "target"
    run(module, ["pull", "demo", "--target", str(target), "--apply"])
    server.skills["demo"]["files"].pop("old.txt")
    server.skills["demo"]["latest_revision"] = "r2"
    result = run(module, ["pull", "demo", "--target", str(target), "--apply", "--prune"])
    assert result["pruned"] == ["old.txt"]
    assert not (target / "old.txt").exists()
    assert (target / "SKILL.md").read_bytes() == b"# v1\n"


def test_pull_prune_keeps_locally_modified_removed_file(client, tmp_path):
    module, server, tmp_path, _ = client
    server.add_skill("demo", {"SKILL.md": b"# v1\n", "old.txt": b"old\n"})
    target = tmp_path / "target"
    run(module, ["pull", "demo", "--target", str(target), "--apply"])
    (target / "old.txt").write_bytes(b"edited locally\n")
    server.skills["demo"]["files"].pop("old.txt")
    server.skills["demo"]["latest_revision"] = "r2"
    result = run(module, ["pull", "demo", "--target", str(target), "--apply", "--prune"])
    assert result["kept_modified"] == ["old.txt"]
    assert (target / "old.txt").read_bytes() == b"edited locally\n"


def test_pull_prune_without_apply_never_deletes(client, tmp_path):
    module, server, tmp_path, _ = client
    server.add_skill("demo", {"SKILL.md": b"# v1\n", "old.txt": b"old\n"})
    target = tmp_path / "target"
    run(module, ["pull", "demo", "--target", str(target), "--apply"])
    server.skills["demo"]["files"].pop("old.txt")
    run(module, ["pull", "demo", "--target", str(target), "--prune"])
    assert (target / "old.txt").exists()


def test_pull_rejects_server_path_traversal(client, tmp_path):
    module, server, tmp_path, _ = client
    server.add_skill("demo", {"../../evil": b"x"})
    target = tmp_path / "target"
    with pytest.raises(RuntimeError, match="invalid file path"):
        run(module, ["pull", "demo", "--target", str(target), "--apply"])
    assert target.exists() is False or list(target.iterdir()) == []
    assert not any("/files/" in r["path"] for r in server.requests)


def test_pull_rejects_write_through_symlinked_directory(client, tmp_path):
    module, server, tmp_path, _ = client
    server.add_skill("demo", {"sub/data.txt": b"data\n"})
    target = tmp_path / "target"
    target.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (target / "sub").symlink_to(outside)
    with pytest.raises(RuntimeError, match="refusing to write through symlink"):
        run(module, ["pull", "demo", "--target", str(target), "--apply"])
    assert list(outside.iterdir()) == []


def test_pull_integrity_mismatch_aborts_before_write(client, tmp_path):
    module, server, tmp_path, _ = client
    server.add_skill("demo", {"SKILL.md": b"# v1\n"})
    # Corrupt the manifest hash the server reports.
    original = server._detail

    def tampered(name, revision=None):
        detail = original(name, revision)
        detail["files"][0]["sha256"] = "0" * 64
        return detail

    server._detail = tampered
    target = tmp_path / "target"
    with pytest.raises(RuntimeError, match="integrity mismatch"):
        run(module, ["pull", "demo", "--target", str(target), "--apply"])
    assert not target.exists()


def test_pull_percent_encodes_file_paths(client, tmp_path):
    module, server, tmp_path, _ = client
    remote_path = "dir with space/über.txt"
    server.add_skill("demo", {remote_path: b"unicode\n"})
    target = tmp_path / "target"
    result = run(module, ["pull", "demo", "--target", str(target), "--apply"])
    file_requests = [r for r in server.requests if "/files/" in r["raw_path"]]
    assert file_requests[0]["raw_path"].endswith(
        f"/api/skills/demo/files/{quote(remote_path, safe='/')}")
    assert (target / "dir with space" / "über.txt").read_bytes() == b"unicode\n"
    assert result["written"] == [remote_path]


def test_pull_reports_remote_revision_and_skips_installation_when_unchanged(client, tmp_path):
    module, server, tmp_path, _ = client
    server.add_skill("demo", {"SKILL.md": b"# v1\n"})
    target = tmp_path / "target"
    run(module, ["pull", "demo", "--target", str(target), "--apply"])
    installations_before = len(server.installations)
    result = run(module, ["pull", "demo", "--target", str(target), "--apply"])
    assert result["up_to_date"] == ["SKILL.md"]
    assert result["written"] == []
    assert len(server.installations) == installations_before
    assert result["installation_skipped"] == "no changes applied"


def test_import_then_pull_roundtrip(client, tmp_path):
    module, server, tmp_path, _ = client
    src = make_skill_dir(tmp_path)
    run(module, ["import", "demo", str(src)])
    target = tmp_path / "target"
    run(module, ["pull", "demo", "--target", str(target), "--apply"])
    for path in ("SKILL.md", "scripts/run.py"):
        assert (target / path).read_bytes() == (src / path).read_bytes()
    assert server.installations[-1]["payload"]["revision"] == "r2"


def test_pull_pins_file_downloads_to_requested_revision(client, tmp_path):
    # Regression: file downloads used the unpinned /files/ endpoint, so a
    # pinned pull of an older revision fetched the *current* revision's bytes
    # and then failed the sha256 integrity check (or silently pulled the
    # wrong revision when content happened to match).
    module, server, tmp_path, _ = client
    server.add_skill("demo", {"SKILL.md": b"# v1\n", "old.txt": b"old\n"}, revision="r1")
    target = tmp_path / "target"
    result = run(module, ["pull", "demo", "--target", str(target), "--apply", "--revision", "r1"])
    assert result["status"] == "applied"
    assert (target / "SKILL.md").read_bytes() == b"# v1\n"
    # r2 changes content under the same path and drops a file.
    server.skills["demo"]["files"] = {"SKILL.md": b"# v2\n"}
    server.skills["demo"]["latest_revision"] = "r2"
    fresh = tmp_path / "fresh"
    result = run(module, ["pull", "demo", "--target", str(fresh), "--apply", "--revision", "r1"])
    # The pinned pull must fetch r1 bytes, not the current revision's.
    assert (fresh / "SKILL.md").read_bytes() == b"# v1\n"
    assert (fresh / "old.txt").read_bytes() == b"old\n"
    file_requests = [r for r in server.requests if "/files/" in r["raw_path"]]
    assert file_requests and all(r["query"] == "revision=r1" for r in file_requests)
    assert result["revision"] == "r1"


def test_pull_reports_partial_when_prune_keeps_locally_modified_file(client, tmp_path):
    # Regression: kept_modified files are a divergent local state, so the
    # installation report must never claim "installed" for them.
    module, server, tmp_path, _ = client
    server.add_skill("demo", {"SKILL.md": b"# v1\n", "old.txt": b"old\n"})
    target = tmp_path / "target"
    run(module, ["pull", "demo", "--target", str(target), "--apply"])
    (target / "old.txt").write_bytes(b"edited locally\n")
    server.skills["demo"]["files"].pop("old.txt")
    server.skills["demo"]["latest_revision"] = "r2"
    result = run(module, ["pull", "demo", "--target", str(target), "--apply", "--prune"])
    assert result["kept_modified"] == ["old.txt"]
    assert (target / "old.txt").read_bytes() == b"edited locally\n"
    assert result["installation_status"] == "partial"
    assert server.installations[-1]["payload"]["status"] == "partial"


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def test_main_prints_json_error_and_returns_one(client, monkeypatch, capsys, tmp_path):
    module, server, *_ = client
    src = tmp_path / "src"
    src.mkdir()
    (src / "SKILL.md").write_text("# x\n")
    monkeypatch.setattr(sys, "argv", ["skill_sync.py", "import", "BAD/NAME", str(src)])
    code = module.main()
    err = json.loads(capsys.readouterr().err)
    assert code == 1
    assert err["status"] == "error"
    assert "invalid skill name" in err["message"]
    assert server.requests == []


# ---------------------------------------------------------------------------
# CLI size guards: collect_files caps (a mistyped path must never upload
# huge trees; tightened per test so no multi-megabyte fixtures are needed)
# ---------------------------------------------------------------------------


def test_collect_files_caps_file_size(tmp_path):
    module = load()
    module.MAX_FILE_BYTES = 100
    (tmp_path / "SKILL.md").write_bytes(b"x" * 200)
    with pytest.raises(RuntimeError, match="file exceeds 100 byte limit"):
        module.collect_files(tmp_path)


def test_collect_files_caps_total_size(tmp_path):
    module = load()
    module.MAX_TOTAL_BYTES = 100
    (tmp_path / "a.md").write_bytes(b"x" * 60)
    (tmp_path / "b.md").write_bytes(b"x" * 60)
    with pytest.raises(RuntimeError, match="byte total limit"):
        module.collect_files(tmp_path)


def test_collect_files_caps_file_count(tmp_path):
    module = load()
    module.MAX_FILES = 2
    for name in ("a.md", "b.md", "c.md"):
        (tmp_path / name).write_bytes(b"x")
    with pytest.raises(RuntimeError, match="file limit"):
        module.collect_files(tmp_path)


def test_collect_files_within_caps_passes(tmp_path):
    module = load()
    (tmp_path / "SKILL.md").write_bytes(b"x" * 10)
    (tmp_path / "note.md").write_bytes(b"y" * 10)
    files, skipped = module.collect_files(tmp_path)
    assert sorted(files) == ["SKILL.md", "note.md"]
    assert all(isinstance(data, bytes) for data in files.values())
    assert skipped == []
    # the real shipped caps stay generous but absolute (64 MiB / 2000 files)
    assert module.MAX_TOTAL_BYTES == 64 * 1024 * 1024
    assert module.MAX_FILES == 2000
