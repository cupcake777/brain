"""Tests for the private Skills asset registry (hermes/skill_registry.py).

New-module-only work: these tests never touch app.py/event_store/workspace
and never write into the repository tree — all stores live under tmp_path
acting as sync_root.
"""
from __future__ import annotations

import base64
import json
import stat
from pathlib import Path

import pytest

from hermes.skill_registry import (
    DEFAULT_LIMITS,
    HTTP_STATUS,
    LIMIT_CEILINGS,
    SKILL_REGISTRY_LIMITS_ENV,
    SkillIntegrityError,
    SkillNotFound,
    SkillRegistry,
    SkillRevisionConflict,
    SkillValidationError,
    limits_from_env,
)

REPO = Path(__file__).resolve().parents[1]


def b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def skill_md(name: str = "demo-skill", description: str = "Demo skill for registry tests.") -> str:
    return (
        f"---\nname: {name}\ndescription: {description}\n---\n\n"
        "# Demo\n\nSee the [protocol](references/protocol.md) and `scripts/run.py`.\n"
    )


def valid_files(name: str = "demo-skill") -> dict[str, str]:
    return {
        "SKILL.md": b64(skill_md(name)),
        "references/protocol.md": b64("# Protocol\n\nSteps and caveats.\n"),
        "scripts/run.py": b64("print('demo')\n"),
    }


@pytest.fixture
def registry(tmp_path):
    reg = SkillRegistry(tmp_path)
    yield reg
    reg.close()


def publish_v1(reg, *, name="demo-skill", agent="operator", kind="owned", source=""):
    return reg.publish(
        files=valid_files(name), kind=kind, agent=agent,
        base_revision=0, source=source,
    )


# --- publish + auto-publish -------------------------------------------------


def test_publish_new_skill_auto_publishes_revision_1(registry, tmp_path):
    result = registry.publish(
        files=valid_files(), kind="owned", agent="operator", base_revision=0
    )
    assert result["status"] == "published"
    assert result["revision"] == 1
    assert result["base_revision"] == 0
    assert result["file_count"] == 3
    assert result["skill_id"] == "demo-skill"
    # private store lives under sync_root, not in the repo
    store = tmp_path / "skill_registry"
    assert (store / "skills.sqlite3").is_file()
    skill_file = store / "files" / "demo-skill" / "r1" / "SKILL.md"
    assert skill_file.is_file()
    assert REPO not in skill_file.resolve().parents or store.resolve().is_relative_to(tmp_path)


def test_publish_is_idempotent_per_content_but_chains_revisions(registry):
    publish_v1(registry)
    result = registry.publish(
        files=valid_files(), kind="owned", agent="operator", base_revision=1
    )
    assert result["revision"] == 2
    diff = registry.diff("demo-skill", from_revision=1, to_revision=2)
    assert diff["summary"] == {"added": 0, "removed": 0, "modified": 0, "unchanged": 3}


def test_validate_previews_publish_without_writing(registry, tmp_path):
    summary = registry.validate(files=valid_files(), kind="owned")
    assert summary["skill_id"] == "demo-skill"
    assert summary["file_count"] == 3
    # nothing was stored
    assert not (tmp_path / "skill_registry" / "files" / "demo-skill").exists()
    listing = registry.list()
    assert listing["count"] == 0


# --- frontmatter validation --------------------------------------------------


def test_skill_md_required_at_root(registry):
    files = valid_files()
    del files["SKILL.md"]
    with pytest.raises(SkillValidationError, match="SKILL.md is required"):
        registry.publish(files=files, kind="owned", agent="a", base_revision=0)


@pytest.mark.parametrize("frontmatter", [
    "no frontmatter here\n",
    "---\ndescription: missing name\n---\n",
    "---\nname: demo-skill\n---\n",
    "---\nname: -demo-skill\ndescription: leading dash\n---\n",
    "---\nname: demo_skill\ndescription: underscores not allowed\n---\n",
    "---\nname: a\ndescription: ok\nunterminated: true\n",
])
def test_invalid_frontmatter_rejected(registry, frontmatter):
    files = {"SKILL.md": b64(frontmatter)}
    with pytest.raises(SkillValidationError):
        registry.publish(files=files, kind="owned", agent="a", base_revision=0)


def test_explicit_name_must_match_frontmatter(registry):
    with pytest.raises(SkillValidationError, match="does not match"):
        registry.publish(
            files=valid_files(), kind="owned", agent="a", base_revision=0,
            name="other-name",
        )


def test_uppercase_skill_name_published_verbatim(registry):
    # "de-AI-writing" is a real skill id: ASCII uppercase is allowed and the
    # id is kept verbatim (never lowercased), so case-sensitive lookups do
    # not silently collide or rename the skill.
    files = valid_files(name="de-AI-writing")
    result = registry.publish(files=files, kind="owned", agent="a", base_revision=0)
    assert result["skill_id"] == "de-AI-writing"
    assert registry.detail("de-AI-writing")["skill_id"] == "de-AI-writing"
    with pytest.raises(SkillNotFound):
        registry.detail("de-ai-writing")


def test_long_description_rejected(registry):
    files = {"SKILL.md": b64(skill_md(description="x" * 2000))}
    with pytest.raises(SkillValidationError, match="description"):
        registry.publish(files=files, kind="owned", agent="a", base_revision=0)


# --- local reference validation ----------------------------------------------


def test_missing_markdown_link_reference_rejected(registry):
    files = valid_files()
    files["SKILL.md"] = b64(
        skill_md().replace("(references/protocol.md)", "(references/missing.md)")
    )
    with pytest.raises(SkillValidationError, match="references/missing.md"):
        registry.publish(files=files, kind="owned", agent="a", base_revision=0)


def test_inline_code_mentions_are_illustrative_not_references(registry):
    # Backtick spans describe usage, templates living in a separate bundle,
    # cross-package files and commands; production SKILL.md files legitimately
    # mention unbundled paths, so inline code must never block publication.
    # Strict missing-reference validation lives in the real Markdown link
    # channel (test_missing_markdown_link_reference_rejected above).
    text = skill_md() + (
        "\nRun `scripts/launcher.py` first.\n"
        "Source `templates/base_plot.R` at the top.\n"
        "Run with `Rscript templates/volcano.R` then `python3 templates/volcano.py`.\n"
        "Create `templates/{name}.R` (preferred) or `templates/{name}.py`.\n"
        "See `references/private` and scripts/services for optional notes.\n"
    )
    files = {k: v for k, v in valid_files().items() if k != "SKILL.md"}
    files["SKILL.md"] = b64(text)
    result = registry.publish(files=files, kind="owned", agent="a", base_revision=0)
    assert result["revision"] == 1


def test_fenced_code_block_examples_do_not_block(registry):
    # Stock skill-authoring text shows generic commands inside fenced code
    # blocks (scripts/run_tests.sh); those are illustrative examples, not
    # required references.
    text = skill_md() + (
        "\nRun the gateway tests:\n\n"
        "```bash\nscripts/run_tests.sh tests/gateway/\n```\n\n"
        "```text\ntemplates/xxx.py   # generated example\n```\n"
    )
    files = {k: v for k, v in valid_files().items() if k != "SKILL.md"}
    files["SKILL.md"] = b64(text)
    assert registry.publish(files=files, kind="owned", agent="a", base_revision=0)["revision"] == 1


def test_url_placeholder_link_targets_are_ignored(registry):
    # [Title](URL) lines come from reporting templates, not real links;
    # remote links and anchors are not local references either.
    text = skill_md() + (
        "\n1. [Title](URL) — one-line finding\n"
        "2. [Docs](https://example.com/a) and [section](#demo)\n"
    )
    files = {k: v for k, v in valid_files().items() if k != "SKILL.md"}
    files["SKILL.md"] = b64(text)
    assert registry.publish(files=files, kind="owned", agent="a", base_revision=0)["revision"] == 1


def test_markdown_link_example_inside_code_span_is_illustrative(registry):
    # A *shown* link (teaching the link format) sits inside an inline code
    # span, so it is not a real reference to references/topic.md.
    text = skill_md() + "\nTemplate: `[topic](references/topic.md)` per topic.\n"
    files = {k: v for k, v in valid_files().items() if k != "SKILL.md"}
    files["SKILL.md"] = b64(text)
    assert registry.publish(files=files, kind="owned", agent="a", base_revision=0)["revision"] == 1


def test_directory_references_do_not_block(registry):
    # Directory mentions are accepted when the revision ships files under
    # them (templates/windows-bat/) and ignored otherwise
    # (references/workflows/, scripts/services): never a hard error.
    text = skill_md() + (
        "\nSee `templates/windows-bat/` and references/workflows/ for layout;\n"
        "optional scripts/services notes live in another package.\n"
    )
    files = {k: v for k, v in valid_files().items() if k != "SKILL.md"}
    files["SKILL.md"] = b64(text)
    files["templates/windows-bat/anotify.bat"] = b64("@echo off\n")
    result = registry.publish(files=files, kind="owned", agent="a", base_revision=0)
    assert result["revision"] == 1
    assert result["file_count"] == 4


def test_prose_mentions_with_terminal_punctuation_do_not_block(registry):
    # Bare prose mentions (sentence structure absorbs trailing periods) are
    # text describing other packages, not references into this revision.
    text = skill_md() + (
        "\nload references/latex-layout.md directly. The other package ships\n"
        "scripts/brain.py, references/protocol.md and templates/proposal.json.\n"
    )
    files = {k: v for k, v in valid_files().items() if k != "SKILL.md"}
    files["SKILL.md"] = b64(text)
    assert registry.publish(files=files, kind="owned", agent="a", base_revision=0)["revision"] == 1


def test_urls_and_anchors_are_not_local_references(registry):
    text = (
        skill_md()
        + "\nSee [docs](https://example.com/a) and [section](#demo) "
        "and [mail](mailto:x@example.com).\n"
    )
    files = {"SKILL.md": b64(text), **{
        k: v for k, v in valid_files().items() if k != "SKILL.md"
    }}
    # link to existing file still validated; remote links ignored
    result = registry.publish(files=files, kind="owned", agent="a", base_revision=0)
    assert result["revision"] == 1


# --- safe relative paths ------------------------------------------------------


@pytest.mark.parametrize("bad_path", [
    "/etc/passwd",
    "C:/windows/system32/config",
    "~/escape.txt",
    "../traversal.txt",
    "references/../../escape.txt",
    "dir//double.txt",
    "dir/./dot.txt",
    ".env",
    "config/.hidden.json",
    "trailing.",
    "a\\b.txt",
    "a/b\nc.txt",
])
def test_unsafe_paths_rejected(registry, bad_path):
    files = valid_files()
    files[bad_path] = b64("x")
    with pytest.raises(SkillValidationError):
        registry.publish(files=files, kind="owned", agent="a", base_revision=0)


def test_path_depth_and_length_limits(registry, tmp_path):
    deep = SkillRegistry(tmp_path / "a", limits={"max_depth": 2})
    long_paths = SkillRegistry(tmp_path / "b", limits={"max_path_len": 25})
    try:
        files = valid_files()
        files["a/b/c/too-deep.txt"] = b64("x")
        with pytest.raises(SkillValidationError, match="nesting"):
            deep.publish(files=files, kind="owned", agent="a", base_revision=0)
        files = valid_files()
        files["references/this-filename-is-way-too-long.md"] = b64("x")
        with pytest.raises(SkillValidationError, match="exceeds"):
            long_paths.publish(files=files, kind="owned", agent="a", base_revision=0)
    finally:
        deep.close()
        long_paths.close()


# --- secret filename block -----------------------------------------------------


@pytest.mark.parametrize("secret_path", [
    "config/token.json",
    "secrets.md",
    "credentials.json",
    "id_rsa",
    "keys/api-key.txt",
    "service.pem",
    "settings.env",
    "vault.p12",
    "passwords.txt",
    "agent-token.txt",
])
def test_secret_filenames_blocked(registry, secret_path):
    files = valid_files()
    files[secret_path] = b64("x")
    with pytest.raises(SkillValidationError, match="secret"):
        registry.publish(files=files, kind="owned", agent="a", base_revision=0)


@pytest.mark.parametrize("ok_path", [
    "references/tokenize.md",
    "scripts/keyboard.py",
    "assets/diagram.png",
    "templates/proposal.json",
    "references/credential-protection.md",
    "references/key-metrics.md",
])
def test_benign_filenames_allowed(registry, ok_path):
    files = valid_files()
    files[ok_path] = b64("x")
    result = registry.publish(files=files, kind="owned", agent="a", base_revision=0)
    assert result["file_count"] == 4


# --- size limits ---------------------------------------------------------------


def test_file_size_limit(registry):
    files = valid_files()
    files["references/big.bin"] = base64.b64encode(b"x" * (DEFAULT_LIMITS["max_file_bytes"] + 1)).decode()
    with pytest.raises(SkillValidationError, match="byte limit"):
        registry.publish(files=files, kind="owned", agent="a", base_revision=0)


def test_total_size_limit(registry, tmp_path):
    reg = SkillRegistry(tmp_path, limits={"max_total_bytes": 500})
    try:
        payload = base64.b64encode(b"y" * 300).decode()
        files = {
            "SKILL.md": b64(skill_md()),
            "references/a.md": payload,
            "references/b.md": payload,
        }
        with pytest.raises(SkillValidationError, match="total"):
            reg.publish(files=files, kind="owned", agent="a", base_revision=0)
    finally:
        reg.close()


def test_file_count_limit(registry):
    files = valid_files()
    for i in range(DEFAULT_LIMITS["max_files"]):
        files[f"references/f{i}.md"] = b64("x")
    with pytest.raises(SkillValidationError, match="files"):
        registry.publish(files=files, kind="owned", agent="a", base_revision=0)


# --- configurable limits: explicit env raise + absolute ceilings ----------------


def test_limits_from_env_unset_returns_empty(monkeypatch):
    monkeypatch.delenv(SKILL_REGISTRY_LIMITS_ENV, raising=False)
    assert limits_from_env() == {}
    assert limits_from_env({SKILL_REGISTRY_LIMITS_ENV: "   "}) == {}


def test_limits_from_env_explicit_raise_applies(monkeypatch):
    wanted = dict(LIMIT_CEILINGS)  # the production gallery-bundle scope
    monkeypatch.setenv(SKILL_REGISTRY_LIMITS_ENV, json.dumps(wanted))
    assert limits_from_env() == wanted


def test_limits_from_env_partial_raise_only_touches_listed_keys(monkeypatch):
    monkeypatch.setenv(SKILL_REGISTRY_LIMITS_ENV, json.dumps({"max_total_bytes": 5_000}))
    assert limits_from_env() == {"max_total_bytes": 5_000}


def test_limits_from_env_clamps_to_ceilings(monkeypatch):
    greedy = {"max_files": 5000, "max_file_bytes": 2**30, "max_total_bytes": 2**30}
    monkeypatch.setenv(SKILL_REGISTRY_LIMITS_ENV, json.dumps(greedy))
    assert limits_from_env() == dict(LIMIT_CEILINGS)


@pytest.mark.parametrize(
    "raw",
    [
        "not json",
        "[]",
        '"1000"',
        '{"max_path_len": 500}',        # only the three size/count keys are env-raisable
        '{"max_files": "many"}',
        '{"max_files": 0}',
        '{"max_files": -5}',
        '{"max_files": true}',
        '{"max_total_bytes": 1048576.5}',
    ],
)
def test_limits_from_env_rejects_garbage(monkeypatch, raw):
    monkeypatch.setenv(SKILL_REGISTRY_LIMITS_ENV, raw)
    with pytest.raises(ValueError):
        limits_from_env()


def test_registry_constructor_clamps_above_ceilings(tmp_path):
    reg = SkillRegistry(
        tmp_path / "a",
        limits={"max_files": 5000, "max_file_bytes": 2**30, "max_total_bytes": 2**30},
    )
    try:
        for key, ceiling in LIMIT_CEILINGS.items():
            assert reg.limits[key] == ceiling
    finally:
        reg.close()


def test_registry_constructor_keeps_bridge_scope_and_tightening(tmp_path):
    # The gallery bridge passes exactly the ceilings; nothing changes, and
    # non-env-raisable keys and tightening stays untouched.
    reg = SkillRegistry(tmp_path / "b", limits=dict(LIMIT_CEILINGS))
    try:
        for key, ceiling in LIMIT_CEILINGS.items():
            assert reg.limits[key] == ceiling
        assert reg.limits["max_diff_lines"] == DEFAULT_LIMITS["max_diff_lines"]
    finally:
        reg.close()
    tight = SkillRegistry(tmp_path / "c", limits={"max_total_bytes": 500})
    try:
        assert tight.limits["max_total_bytes"] == 500
        assert tight.limits["max_files"] == DEFAULT_LIMITS["max_files"]
    finally:
        tight.close()


def test_invalid_base64_rejected(registry):
    files = valid_files()
    files["references/bad.md"] = "not!!valid@@base64=="
    with pytest.raises(SkillValidationError, match="base64"):
        registry.publish(files=files, kind="owned", agent="a", base_revision=0)


def test_empty_or_malformed_files_dict(registry):
    with pytest.raises(SkillValidationError):
        registry.publish(files={}, kind="owned", agent="a", base_revision=0)
    with pytest.raises(SkillValidationError):
        registry.publish(files=None, kind="owned", agent="a", base_revision=0)
    files = valid_files()
    files["references/bin.md"] = 12345  # not a base64 string
    with pytest.raises(SkillValidationError):
        registry.publish(files=files, kind="owned", agent="a", base_revision=0)


# --- optimistic concurrency ------------------------------------------------------


def test_stale_base_revision_conflict(registry):
    publish_v1(registry)
    with pytest.raises(SkillRevisionConflict) as excinfo:
        registry.publish(
            files=valid_files(), kind="owned", agent="operator", base_revision=0
        )
    assert excinfo.value.current_revision == 1
    assert registry.detail("demo-skill")["current_revision"] == 1


def test_base_revision_must_match_on_update(registry):
    publish_v1(registry)
    result = registry.publish(
        files=valid_files(), kind="owned", agent="operator", base_revision=1
    )
    assert result["revision"] == 2
    with pytest.raises(SkillRevisionConflict):
        registry.publish(
            files=valid_files(), kind="owned", agent="operator", base_revision=1
        )


def test_conflict_across_two_registry_connections(tmp_path):
    a = SkillRegistry(tmp_path)
    b = SkillRegistry(tmp_path)
    try:
        a.publish(files=valid_files(), kind="owned", agent="a", base_revision=0)
        with pytest.raises(SkillRevisionConflict):
            b.publish(files=valid_files(), kind="owned", agent="b", base_revision=0)
        result = b.publish(
            files=valid_files(), kind="owned", agent="b", base_revision=1
        )
        assert result["revision"] == 2
    finally:
        a.close()
        b.close()


def test_invalid_base_revision_type(registry):
    with pytest.raises(SkillValidationError):
        registry.publish(files=valid_files(), kind="owned", agent="a", base_revision=-1)
    with pytest.raises(SkillValidationError):
        registry.publish(files=valid_files(), kind="owned", agent="a", base_revision="0")


# --- failed validation keeps previous revision ------------------------------------


def test_failed_validation_keeps_previous_revision(registry, tmp_path):
    publish_v1(registry)
    files = valid_files()
    files["SKILL.md"] = b64("no frontmatter at all\n")
    with pytest.raises(SkillValidationError):
        registry.publish(files=files, kind="owned", agent="operator", base_revision=1)
    detail = registry.detail("demo-skill")
    assert detail["current_revision"] == 1
    content = registry.file("demo-skill", "SKILL.md")
    assert base64.b64decode(content["content_base64"]).decode() == skill_md()
    # no temp or r2 leftovers on disk
    skill_dir = tmp_path / "skill_registry" / "files" / "demo-skill"
    assert sorted(p.name for p in skill_dir.iterdir()) == ["r1"]


def test_failed_publish_on_conflict_leaves_disk_untouched(registry, tmp_path):
    publish_v1(registry)
    with pytest.raises(SkillRevisionConflict):
        registry.publish(files=valid_files(), kind="owned", agent="a", base_revision=5)
    skill_dir = tmp_path / "skill_registry" / "files" / "demo-skill"
    assert sorted(p.name for p in skill_dir.iterdir()) == ["r1"]


# --- immutable revisions + integrity ----------------------------------------------


def test_revision_files_are_readonly_and_not_executable(registry, tmp_path):
    publish_v1(registry)
    for path in (tmp_path / "skill_registry" / "files" / "demo-skill" / "r1").rglob("*"):
        if path.is_file():
            mode = stat.S_IMODE(path.stat().st_mode)
            assert mode == 0o444, f"{path} mode {oct(mode)}"


def test_tampered_file_detected(registry, tmp_path):
    publish_v1(registry)
    target = tmp_path / "skill_registry" / "files" / "demo-skill" / "r1" / "references" / "protocol.md"
    target.chmod(0o644)
    target.write_bytes(b"tampered")
    with pytest.raises(SkillIntegrityError):
        registry.file("demo-skill", "references/protocol.md")


def test_missing_stored_file_detected(registry, tmp_path):
    publish_v1(registry)
    target = tmp_path / "skill_registry" / "files" / "demo-skill" / "r1" / "scripts" / "run.py"
    target.unlink()
    with pytest.raises(SkillIntegrityError):
        registry.file("demo-skill", "scripts/run.py")


def test_published_revision_never_rewritten(registry, tmp_path):
    publish_v1(registry)
    files = valid_files()
    files["references/protocol.md"] = b64("# Protocol v2\n\nChanged.\n")
    registry.publish(files=files, kind="owned", agent="operator", base_revision=1)
    old = registry.file("demo-skill", "references/protocol.md", revision=1)
    new = registry.file("demo-skill", "references/protocol.md", revision=2)
    assert base64.b64decode(old["content_base64"]) != base64.b64decode(new["content_base64"])
    assert old["sha256"] != new["sha256"]
    assert (tmp_path / "skill_registry" / "files" / "demo-skill" / "r1" / "references" / "protocol.md").is_file()


# --- list / detail -----------------------------------------------------------------


def test_list_and_detail_shape(registry):
    publish_v1(registry, kind="external", source="https://example.com/skill")
    listing = registry.list()
    assert listing["count"] == 1
    entry = listing["skills"][0]
    assert entry["skill_id"] == "demo-skill"
    assert entry["kind"] == "external"
    assert entry["source"] == "https://example.com/skill"
    assert entry["status"] == "active"
    assert entry["current_revision"] == 1
    assert entry["file_count"] == 3
    assert entry["usage"] == {"read": 0, "execute": 0}

    detail = registry.detail("demo-skill")
    assert detail["revision"] == 1
    assert {f["path"] for f in detail["files"]} == {
        "SKILL.md", "references/protocol.md", "scripts/run.py"
    }
    assert len(detail["revisions"]) == 1
    assert detail["revisions"][0]["agent"] == "operator"
    assert detail["installations"] == []


def test_list_filters_by_kind(registry):
    publish_v1(registry, kind="owned")
    registry.publish(
        files=valid_files("other-skill"), kind="external", agent="a",
        base_revision=0, source="upstream",
    )
    assert registry.list(kind="owned")["count"] == 1
    assert registry.list(kind="external")["count"] == 1
    assert registry.list()["count"] == 2
    with pytest.raises(SkillValidationError):
        registry.list(kind="bogus")


def test_detail_unknown_skill_and_revision(registry):
    publish_v1(registry)
    with pytest.raises(SkillNotFound):
        registry.detail("nope-skill")
    with pytest.raises(SkillNotFound):
        registry.detail("demo-skill", revision=9)
    with pytest.raises(SkillValidationError):
        registry.detail("demo-skill", revision=0)


def test_detail_reports_manual_and_agent_publishers(registry):
    publish_v1(registry, agent="manual:owner")
    registry.publish(files=valid_files(), kind="owned", agent="codex", base_revision=1)
    detail = registry.detail("demo-skill")
    agents = {r["agent"] for r in detail["revisions"]}
    assert agents == {"manual:owner", "codex"}


# --- file retrieval ------------------------------------------------------------------


def test_file_retrieval_roundtrip(registry):
    publish_v1(registry)
    result = registry.file("demo-skill", "scripts/run.py")
    assert base64.b64decode(result["content_base64"]).decode() == "print('demo')\n"
    assert result["revision"] == 1
    assert result["size"] == len(b"print('demo')\n")
    assert len(result["sha256"]) == 64
    with pytest.raises(SkillNotFound):
        registry.file("demo-skill", "references/absent.md")


def test_file_retrieval_old_revision(registry):
    publish_v1(registry)
    files = valid_files()
    files["scripts/run.py"] = b64("print('v2')\n")
    registry.publish(files=files, kind="owned", agent="a", base_revision=1)
    assert base64.b64decode(
        registry.file("demo-skill", "scripts/run.py", revision=1)["content_base64"]
    ).decode() == "print('demo')\n"
    assert base64.b64decode(
        registry.file("demo-skill", "scripts/run.py", revision=2)["content_base64"]
    ).decode() == "print('v2')\n"


# --- diff ------------------------------------------------------------------------------


def test_diff_between_revisions(registry):
    publish_v1(registry)
    files = valid_files()
    # v2 drops scripts/run.py, so SKILL.md must stop referencing it too
    files["SKILL.md"] = b64(
        "---\nname: demo-skill\ndescription: Demo skill for registry tests.\n---\n\n"
        "# Demo v2\n\nSee the [protocol](references/protocol.md).\n"
    )
    files["assets/new.txt"] = b64("new\n")
    del files["scripts/run.py"]
    registry.publish(files=files, kind="owned", agent="a", base_revision=1)
    diff = registry.diff("demo-skill", from_revision=1, to_revision=2)
    assert diff["summary"] == {"added": 1, "removed": 1, "modified": 1, "unchanged": 1}
    by_path = {f["path"]: f for f in diff["files"]}
    assert by_path["assets/new.txt"]["status"] == "added"
    assert by_path["scripts/run.py"]["status"] == "removed"
    assert by_path["SKILL.md"]["status"] == "modified"
    assert "+# Demo v2" in by_path["SKILL.md"]["text_diff"]
    assert "-# Demo" in by_path["SKILL.md"]["text_diff"]
    assert "references/protocol.md" not in by_path


def test_diff_rejects_same_and_missing_revisions(registry):
    publish_v1(registry)
    with pytest.raises(SkillValidationError):
        registry.diff("demo-skill", from_revision=1, to_revision=1)
    with pytest.raises(SkillNotFound):
        registry.diff("demo-skill", from_revision=1, to_revision=5)


# --- usage: read vs execute, idempotent event ids ---------------------------------------


def test_usage_read_and_execute_idempotent(registry):
    publish_v1(registry)
    first = registry.usage(
        skill_id="demo-skill", event_id="evt-1", action="read", agent="claude"
    )
    assert first["first"] is True
    again = registry.usage(
        skill_id="demo-skill", event_id="evt-1", action="read", agent="claude"
    )
    assert again["first"] is False
    assert again["recorded_at"] == first["recorded_at"]
    registry.usage(skill_id="demo-skill", event_id="evt-2", action="execute", agent="claude")
    detail = registry.detail("demo-skill")
    assert detail["usage"]["read"] == 1
    assert detail["usage"]["execute"] == 1
    assert len(detail["usage"]["events"]) == 2
    assert {e["action"] for e in detail["usage"]["events"]} == {"read", "execute"}
    listing = registry.list()["skills"][0]
    assert listing["usage"] == {"read": 1, "execute": 1}


def test_usage_records_revision_and_validates_input(registry):
    publish_v1(registry)
    result = registry.usage(
        skill_id="demo-skill", event_id="evt-r1", action="execute", agent="codex",
        revision=1,
    )
    assert result["revision"] == 1
    with pytest.raises(SkillValidationError):
        registry.usage(skill_id="demo-skill", event_id="e", action="run", agent="codex")
    with pytest.raises(SkillValidationError):
        registry.usage(skill_id="demo-skill", event_id="", action="read", agent="codex")
    with pytest.raises(SkillNotFound):
        registry.usage(skill_id="ghost", event_id="e", action="read", agent="codex")
    with pytest.raises(SkillNotFound):
        registry.usage(skill_id="demo-skill", event_id="e", action="read", agent="codex", revision=9)


# --- installations: per-agent version/status; uninstall separate from delete ---------------


def test_installation_lifecycle_per_agent(registry):
    publish_v1(registry)
    install = registry.installation(skill_id="demo-skill", agent="claude", action="install")
    assert install["status"] == "installed"
    assert install["revision"] == 1
    registry.installation(skill_id="demo-skill", agent="codex", action="install")
    # publish v2 and upgrade only claude
    registry.publish(files=valid_files(), kind="owned", agent="a", base_revision=1)
    upgrade = registry.installation(skill_id="demo-skill", agent="claude", action="install", revision=2)
    assert upgrade["revision"] == 2
    assert upgrade["changed"] is True
    detail = registry.detail("demo-skill")
    by_agent = {i["agent"]: i for i in detail["installations"]}
    assert by_agent["claude"]["revision"] == 2
    assert by_agent["codex"]["revision"] == 1
    assert by_agent["claude"]["status"] == "installed"
    assert registry.list()["skills"][0]["active_installations"] == 2


def test_uninstall_is_separate_from_original_delete(registry):
    publish_v1(registry)
    registry.installation(skill_id="demo-skill", agent="claude", action="install")
    uninstall = registry.installation(skill_id="demo-skill", agent="claude", action="uninstall")
    assert uninstall["status"] == "uninstalled"
    assert uninstall["changed"] is True
    # idempotent uninstall
    repeat = registry.installation(skill_id="demo-skill", agent="claude", action="uninstall")
    assert repeat["changed"] is False
    # the original asset is fully intact after uninstall
    assert registry.list()["count"] == 1
    assert registry.detail("demo-skill")["current_revision"] == 1
    assert registry.file("demo-skill", "SKILL.md")["revision"] == 1


def test_uninstall_unknown_installation(registry):
    publish_v1(registry)
    with pytest.raises(SkillNotFound):
        registry.installation(skill_id="demo-skill", agent="ghost", action="uninstall")


def test_installation_validates_input(registry):
    publish_v1(registry)
    with pytest.raises(SkillValidationError):
        registry.installation(skill_id="demo-skill", agent="claude", action="deploy")
    with pytest.raises(SkillNotFound):
        registry.installation(skill_id="demo-skill", agent="claude", action="install", revision=9)
    with pytest.raises(SkillNotFound):
        registry.installation(skill_id="ghost", agent="claude", action="install")


def test_delete_requires_no_active_installations(registry):
    publish_v1(registry)
    registry.installation(skill_id="demo-skill", agent="claude", action="install")
    with pytest.raises(SkillValidationError, match="uninstall before deleting"):
        registry.delete(skill_id="demo-skill", agent="operator", base_revision=1)
    registry.installation(skill_id="demo-skill", agent="claude", action="uninstall")
    result = registry.delete(skill_id="demo-skill", agent="operator", base_revision=1)
    assert result["status"] == "deleted"
    assert result["revisions_kept"] == 1
    assert result["uninstalled_agents"] == 1


def test_delete_optimistic_and_terminal(registry):
    publish_v1(registry)
    with pytest.raises(SkillRevisionConflict):
        registry.delete(skill_id="demo-skill", agent="operator", base_revision=0)
    registry.delete(skill_id="demo-skill", agent="operator", base_revision=1)
    # deleted skills vanish from the interface
    assert registry.list()["count"] == 0
    assert registry.list(include_deleted=True)["count"] == 1
    assert registry.list(include_deleted=True)["skills"][0]["status"] == "deleted"
    with pytest.raises(SkillNotFound):
        registry.detail("demo-skill")
    with pytest.raises(SkillNotFound):
        registry.file("demo-skill", "SKILL.md")
    with pytest.raises(SkillNotFound):
        registry.usage(skill_id="demo-skill", event_id="e", action="read", agent="a")
    with pytest.raises(SkillNotFound):
        registry.installation(skill_id="demo-skill", agent="a", action="install")
    with pytest.raises(SkillNotFound):
        registry.delete(skill_id="demo-skill", agent="operator", base_revision=1)
    # publish under the deleted name is refused; revisions stay immutable on disk
    with pytest.raises(SkillValidationError, match="deleted"):
        registry.publish(files=valid_files(), kind="owned", agent="a", base_revision=0)
    assert (registry.files_root / "demo-skill" / "r1" / "SKILL.md").is_file()


# --- owned/external classification ---------------------------------------------------------


def test_external_requires_source(registry):
    with pytest.raises(SkillValidationError, match="source"):
        publish_v1(registry, kind="external", source="")
    result = publish_v1(registry, kind="external", source="https://example.com/skills/demo")
    assert result["kind"] == "external"
    assert result["source"] == "https://example.com/skills/demo"


def test_invalid_kind_rejected(registry):
    with pytest.raises(SkillValidationError, match="kind"):
        registry.publish(files=valid_files(), kind="shared", agent="a", base_revision=0)


# --- no arbitrary execution ----------------------------------------------------------------


def test_module_has_no_execution_surface():
    source = (REPO / "hermes" / "skill_registry.py").read_text()
    for banned in (
        "subprocess", "os.system", "__import__", "importlib",
        "eval(", "exec(", "os.exec", "pty.",
    ):
        assert banned not in source, f"execution primitive found: {banned}"


def test_execute_usage_event_executes_nothing(registry, tmp_path):
    publish_v1(registry)
    registry.usage(
        skill_id="demo-skill", event_id="evt-ex", action="execute", agent="claude"
    )
    # nothing became executable; content is data, never run
    for path in (tmp_path / "skill_registry" / "files").rglob("*"):
        if path.is_file():
            assert stat.S_IMODE(path.stat().st_mode) & 0o111 == 0


# --- private store location / gitignore contract ---------------------------------------------


def test_private_store_under_gitignored_sync_root(registry, tmp_path):
    publish_v1(registry)
    store_root = tmp_path / "skill_registry"
    assert (store_root / "skills.sqlite3").is_file()
    assert (store_root / "files" / "demo-skill" / "r1" / "SKILL.md").is_file()
    # deployment contract: sync_root stays unpushed (repo .gitignore)
    gitignore = (REPO / ".gitignore").read_text()
    assert "sync/" in gitignore
    assert "*.sqlite3" in gitignore


def test_registry_exposes_store_paths(tmp_path):
    reg = SkillRegistry(tmp_path)
    try:
        assert reg.db_path == tmp_path / "skill_registry" / "skills.sqlite3"
        assert reg.files_root == tmp_path / "skill_registry" / "files"
    finally:
        reg.close()


# --- HTTP boundary contract -------------------------------------------------------------------


def test_http_status_mapping_covers_all_errors():
    assert HTTP_STATUS[SkillValidationError] == 400
    assert HTTP_STATUS[SkillRevisionConflict] == 409
    assert HTTP_STATUS[SkillNotFound] == 404
    assert HTTP_STATUS[SkillIntegrityError] == 409


def test_publish_accepts_http_boundary_payload_shape(registry):
    # exactly what the parent's HTTP layer will forward: base64 dict + metadata
    payload = {
        "files": valid_files(),
        "kind": "owned",
        "source": "",
        "agent": "agent-http",
        "base_revision": 0,
        "note": "initial import",
    }
    result = registry.publish(**payload)
    assert result["skill_id"] == "demo-skill"
    assert result["revision"] == 1
    fetched = registry.file("demo-skill", "SKILL.md")
    assert base64.b64decode(fetched["content_base64"]).decode().startswith("---\nname: demo-skill")


# --- crash recovery ---------------------------------------------------------------


def test_registry_store_is_private(registry, tmp_path):
    # Skill bodies are private assets (never version-controlled): the store
    # must not leak content through group/other bits regardless of umask.
    import stat

    db = tmp_path / "skill_registry" / "skills.sqlite3"
    assert stat.S_IMODE(db.stat().st_mode) == 0o600
    for path in (tmp_path / "skill_registry", tmp_path / "skill_registry" / "files"):
        assert stat.S_IMODE(path.stat().st_mode) & 0o077 == 0
    publish_v1(registry)
    wal = tmp_path / "skill_registry" / "skills.sqlite3-wal"
    if wal.exists():
        assert stat.S_IMODE(wal.stat().st_mode) & 0o077 == 0
    assert (tmp_path / "skill_registry" / "files" / "demo-skill" / "r1").is_dir()


def test_publish_recovers_from_orphaned_revision_directory(registry, tmp_path):
    # Regression: a publish that crashed between the atomic rename and the DB
    # COMMIT left an orphaned r<N> directory on disk; the next publish of that
    # skill then failed forever with ENOTEMPTY on rename().
    publish_v1(registry)
    orphan = tmp_path / "skill_registry" / "files" / "demo-skill" / "r2"
    orphan.mkdir(parents=True)
    (orphan / "stray.tmp").write_text("junk from a crashed publish")
    files = valid_files()
    files["scripts/run.py"] = b64("print('v2')\n")
    result = registry.publish(files=files, kind="owned", agent="operator", base_revision=1)
    assert result["revision"] == 2
    content = registry.file("demo-skill", "scripts/run.py", revision=2)
    assert base64.b64decode(content["content_base64"]).decode() == "print('v2')\n"
    # the orphan's stray content is gone; the revision dir holds exactly r2
    assert sorted(p.name for p in orphan.iterdir()) == ["SKILL.md", "references", "scripts"]
