"""Tests for scripts/local_skill_bridge.py — the local inventory + usage bridge.

All fixtures live under pytest ``tmp_path``: fake skills trees, a fake Hermes
state SQLite (messages table with the columns the bridge joins on) and a
scratch registry ``sync_root``.  Nothing here touches the real
``~/.hermes/skills`` tree, the real ``~/.hermes/state.db`` or the production
``~/hermes-sync``.  Subprocess runs pin ``HOME`` to tmp and pass every path
explicitly, and the in-process runs always pass ``--cursor`` explicitly.

Two subprocess tests additionally prove the script works when invoked from
outside the repository (systemd-unit style: interpreter + absolute script
path, cwd elsewhere) — the script bootstraps its own ``sys.path``.
"""

from __future__ import annotations

import base64
import fcntl
import importlib.util
import json
import os
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from hermes.skill_registry import SkillRegistry

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "local_skill_bridge.py"

SESSION_ID = "20260101_000000_fake"


def load_module():
    spec = importlib.util.spec_from_file_location("local_skill_bridge", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# --------------------------------------------------------------------------
# Builders
# --------------------------------------------------------------------------

def make_skill(root: Path, rel: str, name: str, *, body: str = "") -> Path:
    """A standard well-formed skill: SKILL.md + references/one.md + assets/logo.png,
    with SKILL.md linking both files (so they are registry-mandatory)."""
    skill_dir = root / rel
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: Test skill {name}.\n---\n"
        f"# {name}\n\nSee [one](references/one.md) and [logo](assets/logo.png).\n"
        f"{body}\n",
        encoding="utf-8",
    )
    (skill_dir / "references").mkdir(exist_ok=True)
    (skill_dir / "references" / "one.md").write_text(f"# one\n\nReference for {name}.\n")
    (skill_dir / "assets").mkdir(exist_ok=True)
    (skill_dir / "assets" / "logo.png").write_bytes(b"\x89PNG-fake-logo-" + name.encode())
    return skill_dir


def make_state_db(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(path)
    con.execute(
        """
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY,
            session_id TEXT,
            role TEXT,
            content TEXT,
            tool_call_id TEXT,
            tool_calls TEXT,
            tool_name TEXT,
            tool_call_uid TEXT,
            tool_call_uids TEXT,
            timestamp REAL
        )
        """
    )
    return con


def add_call(con: sqlite3.Connection, mid: int, call_id: str, uid: str,
             fn: str = "skill_view", args: dict | None = None,
             args_raw: str | None = None) -> None:
    arguments = args_raw if args_raw is not None else json.dumps(args or {})
    con.execute(
        "INSERT INTO messages (id, session_id, role, tool_calls, tool_call_uids) "
        "VALUES (?,?,?,?,?)",
        (mid, SESSION_ID, "assistant",
         json.dumps([{"id": call_id, "function": {"name": fn, "arguments": arguments}}]),
         json.dumps({call_id: uid})),
    )


def add_result(con: sqlite3.Connection, mid: int, call_id: str, uid: str,
               content: str, *, tool_name: str = "skill_view") -> None:
    con.execute(
        "INSERT INTO messages (id, session_id, role, content, tool_call_id, "
        "tool_call_uid, tool_name) VALUES (?,?,?,?,?,?,?)",
        (mid, SESSION_ID, "tool", content, call_id, uid, tool_name),
    )


JSON_OK = '{"success": true, "name": "demo-skill", "description": "Demo."}'
JSON_FAIL = '{"success": false, "error": "skill not found"}'
TEXT_OK = "[skill_view] name=demo-skill (120 chars) [SKILL_PRUNED: content elided]"
PRUNED = "[skill_view output demoted at compaction — 19,245 chars preserved]"


@pytest.fixture
def run(capsys):
    """In-process bridge run: returns (exit_code, report, stderr)."""
    module = load_module()

    def _run(*argv: str) -> tuple[int, dict, str]:
        code = module.main(list(argv))
        captured = capsys.readouterr()
        payload = captured.out if captured.out.strip() else captured.err
        report = json.loads(payload)
        return code, report, captured.err
    return _run


def run_cli(*argv: str, cwd: Path | None = None, home: Path | None = None,
            timeout: float = 120) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    if home is not None:
        env["HOME"] = str(home)
    for key in [k for k in env if k.startswith("SKILL_BRIDGE_")]:
        env.pop(key, None)
    return subprocess.run(
        [sys.executable, str(SCRIPT), *argv],
        capture_output=True, text=True, cwd=str(cwd) if cwd else None,
        env=env, timeout=timeout,
    )


def registry(sync_root: Path) -> SkillRegistry:
    return SkillRegistry(sync_root)


def detail(sync_root: Path, skill_id: str) -> dict:
    reg = registry(sync_root)
    try:
        return reg.detail(skill_id)
    finally:
        reg.close()


def list_skills(sync_root: Path) -> dict:
    reg = registry(sync_root)
    try:
        return reg.list()
    finally:
        reg.close()


def bridge_args(tmp: Path, *, skills: Path = None, state: Path = None,
                sync: Path = None, cursor: Path = None, extra=()) -> list[str]:
    args = [
        "--skills-root", str(skills or tmp / "skills"),
        "--state-db", str(state or tmp / "state.db"),
        "--sync-root", str(sync or tmp / "sync"),
        "--cursor", str(cursor or tmp / "cursor.json"),
        "--agent", "test-bridge-agent",
    ]
    return args + list(extra)


@pytest.fixture
def workspace(tmp_path: Path) -> dict:
    """skills tree with one good skill + a state db with one verified call."""
    skills = tmp_path / "skills"
    make_skill(skills, "category/demo", "demo-skill")
    state = tmp_path / "state.db"
    con = make_state_db(state)
    add_call(con, 10, "call_1", "uid_1", args={"name": "demo-skill"})
    add_result(con, 11, "call_1", "uid_1", JSON_OK)
    con.commit()
    con.close()
    return {
        "tmp": tmp_path, "skills": skills, "state": state,
        "sync": tmp_path / "sync", "cursor": tmp_path / "cursor.json",
    }


# --------------------------------------------------------------------------
# CLI / importability
# --------------------------------------------------------------------------

def test_help_runs_via_subprocess_from_any_cwd(tmp_path):
    proc = run_cli("--help", cwd=tmp_path)
    assert proc.returncode == 0
    assert "local_skill_bridge" in proc.stdout
    assert "ownership-map" in proc.stdout


def test_end_to_end_subprocess_publishes_and_records(tmp_path):
    skills = tmp_path / "skills"
    make_skill(skills, "category/demo", "demo-skill")
    state = tmp_path / "state.db"
    con = make_state_db(state)
    add_call(con, 10, "call_1", "uid_1", args={"name": "demo-skill"})
    add_result(con, 11, "call_1", "uid_1", JSON_OK)
    con.commit()
    con.close()
    ownership = tmp_path / "ownership.json"
    ownership.write_text(json.dumps({"demo-skill": {"kind": "owned", "source": "operator-authored"}}))
    sync = tmp_path / "sync"
    cursor = tmp_path / "cursor.json"
    (tmp_path / "elsewhere").mkdir(exist_ok=True)

    proc = run_cli(
        "--skills-root", str(skills), "--state-db", str(state),
        "--sync-root", str(sync), "--agent", "hermes@test-host",
        "--ownership-map", str(ownership), "--cursor", str(cursor),
        cwd=tmp_path / "elsewhere", home=tmp_path,
    )
    assert proc.returncode == 0, proc.stderr
    report = json.loads(proc.stdout)
    assert report["status"] == "ok"
    assert [p["skill"] for p in report["inventory"]["published"]] == ["demo-skill"]
    assert report["usage"]["events_recorded"] == 1
    assert report["usage"]["recorded_completed"] == 1
    assert report["cursor_updated"] is True

    d = detail(sync, "demo-skill")
    assert d["kind"] == "owned"
    assert d["source"] == "operator-authored"
    assert d["usage"]["read"] == 1
    assert d["usage"]["execute"] == 0
    assert d["installations"][0]["agent"] == "hermes@test-host"
    assert cursor.is_file()


# --------------------------------------------------------------------------
# Inventory: full tree, provenance
# --------------------------------------------------------------------------

def test_publishes_full_tree_with_references_and_assets(workspace, run):
    skills = workspace["skills"]
    extra = skills / "category/demo"
    (extra / "scripts").mkdir()
    (extra / "scripts" / "run.py").write_text("#!/usr/bin/env python3\nprint('x')\n")
    (extra / "deep").mkdir()
    (extra / "deep" / "nested").mkdir()
    (extra / "deep" / "nested" / "data.txt").write_bytes(b"payload")

    code, report, _ = run(*bridge_args(workspace["tmp"]))
    assert code == 0
    assert report["inventory"]["errors"] == 0

    d = detail(workspace["sync"], "demo-skill")
    paths = {f["path"] for f in d["files"]}
    assert paths == {
        "SKILL.md", "references/one.md", "assets/logo.png",
        "scripts/run.py", "deep/nested/data.txt",
    }
    reg = registry(workspace["sync"])
    try:
        fetched = reg.file("demo-skill", "assets/logo.png")
        assert base64.b64decode(fetched["content_base64"]) == \
            (extra / "assets" / "logo.png").read_bytes()
    finally:
        reg.close()


def test_unknown_skill_is_unverified_external_not_owned(workspace, run):
    code, report, _ = run(*bridge_args(workspace["tmp"]))
    assert code == 0
    d = detail(workspace["sync"], "demo-skill")
    assert d["kind"] == "external"
    assert d["source"] == "local-installed:unverified"
    assert "demo-skill" in report["inventory"]["unverified_sources"]
    assert report["inventory"]["mapped_sources"] == []


def test_ownership_map_marks_owned(workspace, run, tmp_path):
    ownership = tmp_path / "ownership.json"
    ownership.write_text(json.dumps({
        "demo-skill": {"kind": "owned", "source": "operator-authored"},
    }))
    code, report, _ = run(*bridge_args(workspace["tmp"],
                                        extra=["--ownership-map", str(ownership)]))
    assert code == 0
    d = detail(workspace["sync"], "demo-skill")
    assert d["kind"] == "owned"
    assert d["source"] == "operator-authored"
    assert report["inventory"]["mapped_sources"] == ["demo-skill"]
    assert report["inventory"]["ownership_map_unused"] == []


def test_ownership_map_unused_entries_reported(workspace, run, tmp_path):
    ownership = tmp_path / "ownership.json"
    ownership.write_text(json.dumps({
        "ghost-skill": {"kind": "external", "source": "https://example.com"},
    }))
    code, report, _ = run(*bridge_args(workspace["tmp"],
                                        extra=["--ownership-map", str(ownership)]))
    assert code == 0
    assert report["inventory"]["ownership_map_unused"] == ["ghost-skill"]


@pytest.mark.parametrize("payload", [
    {"demo-skill": {"kind": "banana"}},
    {"demo-skill": {"kind": "external", "source": ""}},
    {"demo-skill": "owned"},
    ["not", "an", "object"],
])
def test_malformed_ownership_map_is_fatal_nothing_published(tmp_path, run, payload):
    skills = tmp_path / "skills"
    make_skill(skills, "category/demo", "demo-skill")
    state = tmp_path / "state.db"
    con = make_state_db(state)
    con.commit()
    con.close()
    ownership = tmp_path / "ownership.json"
    ownership.write_text(json.dumps(payload))

    code, report, err = run(*bridge_args(tmp_path, skills=skills, state=state,
                                         extra=["--ownership-map", str(ownership)]))
    assert code == 1
    assert report["status"] == "error"
    assert list_skills(tmp_path / "sync")["count"] == 0
    assert not (tmp_path / "cursor.json").exists()


# --------------------------------------------------------------------------
# Inventory: revisions, idempotency, conflicts
# --------------------------------------------------------------------------

def test_unchanged_content_not_republished_and_installation_idempotent(workspace, run):
    code1, report1, _ = run(*bridge_args(workspace["tmp"]))
    assert report1["inventory"]["published"][0]["revision"] == 1

    code2, report2, _ = run(*bridge_args(workspace["tmp"]))
    assert code2 == 0
    assert report2["inventory"]["published"] == []
    assert report2["inventory"]["unchanged"] == [
        {"skill": "demo-skill", "revision": 1, "dir": "category/demo"}
    ]
    assert report2["inventory"]["installation_unchanged"] == 1
    assert report2["inventory"]["installation_registered"] == []

    d = detail(workspace["sync"], "demo-skill")
    assert len(d["revisions"]) == 1
    assert d["installations"][0]["revision"] == 1


def test_modified_local_content_creates_new_revision(workspace, run):
    run(*bridge_args(workspace["tmp"]))
    one = workspace["skills"] / "category/demo/references/one.md"
    one.write_text("# one\n\nUpdated reference.\n")

    code, report, _ = run(*bridge_args(workspace["tmp"]))
    assert code == 0
    entry = report["inventory"]["published"][0]
    assert entry["revision"] == 2
    assert entry["base_revision"] == 1

    d = detail(workspace["sync"], "demo-skill")
    assert len(d["revisions"]) == 2
    reg = registry(workspace["sync"])
    try:
        fetched = reg.file("demo-skill", "references/one.md")
        assert base64.b64decode(fetched["content_base64"]) == one.read_bytes()
    finally:
        reg.close()


def test_manual_brain_edit_is_not_overwritten(workspace, run):
    run(*bridge_args(workspace["tmp"]))  # bridge publishes r1, cursor at r1

    # A manual Brain-side edit publishes r2 with different content.
    reg = registry(workspace["sync"])
    try:
        files = {"SKILL.md": (workspace["skills"] / "category/demo/SKILL.md").read_text()}
        files["SKILL.md"] = files["SKILL.md"].replace("Test skill", "Manually edited")
        files["references/one.md"] = "# one\n\nManual body.\n"
        files["assets/logo.png"] = b"manual-bytes"
        reg.publish(
            files={p: base64.b64encode(d if isinstance(d, bytes) else d.encode()).decode()
                   for p, d in files.items()},
            kind="external", agent="manual-editor", base_revision=1,
            source="local-installed:unverified", name="demo-skill",
        )
    finally:
        reg.close()

    # Local content also changes: the bridge must refuse to clobber r2.
    (workspace["skills"] / "category/demo/references/one.md").write_text("# local change\n")
    code, report, _ = run(*bridge_args(workspace["tmp"]))
    assert code == 0
    conflict = report["inventory"]["conflicts"][0]
    assert conflict["skill"] == "demo-skill"
    assert conflict["registry_revision"] == 2
    assert conflict["local_changed"] is True
    assert report["inventory"]["published"] == []

    d = detail(workspace["sync"], "demo-skill")
    assert d["current_revision"] == 2
    reg = registry(workspace["sync"])
    try:
        fetched = reg.file("demo-skill", "references/one.md")
        assert base64.b64decode(fetched["content_base64"]) == b"# one\n\nManual body.\n"
    finally:
        reg.close()

    # --force overrides the protection on purpose.
    code, report, _ = run(*bridge_args(workspace["tmp"], extra=["--force"]))
    assert code == 0
    assert report["inventory"]["published"][0]["revision"] == 3


def test_registry_ahead_with_unchanged_local_reports_conflict(workspace, run):
    run(*bridge_args(workspace["tmp"]))
    reg = registry(workspace["sync"])
    try:
        files = {
            "SKILL.md": (workspace["skills"] / "category/demo/SKILL.md").read_text(),
            "references/one.md": "# manual\n",
            "assets/logo.png": b"manual",
        }
        reg.publish(
            files={p: base64.b64encode(d if isinstance(d, bytes) else d.encode()).decode()
                   for p, d in files.items()},
            kind="external", agent="manual-editor", base_revision=1,
            source="local-installed:unverified", name="demo-skill",
        )
    finally:
        reg.close()

    code, report, _ = run(*bridge_args(workspace["tmp"]))
    assert code == 0
    conflict = report["inventory"]["conflicts"][0]
    assert conflict["local_changed"] is False
    assert report["inventory"]["published"] == []
    assert detail(workspace["sync"], "demo-skill")["current_revision"] == 2


def test_failed_publish_does_not_advance_cursor_into_flipflop(workspace, run):
    """If publish failed, the cursor stays behind so the next run retries."""
    run(*bridge_args(workspace["tmp"]))
    # Corrupt local content so the next publish fails (missing reference).
    one = workspace["skills"] / "category/demo/references/one.md"
    one.unlink()
    code, report, _ = run(*bridge_args(workspace["tmp"]))
    assert code == 0
    assert report["inventory"]["failed"]
    assert report["status"] == "completed_with_errors"

    one.write_text("# one\n\nFixed reference for demo-skill.\n")
    code, report, _ = run(*bridge_args(workspace["tmp"]))
    assert report["inventory"]["published"][0]["revision"] == 2


# --------------------------------------------------------------------------
# Inventory: validation failures reported per skill (never partial, never fatal)
# --------------------------------------------------------------------------

def test_missing_reference_blocks_publication_entirely(tmp_path, run):
    skills = tmp_path / "skills"
    make_skill(skills, "category/broken", "broken-skill")
    (skills / "category/broken/references/one.md").unlink()
    make_skill(skills, "category/good", "good-skill")
    state = tmp_path / "state.db"
    con = make_state_db(state)
    con.commit()
    con.close()

    code, report, _ = run(*bridge_args(tmp_path, skills=skills, state=state))
    assert code == 0
    assert report["status"] == "completed_with_errors"
    failed = report["inventory"]["failed"][0]
    assert failed["skill"] == "broken-skill"
    assert "references/one.md" in failed["error"]
    assert [p["skill"] for p in report["inventory"]["published"]] == ["good-skill"]

    reg = registry(tmp_path / "sync")
    try:
        from hermes.skill_registry import SkillNotFound
        with pytest.raises(SkillNotFound):
            reg.detail("broken-skill")
    finally:
        reg.close()


def test_referenced_symlink_blocks_publication(tmp_path, run):
    skills = tmp_path / "skills"
    make_skill(skills, "category/demo", "demo-skill")
    one = skills / "category/demo/references/one.md"
    outside = tmp_path / "outside.md"
    outside.write_text("# secret outside the skill tree\n")
    one.unlink()
    one.symlink_to(outside)

    state = tmp_path / "state.db"
    con = make_state_db(state)
    con.commit()
    con.close()

    code, report, _ = run(*bridge_args(tmp_path, skills=skills, state=state))
    assert code == 0
    assert report["status"] == "completed_with_errors"
    failed = report["inventory"]["failed"][0]
    assert failed["skill"] == "demo-skill"
    assert "references/one.md" in failed["error"]
    assert "references/one.md" in report["inventory"]["skipped_files"]["symlink"]["category/demo"]
    assert list_skills(tmp_path / "sync")["count"] == 0
    # The symlink was never dereferenced: no outside content entered the tree.
    assert not (tmp_path / "sync/skill_registry/files").exists() or \
        all(b"secret outside" not in p.read_bytes()
            for p in (tmp_path / "sync/skill_registry/files").rglob("*[!l]*") if p.is_file())


def test_unreferenced_junk_is_skipped_but_publish_succeeds(tmp_path, run):
    skills = tmp_path / "skills"
    skill = make_skill(skills, "category/demo", "demo-skill")
    (skill / "__pycache__").mkdir()
    (skill / "__pycache__" / "demo.pyc").write_bytes(b"\x00\x01")
    (skill / ".hidden").mkdir()
    (skill / ".hidden" / "notes.txt").write_text("hidden")
    (skill / ".DS_Store").write_bytes(b"junk")
    (skill / "big.bin").write_bytes(b"x" * (1_000_000 + 1))
    (skill / "config.env").write_text("SECRET=1\n")
    (skill / "agent-token.txt").write_text("token material\n")
    (skill / "unreferenced-link.md").symlink_to(tmp_path / "outside.md")
    state = tmp_path / "state.db"
    con = make_state_db(state)
    con.commit()
    con.close()

    code, report, _ = run(*bridge_args(tmp_path, skills=skills, state=state))
    assert code == 0
    assert report["inventory"]["errors"] == 0
    assert report["inventory"]["published"][0]["skill"] == "demo-skill"

    d = detail(tmp_path / "sync", "demo-skill")
    assert {f["path"] for f in d["files"]} == {"SKILL.md", "references/one.md", "assets/logo.png"}
    skipped = report["inventory"]["skipped_files"]
    # Whole skipped directories are recorded by name (their contents never walk).
    assert "__pycache__" in skipped["cache"]["category/demo"]
    assert ".hidden" in skipped["hidden"]["category/demo"]
    assert ".DS_Store" in skipped["hidden"]["category/demo"]
    assert "big.bin" in skipped["oversize"]["category/demo"]
    assert "config.env" in skipped["secret"]["category/demo"]
    assert "agent-token.txt" in skipped["secret"]["category/demo"]
    assert "unreferenced-link.md" in skipped["symlink"]["category/demo"]


def test_over_file_limit_reported_not_fatal(tmp_path, run):
    skills = tmp_path / "skills"
    heavy = make_skill(skills, "category/heavy", "heavy-skill")
    for i in range(199):  # SKILL.md + 199 = 200 files == the limit is 200, so use 201
        (heavy / f"part{i}.txt").write_text(f"part {i}")
    # total now SKILL.md, one.md, logo.png + 199 = 202 files > 200
    make_skill(skills, "category/good", "good-skill")
    state = tmp_path / "state.db"
    con = make_state_db(state)
    con.commit()
    con.close()

    code, report, _ = run(*bridge_args(tmp_path, skills=skills, state=state))
    assert code == 0
    failed = report["inventory"]["failed"][0]
    assert failed["skill"] == "heavy-skill"
    assert "200" in failed["error"]
    assert [p["skill"] for p in report["inventory"]["published"]] == ["good-skill"]


def test_invalid_frontmatter_per_skill_not_fatal(tmp_path, run):
    skills = tmp_path / "skills"
    bad = make_skill(skills, "category/bad", "bad-skill")
    (bad / "SKILL.md").write_text("no frontmatter here\n")
    make_skill(skills, "category/good", "good-skill")
    state = tmp_path / "state.db"
    con = make_state_db(state)
    con.commit()
    con.close()

    code, report, _ = run(*bridge_args(tmp_path, skills=skills, state=state))
    assert code == 0
    assert report["inventory"]["failed"][0]["skill"] == "category/bad"
    assert "unusable SKILL.md frontmatter" in report["inventory"]["failed"][0]["error"]
    assert [p["skill"] for p in report["inventory"]["published"]] == ["good-skill"]


def test_duplicate_skill_name_across_dirs(tmp_path, run):
    skills = tmp_path / "skills"
    make_skill(skills, "category/one", "dup-skill")
    make_skill(skills, "category/two", "dup-skill")
    state = tmp_path / "state.db"
    con = make_state_db(state)
    con.commit()
    con.close()

    code, report, _ = run(*bridge_args(tmp_path, skills=skills, state=state))
    assert code == 0
    failed = report["inventory"]["failed"][0]
    assert failed["skill"] == "dup-skill"
    assert "duplicate" in failed["error"]
    assert len(report["inventory"]["published"]) == 1
    assert len(detail(tmp_path / "sync", "dup-skill")["revisions"]) == 1


def test_nested_and_shallow_skill_depths_found(tmp_path, run):
    skills = tmp_path / "skills"
    make_skill(skills, "top-skill", "top-skill")
    make_skill(skills, "cat/sub/mid-skill", "mid-skill")
    make_skill(skills, "nature-skills/skills/nature/deep-skill", "deep-skill")
    state = tmp_path / "state.db"
    con = make_state_db(state)
    con.commit()
    con.close()

    code, report, _ = run(*bridge_args(tmp_path, skills=skills, state=state))
    assert code == 0
    published = sorted(p["skill"] for p in report["inventory"]["published"])
    assert published == ["deep-skill", "mid-skill", "top-skill"]


def test_missing_skills_root_is_fatal(tmp_path, run):
    state = tmp_path / "state.db"
    con = make_state_db(state)
    con.commit()
    con.close()
    code, report, _ = run(*bridge_args(tmp_path, state=state,
                                        skills=tmp_path / "nope"))
    assert code == 1
    assert report["status"] == "error"
    assert "not a directory" in report["error"]


def test_missing_locally_cursor_entry_dropped_and_reported(workspace, run):
    run(*bridge_args(workspace["tmp"]))
    import shutil
    shutil.rmtree(workspace["skills"] / "category")
    code, report, _ = run(*bridge_args(workspace["tmp"]))
    assert code == 0
    assert report["inventory"]["missing_locally"] == ["demo-skill"]
    assert report["inventory"]["registry_only"] == ["demo-skill"]


# --------------------------------------------------------------------------
# Usage extraction
# --------------------------------------------------------------------------

def build_usage_db(state: Path) -> sqlite3.Connection:
    con = make_state_db(state)
    # 10: verified JSON success -> recorded (completed)
    add_call(con, 10, "call_1", "uid_1", args={"name": "demo-skill"})
    add_result(con, 11, "call_1", "uid_1", JSON_OK)
    # 12: no result rows -> recorded as read request
    add_call(con, 12, "call_2", "uid_2", args={"name": "demo-skill"})
    # 13: failed call -> never recorded
    add_call(con, 13, "call_3", "uid_3", args={"name": "demo-skill"})
    add_result(con, 14, "call_3", "uid_3", JSON_FAIL)
    # 15: execute_code row whose source merely mentions skill_view -> ignored
    add_call(con, 15, "call_4", "uid_4", fn="execute_code",
             args_raw="from hermes_tools import skill_view; skill_view('demo-skill')")
    add_result(con, 16, "call_4", "uid_4", "done", tool_name="execute_code")
    # 17: result is a compaction placeholder -> recorded as request
    add_call(con, 17, "call_5", "uid_5", args={"name": "demo-skill"})
    add_result(con, 18, "call_5", "uid_5", PRUNED)
    # 19: legacy text success form -> recorded (completed)
    add_call(con, 19, "call_6", "uid_6", args={"name": "demo-skill"})
    add_result(con, 20, "call_6", "uid_6", TEXT_OK)
    # 21: unknown skill -> unmatched, not recorded
    add_call(con, 21, "call_7", "uid_7", args={"name": "ghost-skill"})
    add_result(con, 22, "call_7", "uid_7",
               '{"success": true, "name": "ghost-skill"}')
    # 23: duplicate result rows (JSON + pruned) for one call -> completed once
    add_call(con, 23, "call_8", "uid_8", args={"name": "demo-skill"})
    add_result(con, 24, "call_8", "uid_8", JSON_OK)
    add_result(con, 25, "call_8", "uid_8", PRUNED)
    # 26: assistant call with args name only, result name recovered from JSON
    add_call(con, 26, "call_9", "uid_9", args={"name": "demo-skill"})
    con.commit()
    return con


def test_usage_outcomes_recorded_honestly(workspace, run):
    state = workspace["tmp"] / "usage.db"
    con = build_usage_db(state)
    con.close()
    code, report, _ = run(*bridge_args(workspace["tmp"], state=state))
    assert code == 0
    usage = report["usage"]
    assert usage["calls_seen"] == 8
    assert usage["recorded_completed"] == 3   # call_1, call_6, call_8
    assert usage["recorded_request_only"] == 3  # call_2, call_5, call_9
    assert usage["events_recorded"] == 6
    assert usage["failed_calls"] == 1          # call_3
    assert usage["unmatched_skills"] == {"ghost-skill": 1}
    assert usage["record_errors"] == []

    d = detail(workspace["sync"], "demo-skill")
    assert d["usage"]["read"] == 6
    assert d["usage"]["execute"] == 0
    assert all(e["action"] == "read" for e in d["usage"]["events"])
    assert {e["agent"] for e in d["usage"]["events"]} == {"test-bridge-agent"}


def test_usage_dedup_across_runs_and_cursor_advance(workspace, run):
    state = workspace["tmp"] / "usage.db"
    con = build_usage_db(state)
    con.close()
    run(*bridge_args(workspace["tmp"], state=state))
    assert detail(workspace["sync"], "demo-skill")["usage"]["read"] == 6

    # Simulate a crash between recording and cursor save: rewind the cursor.
    cursor = json.loads(workspace["cursor"].read_text())
    cursor["usage"]["last_message_id"] = 0
    workspace["cursor"].write_text(json.dumps(cursor))

    code, report, _ = run(*bridge_args(workspace["tmp"], state=state))
    usage = report["usage"]
    assert usage["events_recorded"] == 0
    assert usage["events_deduplicated"] == 6
    assert detail(workspace["sync"], "demo-skill")["usage"]["read"] == 6

    # Cursor advanced: a third run processes nothing.
    code, report, _ = run(*bridge_args(workspace["tmp"], state=state))
    assert report["usage"]["calls_seen"] == 0
    assert report["usage"]["events_recorded"] == 0


def test_usage_records_only_new_messages_incrementally(workspace, run):
    # The workspace fixture already seeded call_1 (completed) at mids 10/11.
    run(*bridge_args(workspace["tmp"]))
    assert detail(workspace["sync"], "demo-skill")["usage"]["read"] == 1

    con = sqlite3.connect(workspace["state"])
    add_call(con, 50, "call_2", "uid_2", args={"name": "demo-skill"})
    add_result(con, 51, "call_2", "uid_2", JSON_OK)
    con.commit()
    con.close()
    code, report, _ = run(*bridge_args(workspace["tmp"]))
    assert report["usage"]["calls_seen"] == 1
    assert report["usage"]["events_recorded"] == 1
    assert detail(workspace["sync"], "demo-skill")["usage"]["read"] == 2


def test_usage_max_events_cap(workspace, run):
    state = workspace["tmp"] / "usage.db"
    con = build_usage_db(state)
    con.close()
    code, report, _ = run(*bridge_args(workspace["tmp"], state=state,
                                        extra=["--max-usage-events", "2"]))
    usage = report["usage"]
    assert usage["events_recorded"] == 2
    assert usage["capped"] is True
    assert detail(workspace["sync"], "demo-skill")["usage"]["read"] == 2
    # Cursor stopped at the last fully processed message; a second run
    # continues without re-recording the capped events.
    code, report, _ = run(*bridge_args(workspace["tmp"], state=state))
    assert report["usage"]["events_deduplicated"] == 1
    assert report["usage"]["events_recorded"] == 4
    assert detail(workspace["sync"], "demo-skill")["usage"]["read"] == 6


def test_state_db_is_never_modified(workspace, run):
    state = workspace["tmp"] / "usage.db"
    con = build_usage_db(state)
    con.close()
    before = state.read_bytes()
    code, report, _ = run(*bridge_args(workspace["tmp"], state=state))
    assert code == 0
    assert report["usage"]["events_recorded"] > 0
    assert state.read_bytes() == before
    assert not (state.parent / "usage.db-wal").exists()
    assert not (state.parent / "usage.db-shm").exists()


def test_state_db_without_messages_table_is_fatal(tmp_path, run):
    skills = tmp_path / "skills"
    make_skill(skills, "category/demo", "demo-skill")
    state = tmp_path / "state.db"
    con = sqlite3.connect(state)
    con.execute("CREATE TABLE sessions (id TEXT)")
    con.commit()
    con.close()
    code, report, _ = run(*bridge_args(tmp_path, skills=skills, state=state))
    assert code == 1
    assert report["status"] == "error"
    assert "messages" in report["error"]


def test_state_db_missing_file_is_fatal(tmp_path, run):
    skills = tmp_path / "skills"
    make_skill(skills, "category/demo", "demo-skill")
    code, report, _ = run(*bridge_args(tmp_path, skills=skills,
                                        state=tmp_path / "missing.db"))
    assert code == 1
    assert "not a file" in report["error"]


def test_usage_kind_is_read_never_execute(workspace, run):
    """Even a hypothetical execute tool result never becomes kind=execute:
    skill_view rows are only ever recorded as reads."""
    state = workspace["tmp"] / "usage.db"
    con = build_usage_db(state)
    con.close()
    run(*bridge_args(workspace["tmp"], state=state))
    d = detail(workspace["sync"], "demo-skill")
    assert d["usage"]["execute"] == 0
    assert d["usage"]["read"] == 6


# --------------------------------------------------------------------------
# Phase flags, dry-run, cursor placement, locking, strict mode
# --------------------------------------------------------------------------

def test_dry_run_reports_plan_without_any_writes(tmp_path, run):
    skills = tmp_path / "skills"
    make_skill(skills, "category/demo", "demo-skill")
    state = tmp_path / "state.db"
    con = make_state_db(state)
    add_call(con, 10, "call_1", "uid_1", args={"name": "demo-skill"})
    add_result(con, 11, "call_1", "uid_1", JSON_OK)
    con.commit()
    con.close()

    code, report, _ = run(*bridge_args(tmp_path, skills=skills, state=state,
                                        extra=["--dry-run"]))
    assert code == 0
    assert report["cursor_updated"] is False
    assert report["inventory"]["planned_publish"] == [{
        "skill": "demo-skill", "kind": "external",
        "source": "local-installed:unverified",
        "base_revision": 0, "file_count": 3,
    }]
    assert report["usage"]["events_recorded"] == 1
    assert list_skills(tmp_path / "sync")["count"] == 0
    assert not (tmp_path / "cursor.json").exists()


def test_no_usage_and_no_inventory_flags(tmp_path, run):
    skills = tmp_path / "skills"
    make_skill(skills, "category/demo", "demo-skill")
    state = tmp_path / "state.db"
    con = build_usage_db(state)
    con.close()

    code, report, _ = run(*bridge_args(tmp_path, skills=skills, state=state,
                                        extra=["--no-usage"]))
    assert code == 0
    assert report["usage"] is None
    assert report["inventory"]["published"]

    code, report, _ = run(*bridge_args(tmp_path, skills=skills, state=state,
                                        extra=["--no-inventory"]))
    assert code == 0
    assert report["inventory"] is None
    assert report["usage"]["events_recorded"] == 6

    code, report, err = run(*bridge_args(tmp_path, skills=skills, state=state,
                                          extra=["--no-inventory", "--no-usage"]))
    assert code == 1
    assert report["status"] == "error"


def test_default_cursor_is_private_outside_repo(tmp_path, monkeypatch, run):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    module = load_module()
    paths = module.resolve_paths(module.build_parser().parse_args([]))
    cursor = paths["cursor"]
    assert ROOT not in cursor.parents
    assert cursor.parent == home / ".config" / "brain" / "local-skill-bridge"

    # The key binds the resolved triple: a different sync root gets its own cursor.
    other = module.resolve_paths(
        module.build_parser().parse_args(["--sync-root", str(tmp_path / "other-sync")])
    )
    assert other["cursor"].name != cursor.name

    # A real run with the default cursor writes mode-0600 state outside the repo.
    skills = tmp_path / "skills"
    make_skill(skills, "category/demo", "demo-skill")
    state = tmp_path / "state.db"
    con = make_state_db(state)
    con.commit()
    con.close()
    argv = [
        "--skills-root", str(skills), "--state-db", str(state),
        "--sync-root", str(tmp_path / "sync"), "--agent", "agent",
    ]
    # The cursor key binds the resolved roots, so resolve the same argv.
    run_cursor = module.resolve_paths(module.build_parser().parse_args(argv))["cursor"]
    assert run_cursor.parent == cursor.parent
    code = module.main(argv)
    assert code == 0
    assert run_cursor.is_file()
    assert stat.S_IMODE(run_cursor.stat().st_mode) == 0o600
    assert stat.S_IMODE(run_cursor.parent.stat().st_mode) == 0o700
    data = json.loads(run_cursor.read_text())
    assert "demo-skill" in data["skills"]


def test_overlapping_run_is_rejected_by_lock(tmp_path, capsys):
    cursor = tmp_path / "cursor.json"
    cursor.parent.mkdir(parents=True, exist_ok=True)
    lock_path = Path(str(cursor) + ".lock")
    handle = open(lock_path, "a+b")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        proc = run_cli(
            "--skills-root", str(tmp_path / "skills"),
            "--state-db", str(tmp_path / "state.db"),
            "--sync-root", str(tmp_path / "sync"),
            "--cursor", str(cursor), home=tmp_path,
        )
        assert proc.returncode == 1
        report = json.loads(proc.stderr)
        assert "lock" in report["error"]
    finally:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()


def test_strict_exit_code_on_per_skill_issues(tmp_path, run):
    skills = tmp_path / "skills"
    make_skill(skills, "category/broken", "broken-skill")
    (skills / "category/broken/references/one.md").unlink()
    state = tmp_path / "state.db"
    con = make_state_db(state)
    con.commit()
    con.close()
    args = bridge_args(tmp_path, skills=skills, state=state)

    code, report, _ = run(*args)
    assert code == 0
    assert report["status"] == "completed_with_errors"

    code, report, _ = run(*args, "--strict")
    assert code == 2
