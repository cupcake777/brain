#!/usr/bin/env python3
"""Brain Proposal MCP Server — direct DB access for proposal review/approval.

Requires read/write access to the configured sync-root database.
Ensure the configured command runs as a user that can access that database.

Hermes config:
    mcp_servers:
      brain-proposals:
        command: "python"
        args: ["-m", "hermes.mcp_server", "--sync-root", "~/hermes-sync"]
        timeout: 30
"""

from __future__ import annotations

import argparse
import json
import logging
import os
from pathlib import Path

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import Tool, TextContent

from hermes.repository import HermesRepository
from hermes.feedback_attribution import TRAFFIC_KINDS, TASK_RESULTS, validate_provenance, validate_verification


def _v2_retrieval_principal(agent: str):
    """Return the server-owned V2 retrieval scope only when fully enabled."""
    if os.environ.get("BRAIN_V2_ENABLED", "").strip().lower() not in {"1", "true", "yes", "on"}:
        return None
    workspace = os.environ.get("BRAIN_V2_WORKSPACE", "").strip()
    project = os.environ.get("BRAIN_V2_PROJECT", "").strip()
    if not workspace or not project:
        return None
    from hermes.event_store import Principal

    return Principal(actor=agent, workspace=workspace, project=project)

logger = logging.getLogger("brain-proposal-mcp")

# ── tool definitions ──────────────────────────────────────────────────────

TOOLS = [
    Tool(
        name="retrieve_knowledge",
        description="Retrieve relevant Brain knowledge with literal retrieval/node IDs for outcome reporting. Also returns matching owner data/script locations across hosts; location-only hits need no outcome.",
        inputSchema={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Concrete task terms (required)"},
                "agent": {"type": "string", "default": "xiaohe"},
                "host_id": {"type": "string", "default": "control-plane"},
                "session_id": {"type": "string", "description": "Session ID required to finalize the learning loop later"},
                "limit": {"type": "integer", "default": 5, "minimum": 1, "maximum": 20},
                "category": {"type": "string"},
                "domain": {"type": "string"},
                "traffic_kind": {"type": "string", "enum": list(TRAFFIC_KINDS), "default": "unknown",
                                 "description": "Classify real tasks separately from audit, probe and evaluation traffic."},
                "task_id": {"type": "string", "maxLength": 200},
                "environment": {"type": "object", "properties": {
                    "server_id": {"type": "string"}, "user_root": {"type": "string"},
                    "project_root": {"type": "string"}}},
            },
            "required": ["query", "session_id"],
        },
    ),
    Tool(
        name="report_knowledge_outcome",
        description="Report whether one candidate returned by a Brain retrieval was applied, partially helpful, failed, contradicted, or not used.",
        inputSchema={
            "type": "object",
            "properties": {
                "retrieval_id": {"type": "string"},
                "node_id": {"type": "string"},
                "status": {
                    "type": "string",
                    "enum": ["applied", "partially_helped", "failed", "contradicted", "not_used"],
                },
                "note": {"type": "string", "default": ""},
                "task_success": {"type": "string", "enum": list(TASK_RESULTS), "default": "unknown"},
                "user_validated": {"type": ["boolean", "null"],
                                   "description": "Only true when the user actually validated the result."},
                "verification_note": {"type": "string", "maxLength": 2000,
                                      "description": "Actual acceptance check and observed result; do not invent evidence."},
            },
            "required": ["retrieval_id", "node_id", "status"],
        },
    ),
    Tool(
        name="finalize_knowledge_session",
        description="Audit one exact Brain session and report any retrieval candidates that still lack terminal outcomes.",
        inputSchema={
            "type": "object",
            "properties": {
                "agent": {"type": "string"},
                "host_id": {"type": "string"},
                "session_id": {"type": "string"},
            },
            "required": ["agent", "host_id", "session_id"],
        },
    ),
    Tool(
        name="list_proposals",
        description="List proposals, optionally filtered by state. Returns id, category, risk, summary, state, created_at.",
        inputSchema={
            "type": "object",
            "properties": {
                "state": {
                    "type": "string",
                    "description": "Filter: pending, approved_db_only, approved_for_export, rejected, superseded, or 'all'",
                    "default": "pending",
                },
                "limit": {
                    "type": "integer",
                    "description": "Max results (default 20, max 100)",
                    "default": 20,
                },
            },
        },
    ),
    Tool(
        name="get_proposal",
        description="Get full details of a single proposal by its UUID.",
        inputSchema={
            "type": "object",
            "properties": {
                "proposal_id": {"type": "string", "description": "Proposal UUID"},
            },
            "required": ["proposal_id"],
        },
    ),
    Tool(
        name="approve_db_only",
        description="Approve proposal for DB-only storage (no knowledge export).",
        inputSchema={
            "type": "object",
            "properties": {
                "proposal_id": {"type": "string", "description": "Proposal UUID"},
            },
            "required": ["proposal_id"],
        },
    ),
    Tool(
        name="approve_for_export",
        description="Approve proposal AND export to knowledge base.",
        inputSchema={
            "type": "object",
            "properties": {
                "proposal_id": {"type": "string", "description": "Proposal UUID"},
            },
            "required": ["proposal_id"],
        },
    ),
    Tool(
        name="reject_proposal",
        description="Reject a proposal.",
        inputSchema={
            "type": "object",
            "properties": {
                "proposal_id": {"type": "string", "description": "Proposal UUID"},
            },
            "required": ["proposal_id"],
        },
    ),
    Tool(
        name="proposal_stats",
        description="Get proposal counts by state.",
        inputSchema={"type": "object", "properties": {}},
    ),
]

# ── helpers ───────────────────────────────────────────────────────────────

DISPLAY_KEYS = [
    "proposal_id", "state", "category", "risk_level", "summary",
    "source_agent", "created_at", "project_key", "scope",
]
FULL_KEYS = DISPLAY_KEYS + [
    "observation", "why_it_matters", "suggested_memory",
    "evidence", "semantic_hash", "reviewer_priority", "weight",
]


def _pick(d: dict, keys: list[str]) -> dict:
    return {k: d.get(k) for k in keys if k in d}


async def _execute_tool(repo: HermesRepository, name: str, arguments: dict) -> list[TextContent]:
    """Execute one MCP tool against ``repo`` (kept separate for real-code tests)."""
    if name == "retrieve_knowledge":
        query = str(arguments.get("query") or "").strip()
        if not query:
            raise ValueError("query is required")
        session_id = str(arguments.get("session_id") or "").strip()[:200]
        if not session_id:
            raise ValueError("session_id is required")
        limit = max(1, min(int(arguments.get("limit", 5)), 20))
        agent = str(arguments.get("agent") or "xiaohe")[:120]
        traffic_kind, task_id = validate_provenance(
            arguments.get("traffic_kind", "unknown"), arguments.get("task_id", ""), session_id,
        )
        from hermes.academic import StorageLocations
        locations = StorageLocations(repo.db_path).search(query, limit=min(3, limit))
        event = repo.record_retrieval_for_query(
            query,
            agent=agent,
            host=str(arguments.get("host_id") or "control-plane")[:128],
            limit=0 if locations and StorageLocations.is_lookup(query) else limit,
            category=str(arguments.get("category") or "").strip() or None,
            domain=str(arguments.get("domain") or "").strip() or None,
            session_id=session_id,
            traffic_kind=traffic_kind,
            task_id=task_id,
            environment=arguments.get('environment'),
            v2_principal=_v2_retrieval_principal(agent),
        )
        results = [
            {
                "node_id": item["id"],
                "summary": item["summary"],
                "content": item["content"],
                "category": item["category"],
                "domain": item["domain"],
                "stage": item["stage"],
                "confidence": item["confidence"],
                "score": item.get("score"),
                "unverified": bool(item.get("unverified")),
                "schema": int(item.get("schema") or 1),
                "environment": item.get('environment', {}),
            }
            for item in event.get("results", [])
            if isinstance(item, dict)
        ]
        payload = {
            "schema": 1,
            "locations": locations,
            "retrieval_id": event["event_id"],
            "query": query,
            "results": results,
            "outcome_required": bool(results),
        }
        return [TextContent(type="text", text=json.dumps(payload, ensure_ascii=False, indent=2))]

    if name == "report_knowledge_outcome":
        retrieval_id = str(arguments.get("retrieval_id") or "").strip()
        node_id = str(arguments.get("node_id") or "").strip()
        status = str(arguments.get("status") or "").strip()
        valid_statuses = {"applied", "partially_helped", "failed", "contradicted", "not_used"}
        if not retrieval_id or not node_id:
            raise ValueError("retrieval_id and node_id are required")
        if status not in valid_statuses:
            raise ValueError(f"status must be one of {sorted(valid_statuses)}")
        event = repo.get_retrieval_event(retrieval_id)
        if event is None:
            raise ValueError("retrieval not found")
        try:
            candidate_ids = set(json.loads(event.node_ids or "[]"))
        except (TypeError, json.JSONDecodeError):
            candidate_ids = set()
        if node_id not in candidate_ids:
            raise ValueError("node_id was not returned by this retrieval")
        task_success, user_validated, verification_note = validate_verification(
            arguments.get("task_success", "unknown"), arguments.get("user_validated"),
            arguments.get("verification_note", ""),
        )
        pair = repo.record_outcome_pair(
            retrieval_id,
            node_id,
            status,
            notes=str(arguments.get("note") or "")[:1000],
            used=status != "not_used",
            task_success=task_success, user_validated=user_validated,
            verification_note=verification_note,
            v2_principal=_v2_retrieval_principal(str(event.agent or "xiaohe")[:120]),
        )
        if pair["status"] == "conflict_unresolved":
            raise ValueError("outcome status conflict")
        if pair["status"] not in {"recorded", "duplicate_same_status"}:
            raise ValueError(str(pair["status"]))
        payload = {
            "schema": 1,
            "recorded": int(pair["recorded"]),
            "retrieval_id": retrieval_id,
            "node_id": node_id,
            "status": status,
            "proposal_recommended": status in {"failed", "contradicted"},
        }
        return [TextContent(type="text", text=json.dumps(payload, ensure_ascii=False, indent=2))]

    if name == "finalize_knowledge_session":
        agent = str(arguments.get("agent") or "").strip()[:120]
        host_id = str(arguments.get("host_id") or "").strip()[:128]
        session_id = str(arguments.get("session_id") or "").strip()[:200]
        if not agent or not host_id or not session_id:
            raise ValueError("agent, host_id and session_id are required")
        payload = {
            "schema": 1,
            **repo.finalize_session(agent, host_id, session_id),
        }
        return [TextContent(type="text", text=json.dumps(payload, ensure_ascii=False, indent=2))]

    if name == "list_proposals":
        state = arguments.get("state", "pending")
        limit = min(int(arguments.get("limit", 20)), 100)
        if state == "all":
            proposals = repo.list_proposals_ordered()
        else:
            proposals = repo.list_proposals_by_state(state)
        items = [_pick(p, DISPLAY_KEYS) for p in proposals[:limit]]
        payload = {"count": len(items), "state": state, "items": items}
    elif name == "get_proposal":
        pid = arguments["proposal_id"]
        try:
            payload = _pick(repo.get_proposal(pid), FULL_KEYS)
        except KeyError:
            payload = {"error": f"proposal {pid} not found"}
    elif name == "approve_db_only":
        pid = arguments["proposal_id"]
        repo.transition_state(pid, "approved_db_only")
        payload = {"proposal_id": pid, "state": "approved_db_only", "status": "ok"}
    elif name == "approve_for_export":
        pid = arguments["proposal_id"]
        proposal = repo.get_proposal(pid)
        repo.transition_state(pid, "approved_for_export")
        try:
            from hermes.exporter import ExportCompiler
            exporter = ExportCompiler(repo=repo, sync_root=Path(repo.db_path).parent)
            if proposal.get("project_key") == "global" or proposal.get("scope") == "global":
                exporter.build_global_export()
                exporter.build_claude_md_export()
            else:
                exporter.build_project_export(str(proposal.get("project_key", "")))
        except Exception as exc:
            logger.warning("export failed for %s: %s", pid, exc)
        payload = {"proposal_id": pid, "state": "approved_for_export", "status": "ok"}
    elif name == "reject_proposal":
        pid = arguments["proposal_id"]
        repo.transition_state(pid, "rejected")
        payload = {"proposal_id": pid, "state": "rejected", "status": "ok"}
    elif name == "proposal_stats":
        states = {
            state: len(repo.list_proposals_by_state(state))
            for state in ("pending", "approved_db_only", "approved_for_export", "rejected", "superseded")
        }
        payload = {"total": sum(states.values()), "by_state": states}
    else:
        payload = {"error": f"unknown tool: {name}"}
    return [TextContent(type="text", text=json.dumps(payload, ensure_ascii=False, indent=2))]


# ── server ────────────────────────────────────────────────────────────────

def create_server(db_path: str) -> Server:
    repo = HermesRepository(db_path)
    server = Server("brain-proposals")

    @server.list_tools()
    async def list_tools() -> list[Tool]:
        return TOOLS

    @server.call_tool()
    async def call_tool(name: str, arguments: dict) -> list[TextContent]:
        try:
            return await _execute_tool(repo, name, arguments)

        except Exception as exc:
            logger.exception("tool %s failed", name)
            return [TextContent(type="text", text=json.dumps({"error": str(exc)}))]

    return server


def main():
    parser = argparse.ArgumentParser(description="Brain Proposal MCP Server")
    parser.add_argument("--sync-root", default=str(Path.home() / "hermes-sync"))
    parser.add_argument("--db-path", default=None)
    args = parser.parse_args()

    sync_root = Path(args.sync_root)
    db_path = args.db_path or str(sync_root / "hermes.sqlite3")

    logging.basicConfig(level=logging.WARNING,
                        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s")

    server = create_server(db_path)

    import asyncio
    async def run():
        async with stdio_server() as (read_stream, write_stream):
            await server.run(read_stream, write_stream, server.create_initialization_options())

    asyncio.run(run())


if __name__ == "__main__":
    main()
