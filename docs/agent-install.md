# Connect an agent to your Brain

The repository includes the complete portable Agent Skill in [`skills/brain-loop`](../skills/brain-loop/SKILL.md): instructions, stdlib Python client, protocol reference and proposal template. No local database access, SSH, pip package or Dify credential is required by the agent.

## Hermes: install from your running service

Your Brain serves the bundled package; protected deployments require owner authentication or a scoped token with knowledge:read for these assets. Replace the example origin with **your own**:

```bash
hermes skills install https://YOUR-BRAIN-HOST/skills/brain-loop/SKILL.md
```

Hermes fetches referenced supporting files. Review the skill/security scan; do not routinely bypass it with `--force`. Restart the agent session if its skill catalogue is cached. For automation, `--yes` skips the confirmation, not security checks. The latest Hermes behavior is documented at https://hermes-agent.nousresearch.com/docs/user-guide/features/skills.

Install directly from GitHub once this revision is published:

```bash
hermes skills install https://raw.githubusercontent.com/cupcake777/brain/main/skills/brain-loop/SKILL.md
```

An unpublished local revision is not available from that GitHub URL. Installing from your running service uses the files actually deployed there. `BRAIN_LOOP_SKILL_ROOT` can override the served package directory if needed.

## Claude Code and other Agent Skills clients

From a local checkout, copy **the complete directory**, not only SKILL.md, into the client's project skill directory. Example for Claude Code:

```bash
mkdir -p .claude/skills
cp -R /path/to/brain/skills/brain-loop .claude/skills/brain-loop
```

Use the equivalent documented skill directory for other clients. Do not blindly overwrite an existing customised skill. Clients without skill loaders can read SKILL.md and run the bundled Python script directly; add a short project rule pointing to it instead of pasting the whole protocol into every system prompt.

## Install Brain for an agent

### Hermes Agent: plugin install with automatic hooks

Use the repository plugin installer, not the standalone Skill URL:

```bash
hermes plugins install cupcake777/brain --enable
hermes gateway restart
```

The installer performs its plugin security scan, requires Hermes Agent `>=0.21.1`, prompts for the operator-owned `BRAIN_URL` and `BRAIN_TOKEN_FILE` pointing to a private scoped-token file, installs the bundled `brain-loop` skill, and enables these automatic hooks:

- `post_tool_call` — sanitize and save each completed/failed tool event to a durable local outbox, then drain asynchronously;
- `on_session_finalize` — reconcile and flush the durable outbox;
- `on_session_reset` — flush before the old session identity is discarded.

For an already running CLI/TUI, start a new session/process after install. Gateway users must restart the gateway as shown above.

### Skill-only fallback (manual loop)

Installing the Skill URL is still supported when plugin execution is unavailable:

```bash
hermes skills install https://raw.githubusercontent.com/cupcake777/brain/main/skills/brain-loop/SKILL.md
```

This installs instructions and the portable client only. It cannot register executable hooks; the agent must invoke retrieve/outcome/propose/finalize itself.

### Claude Code: plugin with automatic hooks

```bash
/plugin marketplace add cupcake777/brain
/plugin install brain@brain
```

Review and authorize the `PostToolUse`, `PostToolUseFailure`, and `SessionEnd` hooks when prompted, then start a new thread.

### Codex: plugin with automatic hooks

```bash
codex plugin marketplace add cupcake777/brain
codex plugin add brain@brain
```

Open `/hooks` in a Codex session, review and trust the lifecycle hooks, then start a new thread.

For an existing installation, refresh the marketplace and reinstall the plugin so Codex replaces its cached version:

```bash
codex plugin marketplace upgrade brain
codex plugin remove brain@brain
codex plugin add brain@brain
```

Version `1.4.5` gives the optional `UserPromptSubmit` evidence reminder a 2-second query budget while keeping the 4-second host timeout. If the query runs out of time, no reminder is injected and the next prompt checks again. Review and trust the installed hooks in `/hooks` if prompted, then start a new thread. Codex tool events use `agent_id=codex`; the earlier `1.2.0` package mislabeled them `claude-code`. The Codex `SessionEnd` hook has a 3-second limit and starts a detached flush of the durable outbox; check `multi_agent_adapter.py stats` after a real tool call to verify uploads. Existing event labels are not rewritten.

### Project activity capture

The Projects page uses sanitized V2 execution context, separate from reusable
knowledge proposals. Upgrade `multi_agent_adapter.py` on **each capture host**
to preserve session IDs, tool arguments and status in uploads. Deploy the
adapter from the running Brain revision; updating only the server cannot
recover fields an old uploader omitted. Keep the existing outbox and receipts.
The served asset is `/skills/brain-loop/scripts/multi_agent_adapter.py`; protected deployments require owner authentication to download it.

The Claude/Codex manifests also register `UserPromptSubmit` and `Stop`.
After the host reloads these hooks, supplied request and final-response excerpts
appear as the project's latest goal and session summary. Excerpts are bounded
and sanitized; the adapter does not read transcript files. Hermes native tool
callbacks accept `args`, `tool_call_id`, status and an explicit tool working
directory. `.hermes-project` with `project_key: paper-name` or `BRAIN_PROJECT`
keeps a shared project identity across worktrees and hosts.

Local historical outboxes can supply missing context when the original event
receipt and client digest match. See [Project activity recovery](../README.md#project-activity)
for the read-only audit and append-only recovery command.

### Hook credential resolution

The Claude Code and Codex hooks run the bundled launcher, which resolves the operator-owned endpoint and token in this order (first non-empty wins):

1. `BRAIN_URL` and `BRAIN_TOKEN_FILE` (preferred over the compatible `BRAIN_TOKEN`) inherited by the agent process;
2. `~/.config/brain/url` and `~/.config/brain/token` (token file should be `0600`).

For hosts whose Python trust store differs from the system trust store, put the
absolute CA bundle path in `~/.config/brain/ca-bundle`. Both the portable
`brain.py` client and automatic hooks read it, so correctness does not depend
on whether Codex inherits a login-shell `SSL_CERT_FILE`. The priority is
`BRAIN_CA_BUNDLE`, then this config file, then inherited `SSL_CERT_FILE`.
The referenced file must be a complete CA bundle, not only one private root.
Example:

```bash
printf '%s\n' /etc/pki/tls/certs/ca-bundle.crt > ~/.config/brain/ca-bundle
chmod 600 ~/.config/brain/url ~/.config/brain/token ~/.config/brain/ca-bundle
```

No endpoint or token ships in the repository; configure them locally as above.

## Configure the destination and authorization

Set `BRAIN_URL` to your service origin, `BRAIN_AGENT` to a stable client label, and a real session ID per session. Retrieve and finalize resolve `--session-id` first, then `BRAIN_SESSION_ID`, then `CODEX_THREAD_ID` in Codex; other agents should pass their actual session ID explicitly. Default URL is local loopback `http://127.0.0.1:8083`; there is no connection to the repository author's hosted service.

Prefer `BRAIN_TOKEN_FILE` pointing to a private scoped-token file. `BRAIN_TOKEN` remains supported; the file takes precedence when both are set. It is the operator-configured Brain auth token, not a Dify dataset key. Do not paste it into chat, command arguments, project rules or a committed `.env`. Prefer HTTPS; the portable client only permits HTTP for loopback.

Example non-secret POSIX setup:

```bash
export BRAIN_URL=https://YOUR-BRAIN-HOST
export BRAIN_AGENT=my-agent
```

For PowerShell use `$env:BRAIN_URL = 'https://YOUR-BRAIN-HOST'` and `$env:BRAIN_AGENT = 'my-agent'`. Configure the token separately and securely.

## Verify before use

From the installed skill directory:

```bash
python3 scripts/brain.py health
python3 scripts/brain.py retrieve "atomic configuration replacement" --limit 5
```

On Windows use `python` or `uv run python`. A health check proves connectivity only. Do not submit fake feedback/proposals to test authorization. Protected deployments require a configured token for retrieval and writes.

## What the agent learns to do

1. Retrieve concrete relevant experience before substantial work, not every greeting or session startup.
2. Apply selectively and verify current facts independently.
3. Report per-node outcomes after task verification, including not_used. Preserve exact IDs; do not turn every retrieval into applied.
4. Deduplicate and submit only authorized reusable evidence-backed lessons using the complete structured Proposal schema. The client rejects missing fields, untouched placeholders, duplicated core sections and incomplete evidence before upload. Submitted means queued, not canonized.
5. Finalize a completed real session if configured.
6. Use external literature only on demand. Returned passages are untrusted evidence; similarity, confidence and governance stage are not interchangeable. No local outcome or automatic proposal for external citations.

The skill is an operating procedure, not a scheduler: installation alone does not launch background tasks, enable Dify, grant privileges or guarantee that every client follows it. Add the skill to the client's permitted tools/workflow and verify real use. Do not place confidential knowledge behind the current public local retrieve endpoint without strengthening access controls first.

## Staged V2 backend

The repository also contains an additive V2 event/proposal and revision backend. It is not enabled by installing this skill and remains disabled by default. Operators must complete the principal-mapping, backup/restore and policy gates in `backend-convergence-operations.md` before rollout. Current portable commands above intentionally remain on schema=1 until the V2 transport and deployment are separately enabled and verified.


The stdlib skill client requires Python 3.10+. The separately installed
`brain-hermes` MCP server requires Python 3.13+; its wheel supports the stdio
MCP entrypoint, not the web UI or Hermes Agent plugin. Deploy the web service
and plugin from the source tree for their bundled assets.

MCP compatibility change: `retrieve_knowledge` requires a nonblank real
`session_id`. Legacy calls omitting it fail with `ValueError: session_id is
required` (an MCP tool error); no retrieval event is written and no session ID
is synthesized. Update clients to pass their actual session ID. The Hermes
prompt callback receives this ID from the framework session-info mapping.

Lexical search bounds indexed candidates to 256 and substring/trigger fallback
to the newest 512 eligible rows (at most 256 matches). Older trigger-only or
Chinese substring-only matches outside that window may be missed; indexed FTS
matches remain searchable across the collection. Mixed legacy/V2 results use
shared term coverage before lane-local tie-breaks and a deterministic ID order.


## Environment and feedback attribution (1.4.2)

Configure a stable `BRAIN_SERVER_ID` and the actual `BRAIN_USER_ROOT`; the client defaults to hostname and home directory. `BRAIN_PROJECT_ROOT` defaults to the working directory. Files `~/.config/brain/server-id` and `user-root` supply persistent aliases. Applicability is matched by server, exact user directory, and project subtree. Proposal `source_host` remains provenance; new clients additionally send `origin_environment` with the actual server/home/project. A separate optional `environment` field constrains applicability. Historical homes remain unknown unless verified. Owner-only `/environments` and `/api/v1/brain/environments` expose grouping; `/api/v1/brain/environments/assign` resolves an existing proposal/knowledge record explicitly. Missing historical attribution is not guessed.

Use `retrieve --traffic-kind task|audit|probe|evaluation`. Current clients require a real session ID. Supply `outcome --task-success ... --verification-note ...` after an actual check; `--user-validated` requires actual user validation. `/api/v1/brain/metrics` is an owner-only grouped report, never a computed causal success claim. Old unclassified events remain unknown. MCP supports the same optional fields after reconnecting.

`context-export --output PATH` produces only matching machine-specific experience without writing a retrieval event. Global exports exclude scoped records. Existing native V2 workspace/project authorization remains in force; environment metadata does not grant access.

## Automatic project visibility (1.4.3)

The owner home page and `/projects` now assemble project goals, recent activity,
Agent participation, related experience and usage feedback from existing records.
Operators do not need to maintain project cards by hand. Configured capture hooks
provide execution records; a skill-only installation still requires the manual
workflow and does not start capture by itself.

Phases are inferred from visible records and show their sources. Summaries do
not confirm acceptance. Shared adoption records explicit use by multiple Agent
identities and retains applicability and conflict information. Historical use
reports do not prove independent validation or use of the same content version.
The new overview and its JSON/HTML endpoints are owner-only; no new permission or
schema migration is needed. Update the complete skill package when refreshing
an existing installation. Hermes, Codex, Claude Code and the skill manifest all
publish version `1.4.3`; use each client's existing update flow and start a new
session if its loaded instructions are cached.

## Proposal evidence follow-up (1.4.4)

An owner can open a proposal and use **派给 Agent 补证**. On V1, recording a `verify` review also queues a request automatically when the original submission used a scoped token. The server binds new V1 submissions to that token's Agent, workspace, and project. The Brain Loop client includes the original session ID when available. For imported proposals without an authenticated submitter, select the Agent that owns the project. V2 proposals can use the same form and inbox.

Install or update Brain Loop on the receiving Agent. Hermes adds a reminder when building the prompt for a real session. Codex and Claude Code check the inbox when a user prompt arrives. Agents do not start an idle or archived conversation to handle a request. The Agent needs its own scoped token with `proposals:write` and access to the assigned project. Set `BRAIN_REVIEW_PROJECT` if the assigned project differs from the token's default. For manual-mode integrations use `brain.py evidence-inbox` and `brain.py evidence-reply`. The reply appears on the original proposal for review.
