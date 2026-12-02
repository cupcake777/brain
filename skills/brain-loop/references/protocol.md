# Brain HTTP protocol schema 1

Set BRAIN_URL to the user's service origin. Bundled client defaults to local loopback, not a hosted third-party service. Use HTTPS remotely. Use BRAIN_TOKEN securely for protected calls. There is no client-side Dify key.

## Endpoints

| Method/path | Authorization in protected v1 deployment | Purpose |
|---|---|---|
| GET /api/v1/brain/health | Bearer/session when protected | schema/status/counters |
| POST /api/v1/brain/retrieve | Operator bearer, session, or scoped `knowledge:read` | Local curated experience + recorded retrieval event |
| POST /api/v1/brain/outcome | Bearer/session | Feedback bound to returned local candidates |
| POST /api/v1/brain/propose | Bearer/session | Queue a proposal, not approval |
| POST /api/v1/brain/finalize | Bearer/session | Close session and pending feedback |
| POST /api/v1/brain/sources/retrieve | Always authenticated; browser CSRF | Optional external evidence |

The server's auth configuration matters. Public experience retrieval should not expose confidential knowledge. Installing a skill does not change access controls or enable Dify. Public skill assets can be served at `/skills/brain-loop/SKILL.md` with relative support files.

## Local retrieval

Request: query required <=1000 chars; limit 1–20; optional category/domain/agent/host_hash/session_id. The client attaches a configured bearer token over HTTPS. Its session ID resolves from `--session-id`, then `BRAIN_SESSION_ID`, then the real `CODEX_THREAD_ID`; retrieve and finalize use the same order. Without a session ID retrieval still works, but session closure is unavailable until a real ID is provided.
Response: schema=1, retrieval_id, query, results[], outcome_required. Results include full node_id, summary/content/category/domain/stage/confidence/score.

The optional `locations[]` contains owner data/script addresses (`host`, `path`, source context, status and source references). These addresses are discoverable from other execution hosts and do not create a project or change knowledge applicability. `owner_reported` and `historical_mention` have no remote existence check; `checked_at` remains null until there is evidence. Follow the source and use the user's actual SSH configuration to inspect files. Do not infer SSH usernames or successful connections from a host label. When an owner query explicitly asks where data or scripts are stored and matching locations exist, retrieval returns these local addresses directly without invoking semantic search. Other task queries retain knowledge search alongside matching locations. Location-only hits have no node ID or outcome requirement. HTTP project-scoped credentials do not grant this owner-wide index.

Keep IDs literal. Stage is governance state, confidence is internal knowledge assessment, score is query match; do not compare them to external similarity. This endpoint stores query and metadata, unlike external excerpt handling. Do not send private or secret query text.

## Outcome

Request: retrieval_id, node_id, status; optional note <=1000 chars. Status is applied/partially_helped/failed/contradicted/not_used. Candidate must belong to that retrieval. Feedback is idempotent for same status, conflicting updates return 409. Response includes recorded and proposal_recommended (a suggestion, not automatic learning).

Optional `task_success` is `success`, `failure`, `partial`, or `unknown` (default). Optional `user_validated` is a JSON boolean or null (default); strings and integers are rejected. Both fields are persisted in `outcome_log`. Historical feedback is not backfilled. These are caller-reported task results, separate from knowledge usefulness, and do not establish independent validation or a causal task-success improvement. Applied means used and helped, not scientific validation. not_used is not failure or contradiction. Replaying an existing same-status pair remains a no-op and does not replace its original metadata.

## Proposal

Required summary <=300, observation <=4000, why_it_matters <=2000, suggested_memory <=4000, nonempty evidence[] total <=8000 characters.
Every client submission must carry the complete structured object: summary, observation, why_it_matters, suggested_memory, project, category, risk_level, scope, domain and evidence. The first four fields have distinct semantics and must not contain copied prose. Evidence must be a non-empty list of source_type/source_uri/quoted_excerpt objects; every value must be accurate, literal, non-secret and sanitized. Placeholder values are invalid. Use `brain.py propose`; never bypass its validation with prose-only inbox files. Agent and host_hash are added by the client.
Categories: rule/fact/preference/workflow_hint/correction/resource. Risks: low/medium/high/critical.
Response submitted + proposal_id means queued. Lifecycle and export depend on the server policy; no guaranteed timing, stage promotion or automatic approval. Do not submit user facts to shared Brain without permission.

Compatibility/schema-1 ingestion and lifecycle/schema-2 review are separate storage contracts but may share one operator UI. In the reference policy, low-risk `preference` compatibility proposals may be auto-approved database-only; other compatibility proposals remain pending. Lifecycle proposals follow `draft → ready → accepted | rejected`, require an explicit review transition, and enqueue knowledge intake only when accepted. The intake result is draft knowledge, not automatic canonization.

`proposal-status <id>` is an authenticated read and may return queued, ingested_pending, approved, linked, duplicate or rejected. The response also preserves `proposal_state` after ingestion, so approved_db_only and approved_for_export remain distinguishable. `propose --wait` waits for durable receipt: ingested_pending is success because the proposal is stored in SQLite, not because it was approved or exported. Only linked includes a knowledge_id. Status reads use the caller's scoped token; the server authorizes them as proposals:read rather than proposals:write.

## Finalize

Request exactly agent/host_hash/session_id. Auth required by protected deployments. Close only real completed sessions after reporting outcomes. Server may finalize missing feedback separately; not a substitute for fabricated outcomes.

## External source retrieval

Request `{"query":"TET2","source":"dify","dataset":"literature","limit":5}`. Query <=1000, nonblank; limit strict integer 1–10; additional fields forbidden. Dataset alias must be server-whitelisted; no arbitrary URLs or IDs. This lane sends query to cloud.

Response schema=1/source/dataset/status/results/partial/error. Each valid result carries citation_id, dataset_id/document_id/segment_id, nullable title/score/source_url/doi/page, content <=4000, truncated. IDs locate current index only, not permanent bibliography. Page only from genuine metadata, never chunk sequence number.

- 200 ok: valid records; partial=true when some records rejected.
- 200 empty: valid zero-record response.
- 502 unavailable + invalid_upstream_response: malformed response or all nonempty records rejected.
- 429 unavailable + quota_exceeded: local UTC daily dispatch budget exhausted; Retry-After.
- 503 unavailable + disabled/invalid_config/quota_storage_unavailable: local issue.
- 502/504 unavailable + upstream_*: cloud HTTP/network/timeout issue.
- 400/413 invalid_input or dataset_not_allowed: invalid request.
- 401/403 auth/CSRF; outer middleware may return detail instead of source response envelope.

No local node_id/retrieval_id/outcome_required. No local outcome for citations. Server no query/excerpt persistence, no retries; configured daily dispatch counter includes failed dispatched calls. Concurrency cap is per-process, daily budget shared by workers using same quota DB.

## Client error semantics

Success outputs JSON stdout, exit 0. HTTP/network/config errors output error JSON stderr, exit 1. Validate the status and relevant content, not merely exit code. Respect rate limits; do not loop automatically. Tokens must not appear in arguments, logs or submitted evidence.


## Environment and request attribution (client 1.4.2)

Retrieve accepts optional `environment` with `server_id`, `user_root`, and
`project_root`. Server identity is exact; a user directory is exact; a project
scope includes descendants. Windows absolute paths are normalized with case
folding. Missing environment matches only shared knowledge. Context is
applicability metadata, not access authorization. Structured proposal
`origin_environment` records the submitting server/home/project independently
of optional applicability `environment`. Old source_host labels remain intact.

Retrieve accepts `traffic_kind` (`task`, `audit`, `probe`, `evaluation`,
`unknown`) and optional `task_id`. Task traffic requires a real session ID.
New requests are counted even if empty; empty requests have no outcome
candidates. Historical empty requests are unknown and cannot be reconstructed.
Outcome accepts optional `verification_note` up to 2,000 characters. Owner-only
`GET /api/v1/brain/metrics` reports grouped requests and candidate outcomes.

`POST /api/v1/brain/environment-export` accepts an environment and returns a
markdown projection of matching active scoped knowledge. It creates no
retrieval/outcome event. Knowledge-read credentials may retrieve it and fetch
canonical skill/global export assets; inventory and scope assignment remain
owner-only. Global projections exclude scoped records. Scope assignment also
updates linked compatibility records and rebuilds shared projections.

## Owner project overview (1.4.3)

`GET /api/workspace/observatory` returns a read-only projection of projects,
Agent activity, learning feedback and shared adoption. The corresponding
`/api/workspace/observatory/view` route renders HTML for the owner UI. Both
inherit owner authentication; scoped agent credentials do not grant access
across projects. They are display endpoints, not event submission or progress
update APIs.

Project identity uses the captured workspace and project together. Phases
reflect observed records rather than confirmed completion percentages;
acceptance remains unconfirmed without an acceptance source. Shared adoption
counts explicit usage reports from distinct Agent identities, not independent
validation or content-version agreement. Only task-classified traffic feeds
adoption metrics; historical unknown traffic is reported separately. Reading
these endpoints creates no retrieval/outcome records or governance transitions.
