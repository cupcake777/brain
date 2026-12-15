# Skills management: generic portable sync

This document specifies the **generic, portable** skill-sync mechanism between
a Brain server and any agent host. Private content (skill bodies, usage
telemetry, installation records) lives server-side behind standard Brain
authentication; the transport, CLI, and file layout contain no
environment-specific identifiers, so the same client works for the owner's
private skills and for third-party (`external`) skills.

Tooling: [`scripts/skill_sync.py`](../scripts/skill_sync.py) — stdlib-only CLI
(no pip install, no subprocess, no shell, no git operations; it never pushes
repository content and never executes skill code).

## API contract

The client speaks the following endpoints. **These are client-side
assumptions** — the server implementation must satisfy them (or the contract
must be renegotiated and this document updated):

| Endpoint | Method | Purpose |
| --- | --- | --- |
| `/api/skills` | GET | List skills. Assumed response: `{"skills": [{"name", "kind", "latest_revision", ...}]}`. |
| `/api/skills/NAME/revisions` | POST | Create a revision. Body: `{"kind": "owned"\|"external", "source": str, "agent": str, "base_revision": str, "files": {relative/path: base64}}`. Assumed response: `{"status": "published", "revision": int, "skill_id", ...}` (2xx); a stale or empty `base_revision` on an existing skill is a 409 conflict. |
| `/api/skills/NAME` | GET | Skill detail. Assumed response: `{"name", "kind", "latest_revision", "files": [{"path", "sha256"?, "size"?}, ...]}`. Optional `?revision=R` selects a specific revision; `files` may alternatively be a mapping `path -> sha256`. `sha256` is optional but enables download integrity checking. |
| `/api/skills/NAME/files/PATH` | GET | Raw file bytes of the current (or `?revision=`) revision. PATH is the percent-encoded (per segment, `/` preserved) relative path. The client always sends `?revision=` matching the manifest's revision, so a pinned pull never mixes bytes from different revisions. |
| `/api/skills/NAME/usage` | POST | Usage event. Body: `{"event_id": str, "agent": str, "kind": "read"\|"execute"}`. |
| `/api/skills/NAME/installations` | POST | Installation record. Body: `{"agent": str, "revision": str, "status": "installed"\|"partial"}`. |

Rules shared by all endpoints:

* `NAME` must match `[A-Za-z0-9][A-Za-z0-9._-]*` (max 128 chars); the client
  rejects anything else before a request is made.
* Errors are non-2xx with a JSON body; the client surfaces them as
  `Brain HTTP <code>: <body>`.
* Server-supplied file paths must be portable relative POSIX paths. The client
  rejects absolute paths, `..`/`.` segments, backslashes, NUL bytes, and `~`
  prefixes **before downloading or writing anything**.

## Authentication and configuration

Identical to the existing Brain client conventions
(`skills/brain-loop/scripts/brain.py`, `hermes/auth.py`):

| Setting | Resolution order |
| --- | --- |
| Server URL | `BRAIN_URL` env → `~/.config/brain/url` → `http://127.0.0.1:8083`. HTTPS is required off-loopback; credentials/path/query in the URL are rejected. |
| Token | `BRAIN_TOKEN_FILE` env (explicit, fail-closed: a missing/empty file is an error, never a silent fallback) → `BRAIN_TOKEN` env → `~/.config/brain/token`. Sent as `Authorization: Bearer <token>`. |
| CA bundle | `BRAIN_CA_BUNDLE` env → `~/.config/brain/ca-bundle` → `SSL_CERT_FILE`. |
| Agent identity | `--agent` flag → `BRAIN_AGENT` env → `skill-sync/1.0`. |
| Event id | `--event-id` flag → `BRAIN_SESSION_ID` → `CODEX_THREAD_ID`. |

Reads (`list`, `pull`) send the bearer token when one is resolvable and
proceed unauthenticated otherwise (the server's `TokenAuthMiddleware` enforces
auth on protected deployments). Writes (`import`, `usage`, installation
reports) **require** a token client-side and fail before any network call
otherwise.

### Server registry limits (explicit, trusted, ceiling-clamped)

The server registry enforces per-revision caps — defaults 200 files / 1 MB
per file / 10 MB per revision — and write request bodies larger than
~`max_total_bytes` (base64 inflation + slack) get `413` before JSON parsing.
Existing gallery-bundle revisions (e.g. `viz-templates`: 118 files /
~15.9 MB, largest demo ~1.9 MB) exceed those defaults, so editing such a
revision through the Skills UI requires an explicit operator opt-in on the
**server** process:

```bash
BRAIN_SKILL_REGISTRY_LIMITS='{"max_files":1000,"max_file_bytes":4194304,"max_total_bytes":67108864}'
```

Semantics (see `hermes/skill_registry.py:limits_from_env`):

* only the three asset-scale keys are configurable; anything else in the
  JSON (or malformed JSON, non-integer or non-positive values) fails loudly
  at startup — a bad config never silently widens what is accepted;
* every value is clamped to the absolute ceilings **1000 files /
  4 MiB per file / 64 MiB per revision** — exactly the bundle scope the
  production gallery bridge (`scripts/gallery_skill_bridge.py`) may
  publish, so a route-side raise can never outpace the bridge;
* request-body caps keep scaling with the *effective* limits (max
  ≈ 85.4 MiB at the ceiling), so oversized writes are still rejected;
* unset → the conservative defaults apply unchanged; tightening below the
  defaults is equally allowed.

The sync CLI keeps its own client-side guards (20 MiB per file / 64 MiB
total / 2000 files) so a mistyped path can never upload huge trees.

## CLI usage

```bash
# List skills on the server
python scripts/skill_sync.py list

# Upload a local skill directory as a new revision (private content)
python scripts/skill_sync.py import my-skill ./my-skill
python scripts/skill_sync.py import vendor-tool ./vendor \
    --kind external --source https://example.com/vendor \
    --base-revision r3 --agent claude-code

# Pull: plan only (downloads and compares, writes nothing)
python scripts/skill_sync.py pull my-skill --target ./skills/my-skill

# Pull: apply explicitly
python scripts/skill_sync.py pull my-skill --target ./skills/my-skill --apply
#   --force   also overwrite locally-modified files (conflicts)
#   --prune   also delete remotely-removed files that are locally unchanged
#   --revision R       pull a specific revision instead of latest
#   --no-installation-report   skip the installations POST

# Report a usage event
python scripts/skill_sync.py usage my-skill --event-id "$SESSION" --kind read
```

All commands print a single JSON object to stdout (machine-readable); errors
print `{"status": "error", "message": ...}` to stderr and exit 1.

`import` walks the source directory **without following symlinks**: symlinked
files and directories are skipped and reported under `skipped_links`, so a
skill directory can never accidentally exfiltrate content from outside itself.
Size guards: 20 MiB per file, 64 MiB total, 2000 files.

## Pull semantics: explicit apply and local-change protection

Pull is two-phase. Without `--apply` it fetches the detail manifest and all
files, classifies them, prints the plan, and writes **nothing** (not even the
sync state). `--apply` then writes.

A per-skill baseline is stored in `~/.config/brain/skill-sync/<name>.json`
(recording revision, target directory, and the sha256 of every file at the
last successful pull). Classification of each file:

| Local state | Remote state | Result |
| --- | --- | --- |
| missing | present | `write` (new file) |
| identical to remote | present | `up_to_date` |
| unchanged since last pull (hash matches baseline) | changed | `write` (safe update) |
| modified locally (hash differs from baseline, or no baseline) | differs | `conflict` — **never overwritten without `--force`** |
| present, in baseline | removed remotely | `remote_deleted`; deleted only with `--prune` **and** locally unchanged; modified files are kept and reported as `kept_modified` |
| present, not in baseline or remote | — | `untracked` — never touched |

This means a first pull into a non-empty directory never clobbers existing
local content: any differing file is reported as a conflict rather than
overwritten.

Writes are atomic (temp file + rename) and refuse to traverse **symlinked
directory components** inside the target, so a hostile server cannot redirect
writes outside the target directory. Downloaded content is verified against
the manifest's `sha256` when the server provides one; a mismatch aborts the
pull before anything is written.

After an apply, the client posts an installation record: status `installed`
when the working copy now matches the revision, `partial` when any local
state was left divergent — conflicting files not overwritten, or
remotely-deleted files kept because they were locally modified
(`kept_modified`). It never claims `installed` for a no-op or a
partially-applied pull.

## Honest integration coverage

Verified by the automated suite (no network, no repo writes):

* `tests/test_skill_sync.py` (31 tests) — CLI contract payloads, auth/config
  conventions, path security (traversal, Windows forms, NUL, symlinks),
  pull plan/apply/conflict/`--force`/`--prune` semantics, revision-pinned
  file downloads, `kept_modified` → `partial` reporting, import→pull
  round-trip, CLI error JSON, and a source-level guard that the CLI contains
  no subprocess/shell/git operations.
* `tests/test_skill_routes.py` — the real `skill_routes` handlers mounted
  under the app's exact CSRF + TokenAuth middleware stack (via TestClient):
  client contract, error/status mapping, write caps, failure isolation
  (previous revision preserved), safe raw downloads (attachment + nosniff),
  revision-pinned reads, scoped-token rejection, UI rendering/escaping, and
  JS validity.
* `tests/test_skill_registry.py` — storage semantics: auto-publish
  post-checks, optimistic concurrency across two connections, immutable
  read-only non-executable revisions, integrity/tamper detection, uninstall
  vs delete separation, and crash-orphan recovery for revision directories.

Still not covered:

* No live-socket end-to-end run (real HTTP server + real CLI process); the
  TestClient suite covers the ASGI stack and the CLI suite covers the client
  against an in-process fake server.
* Concurrency is exercised only at the registry level (two connections),
  not under parallel HTTP traffic.

If any assumed response shape above is wrong, fix the contract in this
document and the client together — do not silently diverge.
