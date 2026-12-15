"""Tests for scripts/gallery_skill_bridge.py — the private viz-templates bridge.

All fixtures live under pytest ``tmp_path``: fake gallery catalog trees and a
scratch registry ``sync_root``.  Nothing here touches the production
``/root/hermes-sync`` registry or writes the real ``/root/ops/plotting``
gallery (the one real-catalog test is a strictly read-only dry run into a
scratch sync root).  Subprocess runs invoke the script exactly the way the
operator does: interpreter + absolute script path, cwd elsewhere.

Covered guarantees:
* private path safety (whitelist, traversal refusal, symlink refusal),
* no deletion — import never writes the gallery root; export never prunes,
* catalog.yaml is deployed LAST so the live gallery reads new content only
  after every individual file is in place,
* bundle registry limits are explicit, instance-scoped and necessary (the
  stock defaults reject the real catalog bundle),
* the Brain skills page links to /gallery through the generic shared nav
  (no existing file edits).
"""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from hermes.skill_registry import (
    DEFAULT_LIMITS,
    SkillRegistry,
    SkillRegistryError,
    SkillValidationError,
)
from hermes.workspace import shell

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "gallery_skill_bridge.py"
REAL_GALLERY = Path("/root/ops/plotting")


def _real_catalog_present() -> bool:
    """Collection-safe probe for the private production gallery.

    ``Path.is_file()`` can *raise* (Python 3.13 pathlib propagates
    ``PermissionError``) when the private tree is absent or unreadable —
    exactly the case on a CI runner. The probe must skip the real-gallery
    tests there, never crash test collection.
    """
    try:
        return (REAL_GALLERY / "catalog.yaml").is_file()
    except OSError:
        return False

BUNDLE_LIMITS = {
    "max_files": 1000,
    "max_file_bytes": 4 * 1024 * 1024,
    "max_total_bytes": 64 * 1024 * 1024,
}


def load_module():
    spec = importlib.util.spec_from_file_location("gallery_skill_bridge", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def make_gallery(root: Path, *, templates=2, demos=2, big_demo=False) -> Path:
    """A minimal but realistic gallery catalog tree."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "catalog.yaml").write_text(
        "schema_version: 3\npurpose: test catalog\n", encoding="utf-8"
    )
    (root / "templates").mkdir()
    for i in range(templates):
        (root / "templates" / f"tpl_{i}.R").write_text(
            f"# generic template {i}\nplot(x, y)\n", encoding="utf-8"
        )
    (root / "demo_fig").mkdir()
    for i in range(demos):
        payload = b"\x89PNG-fake-" + bytes([i]) * 16
        if big_demo and i == 0:
            payload = payload + b"\x00" * (1_500_000)  # > default 1 MB per file
        (root / "demo_fig" / f"tpl_{i}_demo.png").write_bytes(payload)
    return root


def snapshot(root: Path) -> dict[str, tuple[bytes, int, int]]:
    """path -> (content bytes, mode, mtime_ns) for every file under root."""
    snap: dict[str, tuple[bytes, int, int]] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file() and not path.is_symlink():
            info = path.stat()
            snap[path.relative_to(root).as_posix()] = (
                path.read_bytes(),
                stat.S_IMODE(info.st_mode),
                info.st_mtime_ns,
            )
    return snap


def run_cli(tmp_path: Path, *args: str) -> tuple[int, dict]:
    """Invoke the script like the operator does (absolute path, cwd elsewhere)."""
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        timeout=120,
    )
    report = json.loads(proc.stdout) if proc.stdout.strip() else {}
    return proc.returncode, report


# ---------------------------------------------------------------------------
# import
# ---------------------------------------------------------------------------


def test_import_dryrun_is_default_and_publishes_nothing(tmp_path):
    gallery = make_gallery(tmp_path / "gallery")
    sync = tmp_path / "sync"
    code, report = run_cli(
        tmp_path,
        "--gallery-root", str(gallery),
        "--sync-root", str(sync),
        "--agent", "tester",
        "import",
    )
    assert code == 0
    assert report["applied"] is False
    assert report["up_to_date"] is False
    assert report["skill_id"] == "viz-templates"
    assert report["kind"] == "owned"
    assert report["source"] == "private:viz-skills"
    assert report["agent"] == "tester"
    assert report["current_revision"] == 0
    assert report["plan"]["new_revision"] == 1
    # 5 catalog files + generated SKILL.md
    assert report["plan"]["file_count"] == 6
    assert report["plan"]["templates"] == 2 and report["plan"]["demos"] == 2
    # registry post-checks ran (dry run) but no revision was published
    assert report["validation"]["file_count"] == 6
    with SkillRegistry(sync) as registry:
        assert registry.list()["count"] == 0


def test_import_apply_publishes_immutable_revision(tmp_path):
    module = load_module()
    gallery = make_gallery(tmp_path / "gallery", big_demo=True)
    sync = tmp_path / "sync"
    report = module.run_import(
        gallery_root=gallery, sync_root=sync, agent="agent-a", apply=True
    )
    assert report["applied"] is True
    assert report["result"]["revision"] == 1
    with SkillRegistry(sync, limits=BUNDLE_LIMITS) as registry:
        listing = registry.list()
        assert listing["count"] == 1
        row = listing["skills"][0]
        assert row["skill_id"] == "viz-templates"
        assert row["kind"] == "owned"
        assert row["source"] == "private:viz-skills"
        assert row["current_revision"] == 1
        # the >1 MB demo proves the bundle-scoped limits admitted content the
        # stock defaults (1 MB per file, 10 MB per revision) would reject
        detail = registry.detail("viz-templates")
        paths = {f["path"] for f in detail["files"]}
        assert "catalog.yaml" in paths
        assert "SKILL.md" in paths
        assert "templates/tpl_0.R" in paths and "demo_fig/tpl_0_demo.png" in paths
        skill_md = base64.b64decode(
            registry.file("viz-templates", "SKILL.md")["content_base64"]
        ).decode("utf-8")
        flat = " ".join(skill_md.split())  # generated prose is line-wrapped
        assert "name: viz-templates" in skill_md
        assert "private:viz-skills" in skill_md
        assert "the originals are the private gallery files" in flat
        assert "no other origin is claimed" in flat
        # immutable revision: read-only, non-executable files on disk
        rev_dir = registry.files_root / "viz-templates" / "r1"
        for path in rev_dir.rglob("*"):
            if path.is_file():
                mode = stat.S_IMODE(path.stat().st_mode)
                assert mode == 0o444
                assert not (mode & 0o111)


def test_import_is_idempotent(tmp_path):
    module = load_module()
    gallery = make_gallery(tmp_path / "gallery")
    sync = tmp_path / "sync"
    first = module.run_import(gallery_root=gallery, sync_root=sync, agent="a", apply=True)
    assert first["applied"] is True and first["result"]["revision"] == 1
    second = module.run_import(gallery_root=gallery, sync_root=sync, agent="a", apply=True)
    assert second["applied"] is False
    assert second["up_to_date"] is True
    assert second["current_revision"] == 1
    with SkillRegistry(sync) as registry:
        assert registry.list()["skills"][0]["current_revision"] == 1


def test_import_never_touches_the_gallery_root(tmp_path):
    module = load_module()
    gallery = make_gallery(tmp_path / "gallery")
    before = snapshot(gallery)
    module.run_import(gallery_root=gallery, sync_root=tmp_path / "sync", agent="a", apply=True)
    assert snapshot(gallery) == before


def test_import_skips_symlinks_and_non_layout_entries(tmp_path):
    module = load_module()
    gallery = make_gallery(tmp_path / "gallery")
    outside = tmp_path / "outside" / "secret.txt"
    outside.parent.mkdir()
    outside.write_text("private host content", encoding="utf-8")
    (gallery / "templates" / "leak.R").symlink_to(outside)
    (gallery / "templates" / "nested").mkdir()
    (gallery / "templates" / "nested" / "deep.R").write_text("x", encoding="utf-8")
    (gallery / "templates" / "data.csv").write_text("x", encoding="utf-8")
    (gallery / "templates" / ".hidden.R").write_text("x", encoding="utf-8")
    report = module.run_import(
        gallery_root=gallery, sync_root=tmp_path / "sync", agent="a", apply=True
    )
    skipped = {entry["path"]: entry["reason"] for entry in report["plan"]["skipped"]}
    assert "templates/leak.R" in skipped  # symlink never followed
    assert "templates/nested/" in skipped
    assert "templates/data.csv" in skipped
    assert "templates/.hidden.R" in skipped
    with SkillRegistry(tmp_path / "sync", limits=BUNDLE_LIMITS) as registry:
        paths = {f["path"] for f in registry.detail("viz-templates")["files"]}
    assert not any("leak" in p for p in paths)
    assert outside.read_text() == "private host content"


def test_import_conflict_is_reported_not_overwritten(tmp_path, monkeypatch):
    module = load_module()
    gallery = make_gallery(tmp_path / "gallery")
    sync = tmp_path / "sync"
    module.run_import(gallery_root=gallery, sync_root=sync, agent="a", apply=True)
    # simulate a concurrent registry advance: the bridge sees a stale base
    monkeypatch.setattr(module, "_current_revision", lambda registry: 0)
    (gallery / "templates" / "tpl_0.R").write_text("changed", encoding="utf-8")
    with pytest.raises(module.BridgeError, match="conflict"):
        module.run_import(gallery_root=gallery, sync_root=sync, agent="a", apply=True)
    with SkillRegistry(sync) as registry:
        assert registry.list()["skills"][0]["current_revision"] == 1


@pytest.mark.skipif(not _real_catalog_present(), reason="real catalog not present")
def test_import_real_catalog_dryrun_measures_and_validates(tmp_path):
    """Read-only dry run against the real production catalog (scratch registry)."""
    module = load_module()
    sync = tmp_path / "sync"
    report = module.run_import(
        gallery_root=REAL_GALLERY, sync_root=sync, agent="probe", apply=False
    )
    plan = report["plan"]
    # measured reality: ~117 catalog files + SKILL.md, ~15.9 MB, largest demo ~1.9 MB
    assert plan["file_count"] >= 110
    assert 14_000_000 <= plan["total_bytes"] <= 20_000_000
    assert plan["largest_file"]["size"] > 1_000_000  # exceeds default per-file limit
    assert plan["templates"] >= 50 and plan["demos"] >= 50
    assert report["validation"]["file_count"] == plan["file_count"]
    with SkillRegistry(sync) as registry:
        assert registry.list()["count"] == 0  # dry run published nothing
    assert snapshot(REAL_GALLERY)  # (read-only sanity) catalog still fully present

    # the stock registry limits genuinely reject this bundle -> the explicit
    # bundle limits are necessary, not decorative
    files, _ = module.collect_bundle(REAL_GALLERY)
    files["SKILL.md"] = module.build_skill_md(module._bundle_stats(files)).encode("utf-8")
    encoded = {p: base64.b64encode(d).decode("ascii") for p, d in files.items()}
    with SkillRegistry(sync) as registry:
        with pytest.raises(SkillValidationError):
            registry.validate(files=encoded, kind="owned", source="private:viz-skills")


def test_bundle_limits_are_instance_scoped_not_global(tmp_path):
    """The bridge raises limits only on its own registry instance."""
    module = load_module()
    gallery = make_gallery(tmp_path / "gallery", big_demo=True)
    sync = tmp_path / "sync"
    module.run_import(gallery_root=gallery, sync_root=sync, agent="a", apply=True)
    with SkillRegistry(sync) as plain:
        # a fresh default instance over the SAME store keeps stock policy
        assert plain.limits["max_files"] == DEFAULT_LIMITS["max_files"]
        assert plain.limits["max_file_bytes"] == DEFAULT_LIMITS["max_file_bytes"]
        assert plain.limits["max_total_bytes"] == DEFAULT_LIMITS["max_total_bytes"]
        # the published bundle is still fully readable through it
        detail = plain.detail("viz-templates")
        assert detail["current_revision"] == 1
        assert detail["kind"] == "owned"


# ---------------------------------------------------------------------------
# export-to-gallery
# ---------------------------------------------------------------------------


def test_export_plan_only_writes_nothing(tmp_path):
    module = load_module()
    gallery = make_gallery(tmp_path / "gallery")
    sync = tmp_path / "sync"
    module.run_import(gallery_root=gallery, sync_root=sync, agent="a", apply=True)
    target = make_gallery(tmp_path / "target", templates=0, demos=0)
    (target / "sentinel.txt").write_text("keep", encoding="utf-8")
    before = snapshot(target)
    report = module.run_export(gallery_root=target, sync_root=sync, agent="a", apply=False)
    assert report["applied"] is False
    assert report["revision"] == 1
    assert report["deleted"] == []
    assert snapshot(target) == before  # plan only: zero writes


def test_export_apply_deploys_every_file_with_catalog_last(tmp_path):
    module = load_module()
    gallery = make_gallery(tmp_path / "gallery")
    sync = tmp_path / "sync"
    module.run_import(gallery_root=gallery, sync_root=sync, agent="a", apply=True)

    target = tmp_path / "target"
    target.mkdir()
    order: list[str] = []

    def recording_write(target_path: Path, data: bytes) -> None:
        order.append(target_path.relative_to(target).as_posix())
        module._atomic_write(target_path, data)

    report = module.run_export(
        gallery_root=target, sync_root=sync, agent="a", apply=True,
        atomic_write=recording_write,
    )
    assert report["applied"] is True
    assert report["deleted"] == []
    # individual files first (sorted), catalog.yaml strictly LAST
    assert order[-1] == "catalog.yaml"
    assert order[:-1] == sorted(p for p in order if p != "catalog.yaml")
    assert report["plan"]["deploy_order"] == order
    assert report["verified"]["catalog_deployed_last"] is True
    # SKILL.md never reaches the gallery root
    assert not (target / "SKILL.md").exists()
    # deployed content matches the source catalog byte for byte
    for rel, expected in snapshot(gallery).items():
        assert (target / rel).read_bytes() == expected[0]
        assert stat.S_IMODE((target / rel).stat().st_mode) == 0o644


def test_export_never_deletes_files_missing_from_the_revision(tmp_path):
    module = load_module()
    gallery = make_gallery(tmp_path / "gallery")
    sync = tmp_path / "sync"
    module.run_import(gallery_root=gallery, sync_root=sync, agent="a", apply=True)
    target = make_gallery(tmp_path / "target")
    # extra content the revision does not know about
    (target / "extra_keep.txt").write_text("keep me", encoding="utf-8")
    (target / "submitted_figures").mkdir()
    (target / "submitted_figures" / "s.png").write_bytes(b"png")
    (target / "templates" / "legacy.R").write_text("old", encoding="utf-8")
    before_extra = {
        "extra_keep.txt": (target / "extra_keep.txt").read_bytes(),
        "submitted_figures/s.png": (target / "submitted_figures" / "s.png").read_bytes(),
        "templates/legacy.R": (target / "templates" / "legacy.R").read_bytes(),
    }
    report = module.run_export(gallery_root=target, sync_root=sync, agent="a", apply=True)
    assert report["applied"] is True
    assert report["deleted"] == []
    assert (target / "extra_keep.txt").read_bytes() == before_extra["extra_keep.txt"]
    assert (target / "submitted_figures" / "s.png").read_bytes() == before_extra["submitted_figures/s.png"]
    assert (target / "templates" / "legacy.R").read_bytes() == before_extra["templates/legacy.R"]


def test_export_whitelist_excludes_non_layout_revision_files(tmp_path):
    """A revision carrying foreign files deploys only the catalog whitelist."""
    module = load_module()
    sync = tmp_path / "sync"
    skill_md = module.build_skill_md(
        {"file_count": 3, "total_bytes": 100, "templates": 1, "demos": 0,
         "template_exts": {".R"}, "largest_file": {"path": "catalog.yaml", "size": 50}}
    ).encode("utf-8")
    files = {
        "SKILL.md": base64.b64encode(skill_md).decode(),
        "catalog.yaml": base64.b64encode(b"schema_version: 3\n").decode(),
        "templates/a.R": base64.b64encode(b"plot(1)\n").decode(),
        "notes.md": base64.b64encode(b"private notes\n").decode(),
        "assets/extra.bin": base64.b64encode(b"\x00\x01").decode(),
    }
    with SkillRegistry(sync, limits=BUNDLE_LIMITS) as registry:
        registry.publish(
            files=files, kind="owned", agent="direct", base_revision=0,
            source="private:viz-skills", name="viz-templates",
        )
    target = tmp_path / "target"
    target.mkdir()
    report = module.run_export(gallery_root=target, sync_root=sync, agent="a", apply=True)
    skipped = {entry["path"] for entry in report["plan"]["skipped"]}
    assert skipped == {"SKILL.md", "notes.md", "assets/extra.bin"}
    assert sorted(report["deployed"]) == ["catalog.yaml", "templates/a.R"]
    assert not (target / "notes.md").exists()
    assert not (target / "assets").exists()
    assert not (target / "SKILL.md").exists()


def test_export_path_safety_whitelist_and_traversal():
    module = load_module()
    ok = ["catalog.yaml", "templates/a.R", "templates/a.py", "demo_fig/b.png"]
    evil = [
        "../evil.txt", "templates/../../evil.png", "/etc/passwd", "~/root/x",
        "templates/..", "templates/", "", "templates/.env",
        "templates/sub/deep.R", "notes.md", "templates/a.csv",
        "demo_fig/c.svg", "templates/token.json", "C:\\x", "a\\b",
        "demo_fig/../x.png", "templates/a.R/", ".env",
    ]
    for path in ok:
        assert module.is_exportable_path(path), path
    for path in evil:
        assert not module.is_exportable_path(path), path

    forged = [{"path": p, "size": 1, "sha256": "0" * 64} for p in ok + evil]
    plan = module.build_deploy_plan(forged)
    deployed = [e["path"] for e in plan["deploy_order"]]
    assert set(deployed) == {"catalog.yaml", "templates/a.R", "templates/a.py", "demo_fig/b.png"}
    assert deployed[-1] == "catalog.yaml"  # catalog last, always
    skipped = {e["path"] for e in plan["skipped"]}
    assert "../evil.txt" in skipped and "templates/sub/deep.R" in skipped


def test_export_refuses_symlinked_path_component(tmp_path):
    module = load_module()
    gallery = make_gallery(tmp_path / "gallery", templates=1, demos=0)
    sync = tmp_path / "sync"
    module.run_import(gallery_root=gallery, sync_root=sync, agent="a", apply=True)

    target = tmp_path / "target"
    target.mkdir()
    victim_dir = tmp_path / "outside_dir"
    victim_dir.mkdir()
    (victim_dir / "a.R").write_text("victim", encoding="utf-8")
    (target / "demo_fig").mkdir()
    (target / "demo_fig" / "tpl_0_demo.png").write_bytes(b"old")
    (target / "templates").symlink_to(victim_dir)  # booby-trapped component

    with pytest.raises(module.BridgeError, match="symlink"):
        module.run_export(gallery_root=target, sync_root=sync, agent="a", apply=True)
    # nothing was written through the symlink
    assert (victim_dir / "a.R").read_text() == "victim"
    assert (target / "demo_fig" / "tpl_0_demo.png").read_bytes() == b"old"
    assert not (target / "catalog.yaml").exists()


def test_export_pins_explicit_revision_and_missing_skill_errors(tmp_path):
    module = load_module()
    gallery = make_gallery(tmp_path / "gallery")
    sync = tmp_path / "sync"
    module.run_import(gallery_root=gallery, sync_root=sync, agent="a", apply=True)
    # advance to r2 with changed template content
    (gallery / "templates" / "tpl_0.R").write_text("plot(2)\n", encoding="utf-8")
    module.run_import(gallery_root=gallery, sync_root=sync, agent="a", apply=True)

    pinned = tmp_path / "pinned"
    pinned.mkdir()
    report = module.run_export(
        gallery_root=pinned, sync_root=sync, agent="a", apply=True, revision=1
    )
    assert report["revision"] == 1 and report["current_revision"] == 2
    assert (pinned / "templates" / "tpl_0.R").read_text() == "# generic template 0\nplot(x, y)\n"

    latest = tmp_path / "latest"
    latest.mkdir()
    report = module.run_export(gallery_root=latest, sync_root=sync, agent="a", apply=True)
    assert (latest / "templates" / "tpl_0.R").read_text() == "plot(2)\n"

    # missing skill -> clean CLI failure, exit code 1, JSON error report
    code, err = run_cli(
        tmp_path,
        "--gallery-root", str(gallery),
        "--sync-root", str(tmp_path / "empty-sync"),
        "export-to-gallery",
        "--apply",
    )
    assert code == 1
    assert err["ok"] is False
    assert "not registered" in err["error"]


def test_export_verified_hash_mismatch_aborts_before_catalog(tmp_path, monkeypatch):
    module = load_module()
    gallery = make_gallery(tmp_path / "gallery")
    sync = tmp_path / "sync"
    module.run_import(gallery_root=gallery, sync_root=sync, agent="a", apply=True)
    target = tmp_path / "target"
    target.mkdir()

    def corrupting_write(target_path: Path, data: bytes) -> None:
        module._atomic_write(target_path, b"corrupted bytes")

    with pytest.raises(module.BridgeError, match="does not match recorded hash"):
        module.run_export(
            gallery_root=target, sync_root=sync, agent="a", apply=True,
            atomic_write=corrupting_write,
        )
    # catalog.yaml is deployed last, so a mid-run failure never flips it live
    assert not (target / "catalog.yaml").exists()


# ---------------------------------------------------------------------------
# generic nav link: skills page -> gallery (no existing file edits)
# ---------------------------------------------------------------------------


def test_skills_page_links_gallery_via_generic_nav():
    """The skills page renders through the shared shell whose generic
    utilities nav already links /gallery — the required link exists with
    zero edits to any existing file."""
    html = shell("技能库 – Brain", "<div>skills list</div>", active="skills")
    assert 'href="/gallery"' in html
    assert "图表模板" in html
