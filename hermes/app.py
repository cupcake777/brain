from __future__ import annotations

import hashlib
import html as _html
import json
import os
import secrets
import time as _time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict as _asdict
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from urllib.parse import urlparse
from uuid import uuid4

import httpx

from fastapi import FastAPI, Form, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from hermes.auth import CSRFMiddleware, DBFailClosedMiddleware, TokenAuthMiddleware
from hermes.branding import BRAND_DIR, BRAND_FILES
from hermes.brain_protocol import register_brain_protocol_routes
from hermes.source_protocol import register_source_protocol_routes
from hermes.label_gold import register_label_gold_routes
from hermes.event_store import (
    BodyTooLargeError,
    ConflictError,
    EventStore,
    NotFoundError,
    Principal,
    SensitiveRejectedError,
)
from hermes.proposal_protocol_v2 import (
    DEFAULT_PRINCIPAL_ADAPTER,
    ProposalTransition,
    ProposalUpdate,
    build_router as build_v2_router,
)
from hermes.scoped_auth import ScopedPrincipalRegistry
from hermes.config import HermesConfig
from hermes.exporter import ExportCompiler
from hermes.repository import HermesRepository
from hermes.status import StatusPublisher
from hermes.password_settings import save_login_password
from hermes.project_activity import ProjectActivity, project_page
from hermes.homebase import home_page
from hermes.academic import AcademicProjects
from hermes import academic_ui
from hermes.observatory import Observatory
from hermes.observatory_ui import observatory_page, fragments, project_overview
from hermes.review_notes import ReviewNotes
from hermes.editorial_relations import EditorialRelations
from hermes import workspace_relations
from hermes.workspace_settings import settings_page as workspace_settings_page
from hermes import workspace as experience_ui
from hermes.cassette import cassette_page
from hermes.orbit import orbit_page
from hermes.lane import assign_lane as _assign_lane
from hermes.knowledgebase import knowledge_tree_page as knowledge_page
from hermes.knowledge_detail import knowledge_detail_page
from hermes.knowledge_exploration import build_exploration
from hermes.gallerybase import gallery_detail_page, gallery_page
from hermes.templates import (
    dashboard_page,
    linuxdo_board_page,
    login_page,
    profile_page,
    proposal_lifecycle_page,
    resources_page,
    settings_page,
    vps_fleet_page,
    review_detail_page,
    security_page,
)


def create_app(
    *,
    repo: HermesRepository,
    sync_root: str | Path,
    config: HermesConfig | None = None,
    exporter: ExportCompiler | None = None,
) -> FastAPI:
    sync_root = Path(sync_root)
    config = config or HermesConfig(sync_root=sync_root, db_path=sync_root / "hermes.sqlite3")
    exporter = exporter or ExportCompiler(repo=repo, sync_root=sync_root)
    status_publisher = StatusPublisher(repo=repo, sync_root=sync_root)
    app = FastAPI(title="Brain")
    from hermes import proposal_followup
    proposal_followup.initialize(repo)
    review_notes = ReviewNotes(repo)
    editorial_relations = EditorialRelations(repo, review_notes)
    scoped_registry = (
        ScopedPrincipalRegistry(config.brain_scoped_tokens_file)
        if config.brain_scoped_tokens_file
        else None
    )

    @app.middleware("http")
    async def _no_store_html_responses(request: Request, call_next):
        response = await call_next(request)
        content_type = response.headers.get("content-type", "")
        if content_type.startswith("text/html"):
            response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
            response.headers["Pragma"] = "no-cache"
            response.headers["Expires"] = "0"
            if request.url.path.startswith("/opening"):
                response.headers["Content-Security-Policy"] = (
                    "default-src 'self'; script-src 'self' 'unsafe-inline' 'wasm-unsafe-eval'; style-src 'self'; "
                    "style-src-attr 'unsafe-inline'; worker-src 'self' blob:; "
                    "img-src 'self' data: blob:; connect-src 'self' blob:; object-src 'none'; "
                    "base-uri 'none'; form-action 'self'; frame-ancestors 'self'"
                )
        return response

    # -- auth helpers (must be defined before middleware) ----------------------
    if bool(config.auth_username) != bool(config.auth_password):
        raise ValueError("HERMES_USERNAME and HERMES_PASSWORD must be configured together")
    auth_enabled = bool(config.auth_token or config.auth_username)
    _AUTH_COOKIE = "hermes_auth"
    _session_secret: str = secrets.token_hex(16)  # random per startup for cookie signing

    def _valid_login(username: str, password: str) -> bool:
        """Check username/password against config."""
        if config.auth_username and config.auth_password:
            return username == config.auth_username and password == config.auth_password
        # Fallback: if only auth_token set, accept token as password with any username
        if config.auth_token:
            return password == config.auth_token
        return False

    def _make_cookie_value() -> str:
        """Generate a cookie value that proves successful auth."""
        payload = f"{_session_secret}:{config.auth_token or ''}:{config.auth_username or ''}"
        return hashlib.sha256(payload.encode()).hexdigest()

    def _has_valid_cookie(request: Request) -> bool:
        """Check if the request carries a valid auth cookie."""
        if not config.auth_token and not config.auth_username:
            return True  # auth disabled
        cookie_val = request.cookies.get(_AUTH_COOKIE)
        return cookie_val == _make_cookie_value()

    def _set_auth_cookie(response: Response, request: Request) -> Response:
        """Set the auth cookie on a response (login success)."""
        response.set_cookie(
            _AUTH_COOKIE,
            _make_cookie_value(),
            httponly=True,
            secure=request.url.scheme == "https",
            samesite="lax",
            max_age=86400 * 30,
            path="/",
        )
        return response

    # -- middleware stack (outermost first) ------------------------------------
    app.add_middleware(DBFailClosedMiddleware)
    if config.csrf_secret is not None or auth_enabled:
        app.add_middleware(CSRFMiddleware, auth_token=config.auth_token, csrf_secret=config.csrf_secret, scoped_registry=scoped_registry)
    if auth_enabled:
        app.add_middleware(TokenAuthMiddleware, auth_token=config.auth_token, auth_enabled=auth_enabled, session_cookie_value=_make_cookie_value(), scoped_registry=scoped_registry)

    # Stage v2 alongside schema=1, but keep it disabled by default. Enabling
    # requires a complete server-owned principal mapping; caller headers and
    # request bodies never select actor/workspace/project authority.
    if config.brain_v2_enabled:
        principal_adapter = DEFAULT_PRINCIPAL_ADAPTER
        if scoped_registry is not None:
            class _ScopedV2PrincipalAdapter:
                def authenticate(self, request: Request) -> Principal | None:
                    method = request.method.upper()
                    if request.url.path.startswith("/api/v2/brain/events"):
                        permission = "events:write" if method in {"POST", "PUT", "PATCH", "DELETE"} else "events:read"
                    elif request.url.path.startswith("/api/v2/brain/proposals"):
                        permission = (
                            "proposals:review"
                            if request.url.path.endswith("/transition") and method == "POST"
                            else "proposals:write"
                            if method in {"POST", "PUT", "PATCH", "DELETE"}
                            else "proposals:read"
                        )
                    else:
                        return None
                    return scoped_registry.authenticate(request, permission=permission)

            principal_adapter = _ScopedV2PrincipalAdapter()
        elif all((config.brain_v2_actor, config.brain_v2_workspace, config.brain_v2_project)):
            configured_principal = Principal(
                actor=config.brain_v2_actor or "",
                workspace=config.brain_v2_workspace or "",
                project=config.brain_v2_project or "",
            )

            class _ConfiguredPrincipalAdapter:
                def authenticate(self, request: Request) -> Principal:  # noqa: ARG002
                    return configured_principal

            principal_adapter = _ConfiguredPrincipalAdapter()

        class _BoundPrincipalAdapter:
            def __init__(self, principal: Principal) -> None:
                self._principal = principal

            def authenticate(self, request_context) -> Principal:  # noqa: ANN001, ARG002
                return self._principal

        def _v2_store_factory(principal: Principal) -> EventStore:
            return EventStore(config.db_path, principal=_BoundPrincipalAdapter(principal))

        app.include_router(
            build_v2_router(
                store_factory=_v2_store_factory,
                principal_adapter=principal_adapter,
            )
        )

        def _v2_ui_principal(request: Request) -> Principal:  # noqa: ARG001
            if not all(
                (config.brain_v2_actor, config.brain_v2_workspace, config.brain_v2_project)
            ):
                raise HTTPException(status_code=503, detail="V2 review scope unavailable")
            return Principal(
                actor=config.brain_v2_actor or "",
                workspace=config.brain_v2_workspace or "",
                project=config.brain_v2_project or "",
            )

        def _v2_ui_store(request: Request) -> EventStore:
            return EventStore(
                config.db_path,
                principal=_BoundPrincipalAdapter(_v2_ui_principal(request)),
            )

        async def _v2_review_payload(request: Request, model):
            try:
                payload = await request.json()
                return model.model_validate(payload)
            except Exception as exc:
                raise HTTPException(status_code=422, detail="invalid review payload") from exc

        @app.put("/api/review/v2/{proposal_id}")
        async def v2_review_update(request: Request, proposal_id: str) -> dict:
            dto = await _v2_review_payload(request, ProposalUpdate)
            store = _v2_ui_store(request)
            try:
                return store.update_proposal(
                    proposal_id=proposal_id,
                    expected_version=dto.expected_version,
                    lesson=dto.lesson,
                )
            except NotFoundError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except ConflictError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except BodyTooLargeError as exc:
                raise HTTPException(status_code=413, detail=str(exc)) from exc
            except SensitiveRejectedError as exc:
                raise HTTPException(status_code=422, detail="payload rejected by privacy gate") from exc
            finally:
                store.close()

        @app.post("/api/review/v2/{proposal_id}/transition")
        async def v2_review_transition(request: Request, proposal_id: str) -> dict:
            dto = await _v2_review_payload(request, ProposalTransition)
            store = _v2_ui_store(request)
            try:
                return store.transition_proposal(
                    proposal_id=proposal_id,
                    expected_version=dto.expected_version,
                    to_state=dto.to_state,
                    note=dto.note,
                )
            except NotFoundError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except ConflictError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except BodyTooLargeError as exc:
                raise HTTPException(status_code=413, detail=str(exc)) from exc
            except SensitiveRejectedError as exc:
                raise HTTPException(status_code=422, detail="payload rejected by privacy gate") from exc
            finally:
                store.close()

        @app.get("/v2-proposals", response_class=HTMLResponse, response_model=None)
        def v2_proposal_queue(request: Request) -> str:
            store = _v2_ui_store(request)
            try:
                proposals = store.list_current_proposals()
            finally:
                store.close()
            rows = "".join(
                "<li><a href='/proposals/{id}'>"
                "<strong>{state}</strong> · v{version} · {id}</a>"
                "<p>{lesson}</p></li>".format(
                    id=_html.escape(str(p["id"])),
                    state=_html.escape(str(p["workflow_state"])),
                    version=p["version"],
                    lesson=_html.escape(str(p.get("lesson") or "")),
                )
                for p in proposals
            )
            legacy_pending = repo.list_proposals_by_state("pending")
            rows += "".join(
                "<li><a href='/review/{id}'>"
                "<strong>pending</strong> · {id}</a>"
                "<p>{summary}</p></li>".format(
                    id=_html.escape(str(p.get("proposal_id") or "")),
                    summary=_html.escape(
                        str(
                            p.get("summary")
                            or p.get("suggested_memory")
                            or p.get("observation")
                            or ""
                        )
                    ),
                )
                for p in legacy_pending
            )
            if not rows:
                rows = "<li>No proposals awaiting review.</li>"
            return (
                "<!doctype html><meta charset='utf-8'><title>Proposals</title>"
                "<style>body{font:16px sans-serif;max-width:900px;margin:40px auto}"
                "li{margin:16px 0;padding:12px;border:1px solid #ccc}"
                "a{color:#245b8a}p{white-space:pre-wrap}</style>"
                "<h1>Proposal review</h1><p>Review, edit, accept or reject proposals here.</p>"
                f"<p><strong>{len(proposals) + len(legacy_pending)}</strong> proposals shown</p>"
                f"<ul>{rows}</ul>"
            )

        @app.get("/v2-proposals/{proposal_id}", response_class=HTMLResponse, response_model=None)
        def v2_proposal_detail(request: Request, proposal_id: str) -> str:
            store = _v2_ui_store(request)
            try:
                from hermes.event_store import NotFoundError
                try:
                    proposal = store.get_current_proposal(proposal_id)
                except NotFoundError as exc:
                    raise HTTPException(status_code=404, detail="proposal not found") from exc
            finally:
                store.close()
            pid = _html.escape(str(proposal["id"]))
            state = str(proposal["workflow_state"])
            version = int(proposal["version"])
            lesson = _html.escape(str(proposal.get("lesson") or ""))
            action = _html.escape(str(proposal.get("action") or ""))
            result = _html.escape(str(proposal.get("result") or ""))
            buttons = ""
            if state == "draft":
                buttons += "<button onclick=transition('ready')>Mark ready</button>"
            elif state == "ready":
                buttons += "<button onclick=transition('accepted')>Accept</button>"
                buttons += "<button onclick=transition('rejected')>Reject</button>"
            editor = ""
            if state == "draft":
                editor = (
                    f"<h2>Edit draft</h2><textarea id='lesson'>{lesson}</textarea>"
                    "<button onclick='saveLesson()'>Save draft</button>"
                )
            with repo._connect() as conn:
                current = proposal_followup.target(conn, 'v2', str(proposal['id']))
                evidence_panel = proposal_followup.review_panel(conn, 'v2', str(proposal['id']), current) if current else ''
            return (
                "<!doctype html><meta charset='utf-8'><title>V2 Proposal</title>"
                "<style>body{font:16px sans-serif;max-width:900px;margin:40px auto}"
                "textarea{display:block;width:100%;min-height:140px;margin:12px 0}"
                "button{margin:4px;padding:9px 14px}pre{white-space:pre-wrap}"
                "</style><p><a href='/proposals'>← Queue</a></p>"
                f"<h1>Proposal {pid}</h1><p>State: <strong>{_html.escape(state)}</strong> · v{version}</p>"
                f"<h2>Action</h2><pre>{action}</pre><h2>Result</h2><pre>{result}</pre>"
                f"<h2>Lesson</h2><pre id='lesson-preview'>{lesson}</pre>{editor}"
                f"<p id='status'></p><div>{buttons}</div>"
                f"{evidence_panel}"
                "<script>"
                f"const pid={str(proposal['id'])!r}, version={version};"
                "function show(x){document.getElementById('status').textContent=x;}"
                "function transition(to_state){fetch('/api/review/v2/'+pid+'/transition',"
                "{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({expected_version:version,to_state:to_state,note:'web review'})})"
                ".then(async r=>{let d=await r.json();if(!r.ok)throw Error(d.detail||'transition failed');location.reload()}).catch(e=>show(e.message));}"
                "function saveLesson(){let lesson=document.getElementById('lesson').value;fetch('/api/review/v2/'+pid,"
                "{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify({expected_version:version,lesson:lesson})})"
                ".then(async r=>{let d=await r.json();if(!r.ok)throw Error(d.detail||'save failed');location.reload()}).catch(e=>show(e.message));}"
                "</script>"
            )

    # -- login routes ----------------------------------------------------------

    def serve_brand_icon(request: Request):
        filename, media_type = BRAND_FILES[request.url.path]
        return FileResponse(
            BRAND_DIR / filename,
            media_type=media_type,
            headers={"Cache-Control": "public, max-age=86400"},
        )

    for icon_path in BRAND_FILES:
        app.add_api_route(icon_path, serve_brand_icon, methods=["GET", "HEAD"], include_in_schema=False)

    @app.get("/login", response_class=HTMLResponse, response_model=None)
    def login_get(request: Request):
        if not config.auth_token and not config.auth_username:
            return RedirectResponse("/", status_code=303)
        if _has_valid_cookie(request):
            return RedirectResponse("/", status_code=303)
        return login_page()

    @app.post("/login", response_class=HTMLResponse, response_model=None)
    def login_post(request: Request, username: str = Form(""), password: str = Form("")):
        if not config.auth_token and not config.auth_username:
            return RedirectResponse("/", status_code=303)
        if _valid_login(username, password):
            resp = RedirectResponse("/", status_code=303)
            return _set_auth_cookie(resp, request)
        return login_page(error="用户名或密码不正确。")

    @app.post("/logout")
    def logout():
        resp = RedirectResponse("/login", status_code=303)
        resp.delete_cookie(_AUTH_COOKIE)
        return resp

    @app.get("/logout", include_in_schema=False)
    def logout_get_not_allowed():
        raise HTTPException(status_code=405, detail="use POST to log out")

    # ------------------------------------------------------------------
    # JSON API endpoints (unchanged – tests depend on these)
    # ------------------------------------------------------------------

    def _experience_topic(node: dict) -> str:
        domain = str(node.get("domain") or "").lower()
        if domain in {"science", "research", "apa", "eqtl", "qtl", "biology"}:
            return "science"
        if domain in {"tech", "devops", "network", "engineering", "development"}:
            return "tech"
        return "general"

    def _experience_topic_counts() -> dict:
        result = {"science": 0, "tech": 0, "general": 0}
        for node in repo.list_knowledge_nodes(limit=5000):
            if node.stage != "deprecated":
                result[_experience_topic(_asdict(node))] += 1
        return result

    observatory = Observatory(repo, editorial_relations)
    academic = AcademicProjects(repo.db_path)
    academic.initialize()

    @app.get("/", response_class=HTMLResponse, response_model=None)
    @app.get("/overview", response_class=HTMLResponse, response_model=None)
    def project_home(request: Request, view: str = Query(default="academic", pattern=r"^(academic|all)$")):
        if auth_enabled and not _has_valid_cookie(request):
            return RedirectResponse("/login", status_code=303)
        if view == "all":
            return home_page(node_counts={}, chart_count=0, health_summary={}, observatory=observatory.snapshot())
        target = "/projects"
        if request.url.query:
            target += "?" + request.url.query
        return RedirectResponse(target, status_code=303)

    # Operator pages inherit the owner cookie / bearer middleware. Agent-scoped
    # tokens are intentionally not granted this cross-project listing.
    project_activity = ProjectActivity(config.db_path)

    @app.get("/projects", response_class=HTMLResponse)
    def project_index(q: str = Query(default="", max_length=200),
                      machine: str = Query(default="", max_length=128),
                      view: str = Query(default="academic", pattern=r"^(academic|all)$")):
        if view == "all":
            return observatory_page(observatory.snapshot(), mode="projects", query=q)
        return academic_ui.index_page(academic.snapshot(), machine=machine, query=q)

    @app.get("/locations", response_class=HTMLResponse)
    def academic_locations(q: str = Query(default="", max_length=200)):
        from hermes.academic import StorageLocations
        return academic_ui.locations_page(StorageLocations(repo.db_path).snapshot(), query=q)

    @app.get("/literature", response_class=HTMLResponse)
    def literature_search() -> str:
        return academic_ui.literature_page()

    @app.get("/start", response_class=HTMLResponse)
    def academic_practice() -> str:
        return academic_ui.practice_page()

    @app.get("/api/workspace/academic")
    def academic_data(response: Response):
        response.headers["Cache-Control"] = "no-store"
        return academic.snapshot()

    @app.get("/academic/projects/{key}", response_class=HTMLResponse)
    def academic_project(key: str, saved: str = "", write: bool = False, edit: str = Query(default="", max_length=64)):
        project = academic.project(key)
        if project is None:
            raise HTTPException(status_code=404, detail="project not found")
        message = {"draft": "已存为草稿。", "recorded": "步骤已保存。", "1": "已保存。"}.get(saved, "")
        return academic_ui.project_page(project, message=message, write=write, edit=edit)

    @app.get("/academic/projects/{key}/evidence/{identity}/{version}", response_class=HTMLResponse)
    def academic_evidence(key: str, identity: str, version: int):
        event = academic.evidence(key, identity, version)
        if event is None:
            raise HTTPException(status_code=404, detail="evidence not found in project")
        return academic_ui.evidence_page(academic.project(key), event)

    @app.post("/academic/projects/{key}/steps", response_class=HTMLResponse)
    def academic_save_step(key: str, title: str = Form(..., max_length=160),
                           input_text: str = Form(default="", max_length=4000),
                           operation_text: str = Form(default="", max_length=4000),
                           output_text: str = Form(default="", max_length=4000),
                           version_note: str = Form(default="", max_length=4000),
                           note: str = Form(default="", max_length=4000),
                           replaces: str = Form(default="", max_length=128),
                           state: str = Form(default="draft", max_length=20)):
        if academic.project(key) is None:
            raise HTTPException(status_code=404, detail="project not found")
        automatic_state = state == "auto"
        if automatic_state:
            complete = all(value.strip() for value in (input_text, operation_text, output_text, version_note))
            state = "recorded" if complete else "draft"
        try:
            academic.save_step(key, title=title, input_text=input_text, operation_text=operation_text,
                               output_text=output_text, version_note=version_note, note=note,
                               state=state, replaces=replaces or None)
        except ValueError as exc:
            return HTMLResponse(academic_ui.project_page(academic.project(key), message=str(exc),
                unsaved=dict(id=replaces, title=title, input_text=input_text, operation_text=operation_text,
                             output_text=output_text, version_note=version_note, note=note)), status_code=422)
        return RedirectResponse(f"/academic/projects/{key}?saved={state if automatic_state else '1'}", status_code=303)

    @app.get("/api/workspace/observatory")
    def observatory_data(response: Response):
        response.headers["Cache-Control"] = "no-store"
        return observatory.snapshot()

    @app.get("/api/workspace/observatory/view", response_class=HTMLResponse)
    def observatory_fragment(
        mode: str = Query(default="home", pattern=r"^(home|projects|project)$"),
        key: str = Query(default="", max_length=100),
        q: str = Query(default="", max_length=200),
    ):
        data = observatory.snapshot()
        if mode == "project":
            project = next((p for p in data["projects"] if p["key"] == key), None)
            if project is None:
                raise HTTPException(status_code=404, detail="project not found")
            body = project_overview(project)
        else:
            body = fragments(data, mode=mode, query=q)
        return HTMLResponse('<div data-ob-content>' + body + '</div>', headers={"Cache-Control": "no-store"})

    @app.get("/api/projects")
    def project_index_data():
        return {"projects": project_activity.projects()}

    def _project_timeline(key: str, q: str, agent: str, status: str, offset: int):
        data = project_activity.timeline(key, query=q, agent=agent, status=status, offset=offset)
        if data is None:
            raise HTTPException(status_code=404, detail="project not found")
        return data

    @app.get("/api/projects/{key}/activity")
    def project_timeline_data(
        key: str, q: str = Query(default="", max_length=200),
        agent: str = Query(default="", max_length=128),
        status: str = Query(default="", pattern=r"^(|completed|failed|timeout)$"),
        offset: int = Query(default=0, ge=0, le=1000000),
    ):
        return _project_timeline(key, q, agent, status, offset)

    @app.get("/projects/{key}", response_class=HTMLResponse)
    def project_history(
        key: str, q: str = Query(default="", max_length=200),
        agent: str = Query(default="", max_length=128),
        status: str = Query(default="", pattern=r"^(|completed|failed|timeout)$"),
        offset: int = Query(default=0, ge=0, le=1000000),
    ):
        overview = next((p for p in observatory.snapshot()["projects"] if p["key"] == key), None)
        return project_page(_project_timeline(key, q, agent, status, offset),
                            query=q, agent=agent, status=status, overview=overview)

    app.mount("/workspace-assets", StaticFiles(directory=Path(__file__).with_name("workspace_assets")), name="workspace-assets")

    opening_dir = Path(__file__).with_name("opening")
    if opening_dir.is_dir():
        app.mount("/opening", StaticFiles(directory=opening_dir, html=True), name="opening")

    @app.get("/design/cassette", response_class=HTMLResponse, response_model=None)
    def cassette_design_page(request: Request) -> str | RedirectResponse:
        """Isolated candidate: new IA and visual system, existing home remains untouched."""
        if auth_enabled and not _has_valid_cookie(request):
            return RedirectResponse("/login", status_code=303)
        try:
            node_counts = repo.count_knowledge_nodes_by_stage()
        except Exception:
            node_counts = {"draft": 0, "refined": 0, "verified": 0, "canonized": 0, "deprecated": 0}
        try:
            proposal_counts = repo.counts_by_state()
        except Exception:
            proposal_counts = {"pending": 0}
        try:
            knowledge_health = repo.knowledge_health_report()
        except Exception:
            knowledge_health = {}
        try:
            lifecycle_overview = repo.proposal_lifecycle_overview(limit=12)
        except Exception:
            lifecycle_overview = {}
        try:
            pending_proposals = repo.list_proposals_by_state("pending")[:5]
        except Exception:
            pending_proposals = []
        try:
            all_proposals = repo.list_proposals_ordered()
        except Exception:
            all_proposals = []
        linuxdo_board = {}
        board_path = Path.home() / "self/knowledge/daily-learnings/linuxdo-board.json"
        if board_path.exists():
            try:
                linuxdo_board = json.loads(board_path.read_text(encoding="utf-8"))
            except Exception:
                linuxdo_board = {"fetch_errors": ["failed to read board json"], "items": []}
        return cassette_page(
            node_counts=node_counts,
            proposal_counts=proposal_counts,
            knowledge_health=knowledge_health,
            lifecycle_overview=lifecycle_overview,
            pending_proposals=pending_proposals,
            all_proposals=all_proposals,
            linuxdo_board=linuxdo_board,
        )

    @app.get("/design/orbit", response_class=HTMLResponse, response_model=None)
    def orbit_design_page(request: Request) -> str | RedirectResponse:
        """Isolated candidate: Orbit void/daybreak visual system, wired to real Brain data."""
        if auth_enabled and not _has_valid_cookie(request):
            return RedirectResponse("/login", status_code=303)
        theme = request.query_params.get("theme", "void")
        try:
            node_counts = repo.count_knowledge_nodes_by_stage()
        except Exception:
            node_counts = {"draft": 0, "refined": 0, "verified": 0, "canonized": 0, "deprecated": 0}
        try:
            knowledge_health = repo.knowledge_health_report()
        except Exception:
            knowledge_health = {}
        try:
            pending_proposals = repo.list_proposals_by_state("pending")
        except Exception:
            pending_proposals = []
        try:
            all_proposals = repo.list_proposals_ordered()
        except Exception:
            all_proposals = []
        try:
            lifecycle_overview = repo.proposal_lifecycle_overview(limit=12)
            thought_chains = lifecycle_overview.get("thought_chains", [])
        except Exception:
            thought_chains = []
        try:
            with repo._connect() as connection:
                daily_rows = connection.execute(
                    "SELECT substr(inserted_at,1,10) AS d, COUNT(*) AS c FROM proposals GROUP BY d ORDER BY d DESC LIMIT 8"
                ).fetchall()
                daily_proposal_counts = [dict(r) for r in daily_rows]
        except Exception:
            daily_proposal_counts = []
        try:
            fleet_data = vps_fleet_api()
            fleet_summary = fleet_data.get("summary", {})
        except Exception:
            fleet_summary = {}
        linuxdo_board = {}
        board_path = Path.home() / "self/knowledge/daily-learnings/linuxdo-board.json"
        if board_path.exists():
            try:
                linuxdo_board = json.loads(board_path.read_text(encoding="utf-8"))
            except Exception:
                linuxdo_board = {"fetch_errors": ["failed to read board json"], "items": []}
        return orbit_page(
            theme=theme,
            node_counts=node_counts,
            knowledge_health=knowledge_health,
            pending_proposals=pending_proposals,
            all_proposals=all_proposals,
            thought_chains=thought_chains,
            daily_proposal_counts=daily_proposal_counts,
            fleet_summary=fleet_summary,
            linuxdo_board=linuxdo_board,
        )

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    def _get_next_proposal_id(repo: HermesRepository, state: str, current_id: str) -> str:
        """Get the next proposal ID in the same state queue after the current one."""
        if state == "all":
            proposals = repo.list_proposals_ordered()
        else:
            proposals = repo.list_proposals_by_state(state)
        ids = [str(p.get("proposal_id", "")) for p in proposals]
        try:
            idx = ids.index(current_id)
            if idx + 1 < len(ids):
                return ids[idx + 1]
        except ValueError:
            pass
        return ""

    def _sync_proposal_to_agent(proposal: dict, repo: HermesRepository) -> bool:
        """Sync approved proposal's suggested_memory to agent-accessible context."""
        from hermes.runtime import sync_proposal_to_brain_context
        pid = str(proposal.get("proposal_id", ""))
        return sync_proposal_to_brain_context(proposal, pid, repo=repo)

    @app.get("/api/workspace/relationships")
    def editorial_relationship_summary():
        snapshot = editorial_relations.snapshot()
        return {"topics": list(snapshot["topics"].values()), "relationships": snapshot["edges"],
                "stale": snapshot["stale"],
                "memberships": [{"entity_type": kind, "entity_id": identity, "topic": item["topic"]}
                                for (kind, identity), item in snapshot["entities"].items() if item.get("topic")]}

    @app.get("/api/workspace/reviews")
    def editorial_review_summary():
        items = review_notes.attach("proposal", repo.list_proposals_by_state("pending"))
        return {"pending": len(items), "reviewed": sum(bool(p["editorial_review"]) for p in items),
                "items": [{"proposal_id": p["proposal_id"], "review": p["editorial_review"],
                           "review_outdated": p["review_outdated"]} for p in items]}

    @app.get("/api/review/pending")
    def review_pending() -> dict[str, object]:
        return {"items": repo.list_proposals_by_state("pending")}

    @app.get("/api/review/{proposal_id}")
    def review_detail(proposal_id: str) -> dict[str, object]:
        try:
            return repo.get_proposal(proposal_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="proposal not found") from exc

    @app.put("/api/review/{proposal_id}/edit")
    async def edit_proposal(proposal_id: str, request: Request) -> dict[str, object]:
        """Validate and save the structured proposal fields before review."""
        from hermes.brain_protocol import VALID_CATEGORIES, VALID_RISKS
        from hermes.ingest import _compute_semantic_hash, _is_garbage_content
        from hermes.sensitive import SensitiveContentError, default_gate
        from hermes.weight import compute_weight

        try:
            current = repo.get_proposal(proposal_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="proposal not found") from exc
        if str(current.get("state")) not in {"pending", "approved_db_only"}:
            raise HTTPException(status_code=409, detail="only reviewable proposals can be edited")
        try:
            body = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail="invalid JSON body") from exc
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="JSON body must be an object")

        field_names = (
            "project_key", "category", "risk_level", "domain", "summary",
            "observation", "why_it_matters", "suggested_memory", "scope", "evidence",
        )
        values: dict[str, str | int | float | None] = {
            name: str(body.get(name, "")).strip() for name in field_names
        }
        for name in (
            "project_key", "category", "risk_level", "summary", "observation",
            "why_it_matters", "suggested_memory", "scope", "evidence",
        ):
            if not values[name]:
                raise HTTPException(status_code=422, detail=f"{name} is required")
        if values["category"] not in VALID_CATEGORIES:
            raise HTTPException(status_code=422, detail=f"category must be one of {sorted(VALID_CATEGORIES)}")
        if values["risk_level"] not in VALID_RISKS:
            raise HTTPException(status_code=422, detail=f"risk_level must be one of {sorted(VALID_RISKS)}")
        for name in ("summary", "observation", "why_it_matters", "suggested_memory"):
            if _is_garbage_content(values[name]):
                raise HTTPException(status_code=422, detail=f"{name} is too short or invalid")
        try:
            default_gate().check(values, field="proposal_edit")
        except SensitiveContentError as exc:
            raise HTTPException(status_code=422, detail="sensitive_content_detected") from exc

        canonical = "\n\n".join(
            f"## {heading}\n{values[key]}"
            for heading, key in (
                ("Summary", "summary"),
                ("Observation", "observation"),
                ("Why it matters", "why_it_matters"),
                ("Suggested durable memory", "suggested_memory"),
                ("Scope", "scope"),
                ("Evidence", "evidence"),
            )
        )
        semantic_hash = _compute_semantic_hash(canonical)
        duplicate_of = repo.find_by_semantic_hash(semantic_hash)
        if duplicate_of == proposal_id:
            duplicate_of = None
        values.update(
            {
                "semantic_hash": semantic_hash,
                "semantic_duplicate_of": duplicate_of,
                "weight": compute_weight(
                    category=values["category"], risk_level=values["risk_level"]
                ),
            }
        )
        updated = repo.update_proposal_content(proposal_id, values)
        status_publisher.publish()
        return {"proposal_id": proposal_id, "state": str(updated["state"]), "saved": True}

    @app.post("/api/review/{proposal_id}/approve-db-only")
    def approve_db_only(proposal_id: str, state: str = Query(default="pending")) -> dict[str, str]:
        repo.transition_state(proposal_id, "approved_db_only")
        status_publisher.publish()
        next_id = _get_next_proposal_id(repo, state, proposal_id)
        return {"proposal_id": proposal_id, "state": "approved_db_only", "next_id": next_id}

    @app.post("/api/review/{proposal_id}/approve-for-export")
    def approve_for_export(proposal_id: str, state: str = Query(default="pending")) -> dict[str, str]:
        proposal = repo.get_proposal(proposal_id)
        repo.transition_state(proposal_id, "approved_for_export")
        if proposal["project_key"] == "global" or proposal["scope"] == "global":
            exporter.build_global_export()
            exporter.build_claude_md_export()
        else:
            exporter.build_project_export(str(proposal["project_key"]))
        # Sync approved knowledge to agent memory
        _sync_proposal_to_agent(proposal, repo)
        status_publisher.publish()
        next_id = _get_next_proposal_id(repo, state, proposal_id)
        return {"proposal_id": proposal_id, "state": "approved_for_export", "next_id": next_id}

    @app.post("/api/review/{proposal_id}/promote-to-export")
    def promote_to_export(proposal_id: str, state: str = Query(default="pending")) -> dict[str, str]:
        """Promote an approved_db_only proposal to approved_for_export."""
        proposal = repo.get_proposal(proposal_id)
        if proposal["state"] != "approved_db_only":
            raise HTTPException(status_code=409, detail=f"Cannot promote from state '{proposal['state']}', only from 'approved_db_only'")
        repo.transition_state(proposal_id, "approved_for_export")
        if proposal["project_key"] == "global" or proposal["scope"] == "global":
            exporter.build_global_export()
            exporter.build_claude_md_export()
        else:
            exporter.build_project_export(str(proposal["project_key"]))
        # Sync approved knowledge to agent memory
        _sync_proposal_to_agent(proposal, repo)
        status_publisher.publish()
        next_id = _get_next_proposal_id(repo, state, proposal_id)
        return {"proposal_id": proposal_id, "state": "approved_for_export", "next_id": next_id}

    @app.post("/api/review/{proposal_id}/reject")
    def reject(proposal_id: str, state: str = Query(default="pending")) -> dict[str, str]:
        repo.transition_state(proposal_id, "rejected")
        status_publisher.publish()
        next_id = _get_next_proposal_id(repo, state, proposal_id)
        return {"proposal_id": proposal_id, "state": "rejected", "next_id": next_id}

    # ------------------------------------------------------------------
    # Proposal submission endpoint (for remote agents)
    # ------------------------------------------------------------------

    @app.post("/api/proposals/submit")
    async def submit_proposal(request: Request) -> JSONResponse:
        """Accept a proposal .md file from a remote agent.

        Body can be either:
        - JSON: {"content": "<full .md content>", "filename": "optional-name.md"}
        - Plain text: the raw .md content (Content-Type: text/markdown or text/plain)

        The file is written to the proposals inbox, then pre-validated:
        - Checks for semantic duplicates of existing proposals.
        - Validates evidence section and required structure.
        - Returns detailed feedback so remote agents know whether the
          proposal was accepted, rejected (and why), or is a duplicate.
        """
        import json as _json
        import uuid

        content_type = request.headers.get("content-type", "")
        content = ""
        filename = ""

        if "application/json" in content_type:
            body = await request.json()
            content = body.get("content", "")
            filename = body.get("filename", "")
        else:
            raw = await request.body()
            content = raw.decode("utf-8")

        if not content.strip():
            raise HTTPException(status_code=400, detail="empty proposal content")

        # Sanitize filename — prevent path traversal
        safe_filename = Path(filename).name  # strips any directory components
        if not safe_filename or safe_filename.startswith("."):
            safe_filename = f"{uuid.uuid4()}.md"

        # Ensure .md extension
        if not safe_filename.endswith(".md"):
            safe_filename += ".md"

        # Write to inbox
        proposals_dir = sync_root / "inbox" / "proposals"
        proposals_dir.mkdir(parents=True, exist_ok=True)
        filepath = proposals_dir / safe_filename
        filepath.write_text(content, encoding="utf-8")

        # ── Pre-validate: parse, check duplicates, validate evidence ──
        result: dict[str, object] = {"filename": safe_filename, "file_written": True}

        try:
            from hermes.proposals import load_front_matter
            from hermes.ingest import _parse_sections, _compute_semantic_hash
            from hermes.evidence import validate_evidence

            front_matter, body_text = load_front_matter(filepath)
            proposal_id = str(front_matter["proposal_id"])

            result["proposal_id"] = proposal_id

            # Check exact duplicate (same proposal_id)
            if repo.has_proposal(proposal_id):
                stored = repo.get_proposal(proposal_id)
                result["status"] = "duplicate"
                result["existing_state"] = str(stored["state"])
                result["existing_summary"] = str(stored["summary"])
                result["message"] = (
                    f"Proposal {proposal_id} already exists (state: {stored['state']}). "
                    f"Review at /api/review/{proposal_id}"
                )
                filepath.unlink(missing_ok=True)
                return JSONResponse(status_code=409, content=result)

            # Parse and validate sections
            sections = _parse_sections(body_text)

            # Check semantic duplicate (different proposal_id, same content)
            semantic_hash = _compute_semantic_hash(body_text)
            duplicate_of = repo.find_by_semantic_hash(semantic_hash, excluding=proposal_id)
            if duplicate_of:
                existing = repo.get_proposal(duplicate_of)
                result["status"] = "duplicate"
                result["existing_proposal_id"] = duplicate_of
                result["existing_state"] = str(existing["state"])
                result["existing_summary"] = str(existing["summary"])
                result["message"] = (
                    f"Proposal is a semantic duplicate of {duplicate_of} "
                    f"(state: {existing['state']}). Review at /api/review/{duplicate_of}"
                )
                filepath.unlink(missing_ok=True)
                return JSONResponse(status_code=409, content=result)

            # All validations passed
            result["status"] = "validated"
            result["category"] = front_matter.get("category", "unknown")
            result["risk_level"] = front_matter.get("risk_level", "unknown")
            result["summary"] = sections.get("Summary", "")
            result["message"] = "Proposal is valid and will be ingested on next watch cycle."
            return JSONResponse(status_code=202, content=result)

        except ValueError as exc:
            # Validation failure is not a queued proposal. Remove the inbox
            # file so the watcher cannot retry a payload already known invalid.
            filepath.unlink(missing_ok=True)
            result["status"] = "rejected"
            result["file_written"] = False
            result["reason"] = str(exc)
            result["message"] = f"Proposal rejected by validation: {exc}"
            return JSONResponse(status_code=422, content=result)
        except Exception as exc:
            # Unexpected parse error — file written but couldn't pre-validate.
            # The watch cycle will retry, so this isn't fatal.
            result["status"] = "accepted"
            result["message"] = (
                f"Proposal written to inbox but pre-validation failed "
                f"(will retry on watch cycle): {exc}"
            )
            return JSONResponse(status_code=202, content=result)

    # ------------------------------------------------------------------
    # Export file endpoints
    # ------------------------------------------------------------------

    @app.get("/exports/projects/{file_name}", response_class=PlainTextResponse)
    def get_project_export(file_name: str) -> str:
        base_dir = (sync_root / "exports" / "projects").resolve()
        path = (base_dir / file_name).resolve()
        if not str(path).startswith(str(base_dir) + os.sep) and path != base_dir:
            raise HTTPException(status_code=403, detail="access denied")
        if not path.exists():
            raise HTTPException(status_code=404, detail="export not found")
        return path.read_text(encoding="utf-8")

    @app.get("/exports/global/{file_name}", response_class=PlainTextResponse)
    def get_global_export(file_name: str) -> str:
        base_dir = (sync_root / "exports" / "global").resolve()
        path = (base_dir / file_name).resolve()
        if not str(path).startswith(str(base_dir) + os.sep) and path != base_dir:
            raise HTTPException(status_code=403, detail="access denied")
        if not path.exists():
            raise HTTPException(status_code=404, detail="export not found")
        return path.read_text(encoding="utf-8")

    @app.get("/status.md", response_class=PlainTextResponse)
    def get_status() -> str:
        path = status_publisher.publish()
        return path.read_text(encoding="utf-8")

    # ------------------------------------------------------------------
    # V2 Knowledge API endpoints
    # ------------------------------------------------------------------

    # -- rate limiter for record-query (anti-metric-poisoning) -----------------
    _record_query_cooldown: dict[str, float] = {}  # key -> last_hit_epoch
    _RECORD_QUERY_COOLDOWN_SECS = 2.0  # min interval per agent+host combo

    @app.post("/api/knowledge/record-query")
    async def record_query(request: Request) -> dict:
        """Record a knowledge query for retrieval tracking.

        Accepts Form data (legacy) or JSON body (v3):
        {
            "query": "search terms",
            "agent": "hermes-cli",
            "session_id": "20260630_...",
            "scope_level": "project",
            "scope_key": "hermes",
            "limit": 5
        }
        """
        # Parse body - support both Form and JSON
        content_type = request.headers.get("content-type", "")
        if "application/json" in content_type:
            body = await request.json()
            query = str(body.get("query", ""))
            agent = str(body.get("agent", "unknown"))
            host = str(body.get("host", "unknown"))
            session_id = str(body.get("session_id", ""))
            try:
                limit = int(body.get("limit", 10))
            except (TypeError, ValueError) as exc:
                raise HTTPException(status_code=400, detail="limit must be an integer") from exc
            if not 1 <= limit <= 100:
                raise HTTPException(status_code=400, detail="limit must be between 1 and 100")
        else:
            form = await request.form()
            query = str(form.get("query", ""))
            agent = str(form.get("agent", "unknown"))
            host = str(form.get("host", "unknown"))
            session_id = str(form.get("session_id", ""))
        """Record a knowledge query for retrieval tracking.

        Called by authenticated Brain clients and scoped agents.
        Increments retrieval_count for knowledge nodes matching the query.
        Rate-limited to 1 request per 2s per agent+host key.
        """
        # Rate limit check
        import time as _time
        agent_clean = (agent or "unknown").strip()
        host_clean = (host or "unknown").strip()
        rl_key = f"{agent_clean}:{host_clean}"
        now = _time.monotonic()
        last = _record_query_cooldown.get(rl_key, 0.0)
        if now - last < _RECORD_QUERY_COOLDOWN_SECS:
            return {"updated": 0, "error": "rate_limited", "retry_after": _RECORD_QUERY_COOLDOWN_SECS}
        _record_query_cooldown[rl_key] = now
        # Evict stale keys periodically (prevent unbounded growth)
        if len(_record_query_cooldown) > 1000:
            cutoff = now - _RECORD_QUERY_COOLDOWN_SECS * 60
            stale = [k for k, v in _record_query_cooldown.items() if v < cutoff]
            for k in stale:
                del _record_query_cooldown[k]

        if not query or not query.strip():
            return {"updated": 0, "query": query}
        try:
            event = repo.record_retrieval_for_query(
                query=query.strip(),
                agent=agent_clean,
                host=host_clean,
                session_id=session_id,
            )
            return {"updated": event["updated"], "event_id": event["event_id"], "node_ids": event["node_ids"], "query": query[:100]}
        except Exception as exc:
            print(f"[brain.record-query] FAILED: {exc}", flush=True)
            return {"updated": 0, "error": str(exc)}

    @app.post("/api/knowledge/{node_id}/outcome")
    async def record_outcome(node_id: str, request: Request) -> dict:
        """Record an outcome (success/failure) for a knowledge node.

        Body: {"success": true/false, "note": "optional explanation"}
        """
        body = await request.json()
        success = bool(body.get("success", True))
        note = str(body.get("note", ""))
        event_id = body.get("event_id")
        event_id = str(event_id) if event_id else None
        node = repo.get_knowledge_node(node_id)
        if node is None:
            raise HTTPException(status_code=404, detail="node not found")
        ok = repo.record_outcome(node_id, success=success, note=note, event_id=event_id)
        updated = repo.get_knowledge_node(node_id)
        event = repo.get_retrieval_event(event_id) if event_id else None
        return {
            "node_id": node_id,
            "recorded": ok,
            "event_id": event_id,
            "event_outcome_recorded": bool(event and event.outcome_recorded_at),
            "outcome_count": updated.outcome_count if updated else 0,
            "confidence": updated.confidence if updated else 0,
        }

    @app.post("/api/knowledge/outcome")
    async def record_outcome_v3(request: Request) -> dict:
        """Record per-memory outcomes for a retrieval event (v3 protocol).

        Body: {
            "retrieval_log_id": "uuid-from-record-query",
            "outcomes": [
                {
                    "memory_id": "node-uuid",
                    "used": true,
                    "helpfulness": "helpful",
                    "user_validated": null,
                    "task_success": "success"
                }
            ]
        }
        """
        body = await request.json()
        retrieval_log_id = str(body.get("retrieval_log_id", ""))
        outcomes = body.get("outcomes", [])
        if not retrieval_log_id:
            raise HTTPException(status_code=400, detail="retrieval_log_id is required")
        if not isinstance(outcomes, list) or not outcomes:
            raise HTTPException(status_code=400, detail="outcomes must be a non-empty list")

        recorded = repo.record_outcome_v3(retrieval_log_id, outcomes)
        return {
            "recorded": recorded,
            "retrieval_log_id": retrieval_log_id,
        }

    @app.get("/api/knowledge/graph")
    def knowledge_graph(limit: int = Query(default=200, ge=1, le=500)) -> dict:
        """Return nodes and edges for the knowledge graph visualization (v3)."""
        return repo.get_knowledge_graph(limit=limit)

    @app.get("/api/knowledge/top")
    def knowledge_top(limit: int = Query(default=10, le=50)) -> list[dict]:
        """Return top knowledge nodes by composite signal score."""
        nodes = repo.top_knowledge_nodes(limit=limit)
        return [
            {
                "id": n.id,
                "summary": n.summary[:120],
                "category": n.category,
                "domain": n.domain,
                "stage": n.stage,
                "confidence": n.confidence,
                "retrieval_count": n.retrieval_count,
                "outcome_count": n.outcome_count,
            }
            for n in nodes
        ]

    @app.get("/api/knowledge/stats")
    def knowledge_stats() -> dict:
        """Return comprehensive knowledge stats including outcome metrics."""
        return repo.knowledge_stats_full()

    @app.get("/api/knowledge/embeddings")
    def knowledge_embeddings() -> dict:
        """Return persisted embedding coverage and provider readiness."""
        return repo.embedding_status()

    @app.get("/api/knowledge/pipeline")
    def knowledge_pipeline() -> dict:
        """Return Proposal→Knowledge automation and vector coverage."""
        return {
            "proposals": repo.proposal_sync_status(),
            "embeddings": repo.embedding_status(),
        }

    @app.get("/api/knowledge/health")
    def knowledge_health() -> dict:
        """Return comprehensive health signals (v3): pending, conflicts, quarantined, stale, dirty."""
        return repo.knowledge_health_report()

    @app.get("/api/knowledge/list")
    def knowledge_list(
        stage: str | None = None,
        category: str | None = None,
        domain: str | None = None,
        limit: int = Query(default=50, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
    ) -> list[dict]:
        """List knowledge nodes with optional filters."""
        nodes = repo.list_knowledge_nodes(
            stage=stage, category=category, domain=domain,
            limit=limit, offset=offset,
        )
        return [
            {
                "id": n.id,
                "summary": n.summary[:120],
                "category": n.category,
                "domain": n.domain,
                "stage": n.stage,
                "confidence": n.confidence,
                "source": n.source,
                "created_at": n.created_at,
                "supersedes": n.supersedes,
                "retrieval_count": n.retrieval_count,
                "last_used_at": n.last_used_at,
                "outcome_count": n.outcome_count,
                "last_outcome_at": n.last_outcome_at,
                "correction_count": n.correction_count,
            }
            for n in nodes
        ]

    @app.get("/api/knowledge/{node_id}")
    def knowledge_detail(node_id: str) -> dict:
        """Get full details of a knowledge node including thought chains."""
        node = repo.get_knowledge_node(node_id)
        if node is None:
            raise HTTPException(status_code=404, detail="node not found")
        chains = repo.get_thought_chains(node_id)
        children = repo.find_children(node_id)
        return {
            "node": {
                "id": node.id,
                "parent_id": node.parent_id,
                "content": node.content,
                "summary": node.summary,
                "category": node.category,
                "domain": node.domain,
                "stage": node.stage,
                "operation": node.operation,
                "confidence": node.confidence,
                "source": node.source,
                "evidence": node.evidence,
                "supersedes": node.supersedes,
                "merged_from": node.merged_from,
                "contradicts": node.contradicts,
                "verified_by": node.verified_by,
                "created_at": node.created_at,
                "refined_at": node.refined_at,
                "verified_at": node.verified_at,
                "deprecated_at": node.deprecated_at,
                "retrieval_count": node.retrieval_count,
                "last_used_at": node.last_used_at,
                "correction_count": node.correction_count,
                "outcome_count": node.outcome_count,
                "last_outcome_at": node.last_outcome_at,
            },
            "thought_chains": [
                {
                    "id": tc.id,
                    "action": tc.action,
                    "reasoning": tc.reasoning,
                    "decision": tc.decision,
                    "confidence": tc.confidence_in_decision,
                    "created_at": tc.created_at,
                }
                for tc in chains
            ],
            "children_count": len(children),
        }

    @app.post("/api/knowledge/integrate")
    async def knowledge_integrate(request: Request) -> dict:
        """Integrate new knowledge into the knowledge tree via API."""
        from hermes.integrate import integrate as _integrate
        body = await request.json()
        content = body.get("content", "")
        if not content:
            raise HTTPException(status_code=400, detail="content is required")
        from hermes.environment_scope import context
        try:
            environment = context(body.get('environment'))
        except ValueError as error:
            raise HTTPException(status_code=400,detail=str(error)) from error
        result = _integrate(
            content=content,
            source=body.get("source", "api"),
            category=body.get("category", "fact"),
            domain=_assign_lane(hinted=body.get("domain", ""), text=content),
            parent_id=body.get("parent_id"),
            evidence=body.get("evidence"),
            repo=repo,
            environment=environment,
        )
        return {
            "action": result.action,
            "node_id": result.node_id,
            "stage": result.stage,
            "confidence": result.confidence,
            "merged_from": result.merged_from,
            "superseded": result.superseded,
            "message": f"{result.action.replace('_', ' ').title()}: {result.node_id[:8]}… (stage={result.stage})",
        }

    @app.post("/api/knowledge/{node_id}/stage")
    async def knowledge_update_stage(node_id: str, request: Request) -> dict:
        """Update a knowledge node's stage (promote/demote)."""
        node = repo.get_knowledge_node(node_id)
        if node is None:
            raise HTTPException(status_code=404, detail="node not found")
        try:
            body = await request.json()
        except Exception:
            body = {}
        new_stage = body.get("stage")
        if new_stage not in ("draft", "refined", "verified", "canonized", "deprecated"):
            raise HTTPException(status_code=400, detail=f"invalid stage: {new_stage}")
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).isoformat()
        update_fields = {"stage": new_stage}
        if new_stage == "refined":
            update_fields["refined_at"] = now
        elif new_stage == "verified":
            update_fields["verified_at"] = now
        elif new_stage == "deprecated":
            update_fields["deprecated_at"] = now
        repo.update_knowledge_node(node_id, **update_fields)
        # Recompute confidence after stage change
        from hermes.integrate import recompute_confidence
        updated_node = repo.get_knowledge_node(node_id)
        if updated_node:
            new_conf = recompute_confidence(updated_node, repo)
            repo.update_knowledge_node(node_id, confidence=new_conf)
        return {"node_id": node_id, "stage": new_stage}

    @app.patch("/api/knowledge/{node_id}")
    async def knowledge_patch_node(node_id: str, request: Request) -> dict:
        """Edit summary, content, category, or domain of a knowledge node."""
        node = repo.get_knowledge_node(node_id)
        if node is None:
            raise HTTPException(status_code=404, detail="node not found")
        try:
            body = await request.json()
        except Exception:
            body = {}
        editable = {"summary", "content", "category", "domain"}
        updates = {k: v for k, v in body.items() if k in editable and v is not None}
        if not updates:
            raise HTTPException(status_code=400, detail="no editable fields provided")
        repo.update_knowledge_node(node_id, **updates)
        updated = repo.get_knowledge_node(node_id)
        return {"node_id": node_id, "updated_fields": list(updates.keys()), "summary": updated.summary, "domain": updated.domain}

    @app.post("/api/knowledge/{node_id}/merge/{source_id}")
    async def knowledge_merge_nodes(node_id: str, source_id: str) -> dict:
        """Merge source_id into node_id. Source gets deprecated, target gets content merged."""
        from datetime import datetime, timezone
        from hermes.repository import ThoughtChain
        import json as _json
        import uuid

        target = repo.get_knowledge_node(node_id)
        source = repo.get_knowledge_node(source_id)
        if not target:
            raise HTTPException(status_code=404, detail=f"target node {node_id} not found")
        if not source:
            raise HTTPException(status_code=404, detail=f"source node {source_id} not found")
        now = datetime.now(timezone.utc).isoformat()

        # Merge content
        merged_content = (target.content + "\n\n---\n(Merged from " + source_id[:8] + "…)\n" + source.content)
        merged_summary = target.summary
        merged_from = _json.loads(target.merged_from or "[]") + [source_id]
        repo.update_knowledge_node(
            node_id,
            content=merged_content,
            summary=merged_summary,
            merged_from=_json.dumps(merged_from),
            stage="refined",
            refined_at=now,
        )

        # Deprecate source
        repo.update_knowledge_node(source_id, stage="deprecated", deprecated_at=now)

        # Record thought chain
        tc = ThoughtChain(
            id=str(uuid.uuid4()),
            node_id=node_id,
            action="merge",
            reasoning=f"Manually merged {source_id} into {node_id} via UI.",
            evidence_used=_json.dumps([source_id]),
            decision="merge",
            confidence_in_decision=1.0,
            created_at=now,
        )
        repo.insert_thought_chain(tc)
        return {"merged_into": node_id, "deprecated": source_id, "action": "merge"}

    @app.post("/api/knowledge/retrospect")
    def knowledge_retrospect(dry_run: bool = Query(default=False)) -> dict:
        """Run periodic knowledge maintenance."""
        from hermes.integrate import retrospect
        actions = retrospect(repo, dry_run=dry_run)
        return {"dry_run": dry_run, "actions": actions}

    @app.post("/api/knowledge/export")
    def knowledge_export() -> dict:
        """Export canonized knowledge to KNOWLEDGE.md."""
        from hermes.exporter import ExportCompiler
        exporter = ExportCompiler(repo=repo, sync_root=config.sync_root)
        path = exporter.build_knowledge_export()
        return {"path": str(path), "size_bytes": path.stat().st_size}

    @app.delete("/api/knowledge/{node_id}")
    async def knowledge_delete_node(node_id: str) -> dict:
        """Permanently delete a knowledge node (trash empty action)."""
        node = repo.get_knowledge_node(node_id)
        if node is None:
            raise HTTPException(status_code=404, detail="node not found")
        if node.stage != "deprecated":
            raise HTTPException(status_code=400, detail="only deprecated nodes can be deleted — deprecate first")
        repo.delete_knowledge_node(node_id)
        return {"deleted": node_id}

    @app.delete("/api/knowledge/trash/empty")
    async def knowledge_empty_trash() -> dict:
        """Permanently delete all deprecated nodes."""
        deprecated = repo.list_knowledge_nodes(stage="deprecated", limit=10000)
        count = 0
        for n in deprecated:
            repo.delete_knowledge_node(n.id)
            count += 1
        return {"deleted": count}

    # ------------------------------------------------------------------
    # HTML pages – exports list
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # HTML pages – review queue
    # ------------------------------------------------------------------

    _VALID_STATES = {"pending", "approved_db_only", "approved_for_export", "rejected", "all"}

    @app.get("/review", response_class=HTMLResponse)
    def review_queue_redirect():
        return RedirectResponse("/proposals?tab=review", status_code=301)

    @app.get("/review/approved", response_class=HTMLResponse)
    def review_approved_redirect():
        return RedirectResponse("/proposals?tab=history&state=approved_db_only", status_code=301)

    @app.get("/review/rejected", response_class=HTMLResponse)
    def review_rejected_redirect():
        return RedirectResponse("/proposals?tab=history&state=rejected", status_code=301)

    # ------------------------------------------------------------------
    # HTML pages – review detail
    # ------------------------------------------------------------------

    @app.get("/review/{proposal_id}", response_class=HTMLResponse)
    def review_detail_page_route(proposal_id: str, view: str = Query(default="readable")) -> str:
        try:
            proposal = repo.get_proposal(proposal_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="proposal not found") from exc
        if view == "raw":
            return review_detail_page(proposal=proposal)
        proposal = editorial_relations.decorate(editorial_relations.snapshot(), "proposal", [proposal])[0]
        from hermes.environment_scope import get_scope
        with repo._connect() as connection:
            environment = get_scope(connection, "proposal", proposal_id)
            current = proposal_followup.target(connection, 'v1', proposal_id)
            note = proposal.get('editorial_review') or {}
            evidence_panel = proposal_followup.review_panel(
                connection, 'v1', proposal_id, current,
                note.get('next_step', '') if note.get('disposition') == 'verify' else '',
            ) if current else ''
            if not environment["server_id"]:
                linked = connection.execute(
                    "SELECT knowledge_id FROM proposal_knowledge_links WHERE proposal_id=?", (proposal_id,)
                ).fetchone()
                if linked:
                    inherited = get_scope(connection, "knowledge", linked["knowledge_id"])
                    if inherited["server_id"]:
                        environment = inherited
        return experience_ui.proposal_detail(proposal=proposal, environment=environment, evidence_panel=evidence_panel)

    # ------------------------------------------------------------------
    # HTML pages – knowledge tree
    # ------------------------------------------------------------------

    _VALID_KN_STAGES = {"draft", "refined", "verified", "canonized", "deprecated", "all"}

    @app.get("/knowledge", response_class=HTMLResponse)
    def knowledge_route(
        stage: str = Query(default="active"),
        category: str = Query(default=""),
        domain: str = Query(default=""),
        q: str = Query(default=""),
        view: str = Query(default="list"),
        topic: str = Query(default=""),
        page: int = Query(default=1, ge=1),
    ) -> str:
        requested_view = view if view in {"list", "graph"} else "list"
        if requested_view == "list":
            selected_stage = stage if stage in _VALID_KN_STAGES else "active"
            items = [_asdict(n) for n in repo.list_knowledge_nodes(limit=5000)]
            if selected_stage == "active":
                items = [n for n in items if n["stage"] != "deprecated"]
            elif selected_stage != "all":
                items = [n for n in items if n["stage"] == selected_stage]
            items = review_notes.attach("knowledge", items)
            if topic:
                items = [n for n in items if _experience_topic(n) == topic]
            if category:
                items = [n for n in items if n.get("category") == category]
            if domain:
                items = [n for n in items if n.get("domain") == domain]
            if q.strip():
                needle = q.strip().casefold()
                items = [n for n in items if needle in (str(n.get("summary")) + " " + str(n.get("content")) + " " + str(n.get("editorial_review") or "")).casefold()]
            return experience_ui.knowledge_index(nodes=items, counts=repo.count_knowledge_nodes_by_stage(), query=q, topic=topic, stage=selected_stage, page=page)
        if stage not in _VALID_KN_STAGES:
            stage = "all"
        node_stage = None if stage == "all" else stage
        nodes = repo.list_knowledge_nodes(
            stage=node_stage,
            category=category or None,
            domain=domain or None,
            limit=500,
        )
        if q.strip():
            needle = q.strip().lower()
            nodes = [n for n in nodes if needle in (n.summary or "").lower() or needle in (n.content or "").lower()]
        counts = repo.count_knowledge_nodes_by_stage()
        all_nodes = repo.list_knowledge_nodes(limit=5000)
        domains = sorted({n.domain for n in all_nodes if n.domain})
        visible = {n.id for n in nodes}
        graph_edges = [
            edge for edge in repo.list_memory_edges()
            if edge["from_id"] in visible and edge["to_id"] in visible
        ] if requested_view == "graph" else []
        return knowledge_page(
            nodes=[_asdict(n) for n in nodes],
            counts=counts,
            active_stage=stage,
            active_category=category,
            active_domain=domain,
            domains=domains,
            query=q,
            view=requested_view,
            edges=graph_edges,
        )

    @app.get("/knowledge/{node_id}", response_class=HTMLResponse)
    def knowledge_detail_page_route(node_id: str, view: str = Query(default="readable")) -> str:
        node = repo.get_knowledge_node(node_id)
        if node is None:
            raise HTTPException(status_code=404, detail="node not found")
        if view != "raw":
            try:
                conflict_ids = json.loads(node.contradicts or "[]")
            except (TypeError, ValueError):
                conflict_ids = []
            conflicts = []
            for related_id in conflict_ids if isinstance(conflict_ids, list) else []:
                related = repo.get_knowledge_node(str(related_id))
                if related:
                    conflicts.append(_asdict(related))
            snapshot = editorial_relations.snapshot()
            return experience_ui.knowledge_detail(
                node=editorial_relations.decorate(snapshot, "knowledge", [_asdict(node)])[0],
                conflicts=review_notes.attach("knowledge", conflicts),
                exploration=build_exploration(repo, snapshot, node_id),
            )
        chains = repo.get_thought_chains(node_id)
        children = repo.find_children(node_id)
        # Resolve parent node if parent_id exists
        parent_node = None
        if node.parent_id:
            pn = repo.get_knowledge_node(node.parent_id)
            if pn:
                parent_node = {"id": pn.id, "summary": pn.summary, "stage": pn.stage}
        # Resolve supersedes node
        supersedes_node = None
        if node.supersedes:
            sn = repo.get_knowledge_node(node.supersedes)
            if sn:
                supersedes_node = {"id": sn.id, "summary": sn.summary, "stage": sn.stage}
        # Resolve superseded_by (nodes that supersede this one)
        superseded_by_nodes = repo.find_superseded_nodes(node_id)
        contradicts_nodes = []
        try:
            contradiction_ids = json.loads(node.contradicts or "[]")
        except (TypeError, ValueError, json.JSONDecodeError):
            contradiction_ids = []
        if isinstance(contradiction_ids, list):
            for contradiction_id in contradiction_ids:
                related = repo.get_knowledge_node(str(contradiction_id))
                if related:
                    contradicts_nodes.append(
                        {"id": related.id, "summary": related.summary, "stage": related.stage}
                    )
        return knowledge_detail_page(
            node={
                "id": node.id,
                "parent_id": node.parent_id,
                "content": node.content,
                "summary": node.summary,
                "category": node.category,
                "domain": node.domain,
                "stage": node.stage,
                "operation": node.operation,
                "confidence": node.confidence,
                "source": node.source,
                "evidence": node.evidence,
                "supersedes": node.supersedes,
                "merged_from": node.merged_from,
                "contradicts": node.contradicts,
                "verified_by": node.verified_by,
                "created_at": node.created_at,
                "refined_at": node.refined_at,
                "verified_at": node.verified_at,
                "deprecated_at": node.deprecated_at,
                "retrieval_count": node.retrieval_count,
                "correction_count": node.correction_count,
                "last_used_at": node.last_used_at,
                "outcome_count": node.outcome_count,
                "last_outcome_at": node.last_outcome_at,
                **repo.node_feedback_metrics(node.id),
            },
            thought_chains=[
                {
                    "id": tc.id,
                    "action": tc.action,
                    "reasoning": tc.reasoning,
                    "decision": tc.decision,
                    "confidence_in_decision": tc.confidence_in_decision,
                    "created_at": tc.created_at,
                }
                for tc in chains
            ],
            parent_node=parent_node,
            child_nodes=[{"id": c.id, "summary": c.summary, "stage": c.stage} for c in children],
            supersedes_node=supersedes_node,
            superseded_by=[{"id": s.id, "summary": s.summary, "stage": s.stage} for s in superseded_by_nodes],
            contradicts_nodes=contradicts_nodes,
        )

    @app.post("/knowledge/{node_id}/stage")
    async def knowledge_stage_action(node_id: str, stage: str = Form(...)) -> dict:
        """Update a knowledge node's stage (promote/deprecate) via form POST."""
        node = repo.get_knowledge_node(node_id)
        if node is None:
            raise HTTPException(status_code=404, detail="node not found")
        if stage not in ("draft", "refined", "verified", "canonized", "deprecated"):
            raise HTTPException(status_code=400, detail=f"invalid stage: {stage}")
        now = datetime.now(timezone.utc).isoformat()
        update_fields: dict = {"stage": stage}
        if stage == "refined":
            update_fields["refined_at"] = now
        elif stage == "verified":
            update_fields["verified_at"] = now
        elif stage == "deprecated":
            update_fields["deprecated_at"] = now
        repo.update_knowledge_node(node_id, **update_fields)
        # Recompute confidence after stage change
        from hermes.integrate import recompute_confidence
        updated_node = repo.get_knowledge_node(node_id)
        if updated_node:
            new_conf = recompute_confidence(updated_node, repo)
            repo.update_knowledge_node(node_id, confidence=new_conf)
        return {"node_id": node_id, "stage": stage}

    # ------------------------------------------------------------------
    # Security Monitor → Dashboard (unified)
    # ------------------------------------------------------------------

    _SUB2API_BASE = os.environ.get("SUB2API_BASE", "")
    _SUB2API_KEY = os.environ.get("SUB2API_KEY", "")
    if not _SUB2API_KEY:
        _kpath = os.environ.get("SUB2API_KEY_FILE", os.path.expanduser("~/ops/.secrets/sub2api_admin_api_key.txt"))
        if os.path.exists(_kpath):
            _SUB2API_KEY = open(_kpath).read().strip()

    def _collect_sub2api_stats() -> dict:
        """Fetch Sub2API dashboard stats + 7d trend + groups from admin API.

        Excludes admin/management accounts (non-openai platform) from the
        monitored worker pool so the dashboard only shows real upstream workers.
        """
        import json as _json
        import urllib.request as _ureq
        result = {"stats": None, "trend": [], "groups": []}
        headers = {"x-api-key": _SUB2API_KEY}
        try:
            r_stats = _ureq.Request(
                f"{_SUB2API_BASE}/api/v1/admin/dashboard/stats",
                headers=headers,
            )
            with _ureq.urlopen(r_stats, timeout=10) as resp:
                data = _json.loads(resp.read())
                if data.get("code") == 0:
                    result["stats"] = data["data"]
        except Exception:
            pass
        try:
            r_trend = _ureq.Request(
                f"{_SUB2API_BASE}/api/v1/admin/dashboard/trend?days=7",
                headers=headers,
            )
            with _ureq.urlopen(r_trend, timeout=10) as resp:
                data = _json.loads(resp.read())
                if data.get("code") == 0:
                    result["trend"] = data["data"].get("trend", [])
        except Exception:
            pass
        try:
            r_groups = _ureq.Request(
                f"{_SUB2API_BASE}/api/v1/admin/groups",
                headers=headers,
            )
            with _ureq.urlopen(r_groups, timeout=10) as resp:
                data = _json.loads(resp.read())
                if data.get("code") == 0:
                    result["groups"] = data["data"].get("items", [])
        except Exception:
            pass
        try:
            import subprocess as _sp
            import os as _os
            _pool_proc = _sp.run(
                [_os.path.expanduser("~/ops/bin/sub2api-pool.py")],
                capture_output=True, text=True, timeout=15,
            )
            if _pool_proc.returncode == 0:
                _pool_data = _json.loads(_pool_proc.stdout)
                if "error" not in _pool_data:
                    result["pool"] = _pool_data["pool"]
                    result["platforms"] = _pool_data["platforms"]
        except Exception:
            pass
        return result

    # --- Dashboard cache: 30s TTL, parallel collection ---
    class _DashCache:
        """In-memory cache for dashboard data. TTL=30s, parallel collection."""
        __slots__ = ("_data", "_ts", "_ttl", "_lock")
        def __init__(self, ttl: float = 30.0):
            self._data: dict | None = None
            self._ts: float = 0.0
            self._ttl = ttl
            from threading import Lock
            self._lock = Lock()

        def get(self) -> dict | None:
            with self._lock:
                if self._data and (_time.monotonic() - self._ts) < self._ttl:
                    return self._data
            return None

        def set(self, data: dict) -> dict:
            with self._lock:
                self._data = data
                self._ts = _time.monotonic()
            return data

    _dash_cache = _DashCache(ttl=30.0)

    def _collect_dashboard_data() -> dict:
        """Collect all dashboard data in parallel, return dict for template."""
        cached = _dash_cache.get()
        if cached is not None:
            return cached

        result: dict = {}
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = {
                pool.submit(_collect_do_security): "do",
                pool.submit(_collect_proxy_ssh): "proxy_ssh",
                pool.submit(_collect_proxy_xui): "proxy_xui",
                pool.submit(_collect_sub2api_stats): "sub2api",
            }
            for f in as_completed(futures):
                key = futures[f]
                try:
                    res = f.result()
                    if key == "proxy_ssh":
                        result["proxy_status"] = res
                    elif key == "proxy_xui":
                        result["proxy_traffic"] = res
                    elif key == "sub2api":
                        result["sub2api"] = res
                    else:
                        result[key] = res
                except Exception:
                    if key == "proxy_ssh":
                        result["proxy_status"] = {}
                    elif key == "proxy_xui":
                        result["proxy_traffic"] = []
                    elif key == "sub2api":
                        result["sub2api"] = {"stats": None, "trend": []}
                    else:
                        result["do"] = {}

        # Ensure keys exist even on total failure
        result.setdefault("do", {})
        result.setdefault("proxy_status", {})
        result.setdefault("proxy_traffic", [])
        result.setdefault("sub2api", {"stats": None, "trend": []})

        return _dash_cache.set(result)

    @app.get("/dashboard", response_class=HTMLResponse, response_model=None)
    def dashboard_route():
        return RedirectResponse("/control", status_code=301)

    @app.get("/ops", response_class=HTMLResponse, response_model=None)
    def ops_route():
        return RedirectResponse("/control", status_code=301)

    @app.get("/control", response_class=HTMLResponse, response_model=None)
    def control_route() -> str:
        data = _collect_dashboard_data()
        return dashboard_page(
            do_status=data["do"],
            proxy_status=data["proxy_status"],
            proxy_traffic=data["proxy_traffic"],
            sub2api=data["sub2api"],
        )

    @app.get("/brain-map", response_class=HTMLResponse, response_model=None)
    def brain_map_route():
        return RedirectResponse("/knowledge?view=graph", status_code=301)

    @app.get("/proposals", response_class=HTMLResponse, response_model=None)
    def proposal_lifecycle_route(
        request: Request,
        tab: str = Query(default="inbox"),
        state: str = Query(default="pending"),
        q: str = Query(default="", max_length=200),
        bucket: str = Query(default=""),
        topic: str = Query(default="", max_length=100),
        view: str = Query(default="topics", pattern="^(topics|list)$"),
        page: int = Query(default=1, ge=1),
        queue: str = Query(default="pending", pattern="^(pending|followup)$"),
    ) -> str:
        if tab not in {"inbox", "v2", "flow", "review", "history", "knowledge"}:
            tab = "inbox"
        if tab == "inbox":
            snapshot = editorial_relations.snapshot()
            all_items = editorial_relations.decorate(snapshot, "proposal", repo.list_proposals_ordered())
            pending_items = [p for p in all_items if p["state"] == "pending"]
            with repo._connect() as connection:
                retired = {r[0] for r in connection.execute("SELECT proposal_id FROM proposal_knowledge_retirements")}
                inactive = {r[0] for r in connection.execute(
                    "SELECT l.proposal_id FROM proposal_knowledge_links l JOIN knowledge_nodes k ON k.id=l.knowledge_id "
                    "WHERE k.stage NOT IN ('canonized','verified','refined')"
                )}
                unresolved = {r[0] for r in connection.execute(
                    "SELECT entity_id FROM brain_environment_scopes WHERE entity_type='proposal' AND server_id='__unresolved__' "
                    "UNION SELECT l.proposal_id FROM proposal_knowledge_links l JOIN brain_environment_scopes s "
                    "ON s.entity_type='knowledge' AND s.entity_id=l.knowledge_id WHERE s.server_id='__unresolved__'"
                )}
            followup = []
            for item in all_items:
                pid = item["proposal_id"]
                if item["state"] not in {"pending", "approved_db_only", "approved_for_export"} or pid in retired or pid in inactive:
                    continue
                reasons = []
                note = item.get("editorial_review") or {}
                if note.get("disposition") in {"verify", "conflict"}:
                    reasons.append("需要补证" if note["disposition"] == "verify" else "有冲突待核对")
                if item.get("review_outdated"):
                    reasons.append("内容已变，需重新审阅")
                if pid in unresolved:
                    reasons.append("主机或项目范围待确认")
                if reasons:
                    item["attention_reasons"] = reasons
                    followup.append(item)
            items = followup if queue == "followup" else pending_items
            v2 = []
            if config.brain_v2_enabled and queue == "pending":
                store = _v2_ui_store(request)
                try:
                    v2 = [p for p in store.list_current_proposals() if p["workflow_state"] not in {"accepted", "rejected"}]
                finally:
                    store.close()
            return workspace_relations.proposal_queue(proposals=items, counts=repo.counts_by_state(), query=q, bucket=bucket, page=page, v2=v2, topic=topic, view=view, stale_relations=snapshot["stale"], queue=queue, followup_count=len(followup))
        if tab == "v2" and config.brain_v2_enabled:
            return v2_proposal_queue(request)
        if tab in {"review", "history"}:
            return workspace_relations.review_records(
                review_notes.attach("proposal", repo.list_proposals_ordered()),
                repo.counts_by_state(), state=state, query=q, page=page, history=tab == "history",
            )
        overview = repo.proposal_lifecycle_overview()
        graph_data = repo.get_knowledge_graph(limit=300)
        return proposal_lifecycle_page(
            overview=overview, tab=tab, graph_data=graph_data,
        )

    @app.get("/proposals/{proposal_id}", response_class=HTMLResponse, response_model=None)
    def proposal_v2_detail_route(request: Request, proposal_id: str) -> str:
        if not config.brain_v2_enabled:
            raise HTTPException(status_code=404, detail="proposal not found")
        return v2_proposal_detail(request, proposal_id)


    @app.get("/fleet", response_class=HTMLResponse, response_model=None)
    def fleet_route() -> str:
        return vps_fleet_page()

    _fleet_cache: dict = {"data": None, "ts": 0.0}
    _FLEET_TTL = 30.0
    _VPS_FLEET = [
        {"name":"Seoul","host":"local","region":"Seoul / Tencent","spec":"2C/4G","role":"control plane: Hermes + Brain + notifications + reverse proxy","tags":["control-plane","brain"]},
        {"name":"RackNerd","target":os.environ.get("BRAIN_FLEET_RACKNERD_TARGET", "RACKNERD"),"region":"US / RackNerd","spec":"1C/2G/34G","role":"service and tunnel origin","tags":["service","tunnel"]},
        {"name":"SEA","target":os.environ.get("BRAIN_FLEET_SEA_TARGET", "SEA"),"region":"Seattle / SEA","spec":"1C/1G/20G","role":"proxy node","tags":["proxy"]},
        {"name":"Ali Frankfurt","target":os.environ.get("BRAIN_FLEET_FRA_TARGET", "FRANKFRUT"),"region":"Frankfurt / Aliyun","spec":"2C/1.6G/40G","role":"backup VPS","tags":["backup","eu"]},
        {"name":"BJ","target":os.environ.get("BRAIN_FLEET_BJ_TARGET", "BJ"),"region":"Beijing / Tencent","spec":"4C/4G/60G","role":"resource node","tags":["cn","4c4g"]},
        {"name":"LA","target":os.environ.get("BRAIN_FLEET_LA_TARGET", "LA"),"region":"LA / DediRock","spec":"1C/2G/30G","role":"standby node","tags":["idle","us-west"]},
    ]

    def _parse_fleet_probe(text: str) -> dict:
        lines = [x.strip() for x in (text or "").splitlines() if x.strip()]
        data = {}
        for line in lines:
            if "=" not in line:
                continue
            k, v = line.split("=", 1)
            data[k.strip()] = v.strip()
        def _num(key, default=0.0):
            try:
                return float(data.get(key, default))
            except Exception:
                return default
        return {
            "hostname": data.get("hostname", ""),
            "vcpu": int(_num("vcpu", 0)),
            "mem_total_mb": int(_num("mem_total_mb", 0)),
            "mem_used_mb": int(_num("mem_used_mb", 0)),
            "mem_avail_mb": int(_num("mem_avail_mb", 0)),
            "disk_total_gb": int(_num("disk_total_gb", 0)),
            "disk_used_gb": int(_num("disk_used_gb", 0)),
            "disk_used_percent": int(_num("disk_used_percent", 0)),
            "uptime": data.get("uptime", ""),
        }

    def _probe_vps(item: dict) -> dict:
        import subprocess as _sp
        base = dict(item)
        probe = "printf 'hostname=%s\n' $(hostname); printf 'vcpu=%s\n' $(nproc); free -m | awk '/Mem:/ {printf \"mem_total_mb=%s\\nmem_used_mb=%s\\nmem_avail_mb=%s\\n\", $2,$3,$7}'; df -BG / | awk 'NR==2 {gsub(/G/,\"\",$2);gsub(/G/,\"\",$3);gsub(/%/,\"\",$5);printf \"disk_total_gb=%s\\ndisk_used_gb=%s\\ndisk_used_percent=%s\\n\", $2,$3,$5}'; printf 'uptime='; uptime -p"
        try:
            if item.get("host") == "local":
                cmd = ["bash", "-lc", probe]
            else:
                target = item["target"]
                cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "-o", "StrictHostKeyChecking=accept-new", target, probe]
            r = _sp.run(cmd, capture_output=True, text=True, timeout=12)
            base["ok"] = r.returncode == 0
            if r.returncode == 0:
                base.update(_parse_fleet_probe(r.stdout))
            else:
                base["error"] = (r.stderr or r.stdout or "probe failed")[:180]
        except Exception as exc:
            base["ok"] = False
            base["error"] = str(exc)[:180]
        return base

    @app.get("/api/vps/fleet", response_model=None)
    def vps_fleet_api() -> dict:
        now = _time.monotonic()
        if _fleet_cache["data"] is not None and (now - _fleet_cache["ts"]) < _FLEET_TTL:
            return _fleet_cache["data"]
        items = []
        with ThreadPoolExecutor(max_workers=6) as pool:
            for res in as_completed([pool.submit(_probe_vps, item) for item in _VPS_FLEET]):
                items.append(res.result())
        order = {item["name"]: idx for idx, item in enumerate(_VPS_FLEET)}
        items.sort(key=lambda x: order.get(x.get("name"), 99))
        online = [x for x in items if x.get("ok")]
        summary = {
            "total": len(items),
            "online": len(online),
            "vcpu": sum(int(x.get("vcpu") or 0) for x in online),
            "mem_total_mb": sum(int(x.get("mem_total_mb") or 0) for x in online),
            "disk_total_gb": sum(int(x.get("disk_total_gb") or 0) for x in online),
        }
        data = {"items": items, "summary": summary, "checked_at": _time.strftime("%Y-%m-%d %H:%M:%S UTC", _time.gmtime())}
        _fleet_cache["data"] = data
        _fleet_cache["ts"] = now
        return data

    @app.get("/hub", response_class=HTMLResponse, response_model=None)
    def hub_route() -> str:
        return resources_page()

    @app.get("/linuxdo", response_class=HTMLResponse, response_model=None)
    def linuxdo_route() -> str:
        board_path = Path.home() / "self/knowledge/daily-learnings/linuxdo-board.json"
        board = {}
        if board_path.exists():
            try:
                import json as _json
                board = _json.loads(board_path.read_text(encoding="utf-8"))
            except Exception:
                board = {"fetch_errors": ["failed to read board json"], "items": []}
        return linuxdo_board_page(board)

    @app.get("/resources", response_class=HTMLResponse, response_model=None)
    def resources_route():
        return RedirectResponse("/hub", status_code=301)

    @app.get("/api/dashboard/data", response_model=None)
    def dashboard_data_api() -> dict:
        """JSON endpoint for incremental dashboard refresh."""
        data = _collect_dashboard_data()
        # Add collection timestamp for client cache awareness
        data["collected_at"] = _time.monotonic()
        return data

    # --- Health check API with 15s cache ---
    _health_cache: dict = {"data": None, "ts": 0.0}
    _HEALTH_TTL = 15.0

    _SERVICE_CHECKS = [
        {"name": "Brain", "url": "http://127.0.0.1:8083/health", "port": 8083, "timeout": 2, "location": "local"},
        *[
            {"name": name, "url": url, "port": 443, "timeout": 5, "location": "remote"}
            for name, url in (
                ("n8n", os.environ.get("BRAIN_SERVICE_AUTOMATION_HEALTH_URL", "")),
                ("Uptime Kuma", os.environ.get("BRAIN_SERVICE_UPTIME_HEALTH_URL", "")),
                ("File Browser", os.environ.get("BRAIN_SERVICE_FILES_HEALTH_URL", "")),
            )
            if url
        ],
    ]

    def _check_one_service(svc: dict) -> dict:
        """Check a single service with GET request, return result dict."""
        import urllib.request as _urlreq
        import urllib.error as _urlerr
        t0 = _time.monotonic()
        alive = False
        try:
            req = _urlreq.Request(svc["url"])
            with _urlreq.urlopen(req, timeout=svc["timeout"]) as resp:
                alive = resp.status < 500
        except _urlerr.HTTPError as e:
            # 403 from Cloudflare means the service is reachable but CF firewall
            # blocked the server IP — the service itself is still running fine.
            alive = e.code in (403,)
        except Exception:
            alive = False
        latency_ms = round((_time.monotonic() - t0) * 1000)
        return {"name": svc["name"], "port": svc["port"], "alive": alive, "latency_ms": latency_ms, "location": svc.get("location", "unknown")}

    @app.get("/api/dashboard/health", response_model=None)
    def dashboard_health_api() -> dict:
        """JSON endpoint returning health status of all tracked services."""
        now = _time.monotonic()
        if _health_cache["data"] is not None and (now - _health_cache["ts"]) < _HEALTH_TTL:
            return _health_cache["data"]

        from concurrent.futures import ThreadPoolExecutor, as_completed
        services = []
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = {pool.submit(_check_one_service, svc): svc for svc in _SERVICE_CHECKS}
            for f in as_completed(futures):
                services.append(f.result())

        # Sort by port for deterministic order
        services.sort(key=lambda s: s["port"])

        result = {
            "services": services,
            "checked_at": _time.strftime("%Y-%m-%dT%H:%M:%SZ", _time.gmtime()),
        }
        _health_cache["data"] = result
        _health_cache["ts"] = now
        return result

    # --- System resources API with 10s cache ---
    _res_cache: dict = {"data": None, "ts": 0.0}
    _RES_TTL = 10.0

    @app.get("/api/dashboard/resources", response_model=None)
    def dashboard_resources_api() -> dict:
        """JSON endpoint returning system resource usage."""
        now = _time.monotonic()
        if _res_cache["data"] is not None and (now - _res_cache["ts"]) < _RES_TTL:
            return _res_cache["data"]
        try:
            import psutil
            # Establish fresh baseline BEFORE measuring — psutil's first
            # cpu_percent() call in a process uses import-time as baseline,
            # which on long-running processes yields ~100% regardless of
            # actual load.  A zero-interval call primes the internal counter.
            psutil.cpu_percent(interval=None)
            _time.sleep(0.3)
            cpu = psutil.cpu_percent(interval=0.5)
            mem = psutil.virtual_memory()
            disk = psutil.disk_usage("/")
            load = psutil.getloadavg()
            GiB = 1024 ** 3
            result = {
                "cpu_percent": round(cpu, 1),
                "mem_percent": round(mem.percent, 1),
                "mem_total_gb": round(mem.total / GiB, 1),
                "mem_used_gb": round(mem.used / GiB, 1),
                "disk_percent": round(disk.percent, 1),
                "disk_total_gb": round(disk.total / GiB, 1),
                "disk_used_gb": round(disk.used / GiB, 1),
                "load_1m": round(load[0], 2),
                "load_5m": round(load[1], 2),
                "load_15m": round(load[2], 2),
            }
        except Exception:
            result = {"cpu_percent": 0, "mem_percent": 0, "mem_total_gb": 0,
                       "mem_used_gb": 0, "disk_percent": 0, "disk_total_gb": 0,
                       "disk_used_gb": 0, "load_1m": 0, "load_5m": 0, "load_15m": 0}
        _res_cache["data"] = result
        _res_cache["ts"] = now
        return result

    @app.get("/security", response_class=HTMLResponse, response_model=None)
    def security_redirect():
        return RedirectResponse("/dashboard", status_code=301)

    # --- Pools/Quota/Grok data collection (kept for /api endpoints) ---

    _QUOTA_API_BASE = os.environ.get("QUOTA_API_BASE", "")
    _QUOTA_API_KEY = os.environ.get("QUOTA_API_KEY", "")

    def _fetch_quota_data() -> tuple[list[dict], dict, str, str | None]:
        """Fetch auth-files from Space and classify accounts.

        Returns (accounts, summary, last_updated, error).
        """
        if not _QUOTA_API_BASE:
            return [], {}, "", None
        try:
            resp = httpx.get(
                f"{_QUOTA_API_BASE}/v0/management/auth-files",
                headers={"Authorization": f"Bearer {_QUOTA_API_KEY}"},
                timeout=15,
            )
            if resp.status_code != 200:
                return [], {}, "", f"HTTP {resp.status_code}: {resp.text[:200]}"
            import json
            data = json.loads(resp.text, strict=False)
            files = data.get("files", [])
            codex_files = [f for f in files if f.get("provider") == "codex"]
            last_updated = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

            accounts = []
            summary = {"available": 0, "exhausted": 0, "disabled_count": 0, "unavailable": 0, "total": len(codex_files)}

            for f in codex_files:
                name = f.get("name", "").replace("codex-", "").replace("-free.json", "")
                email = f.get("email", "")
                disabled = f.get("disabled", False)
                unavailable = f.get("unavailable", False)
                limit_reached = f.get("limit_reached", False)
                status = f.get("status", "")
                next_retry = f.get("next_retry_after", "")
                usage_pct = int(f.get("usage_percent", 0) or 0)

                if unavailable:
                    group = "unavailable"
                    status_label = "unavailable"
                    summary["unavailable"] += 1
                elif disabled:
                    if limit_reached:
                        group = "exhausted"
                        status_label = "exhausted"
                        summary["exhausted"] += 1
                    else:
                        group = "disabled"
                        status_label = "disabled"
                        summary["disabled_count"] += 1
                elif limit_reached:
                    group = "exhausted"
                    status_label = "exhausted"
                    summary["exhausted"] += 1
                else:
                    group = "available"
                    status_label = "active"
                    summary["available"] += 1

                # Format next_retry_after for display
                reset_time = "—"
                if next_retry:
                    try:
                        # Parse ISO format and show short date
                        dt = datetime.fromisoformat(next_retry.replace("Z", "+00:00"))
                        reset_time = dt.strftime("%m/%d %H:%M")
                    except Exception:
                        reset_time = next_retry[:16]

                accounts.append({
                    "name": name or email,
                    "email": email,
                    "usage_pct": usage_pct,
                    "group": group,
                    "status_label": status_label,
                    "reset_time": reset_time,
                    "limit_reached": limit_reached,
                    "disabled": disabled,
                    "unavailable": unavailable,
                })

            return accounts, summary, last_updated, None
        except Exception as exc:
            return [], {}, "", str(exc)

    @app.get("/api/quota")
    def quota_api() -> dict:
        """JSON API for quota data."""
        accounts, summary, last_updated, error = _fetch_quota_data()
        return {
            "accounts": accounts,
            "summary": summary,
            "last_updated": last_updated,
            "error": error,
        }

    # ------------------------------------------------------------------
    # Grok token pool board – pulls live data from grok2api
    # ------------------------------------------------------------------

    _GROK_API_BASE = os.environ.get("GROK_API_BASE", "")
    _GROK_API_KEY = os.environ.get("GROK_API_KEY", "")

    def _fetch_grok_data() -> tuple[list[dict], dict, str, str | None]:
        """Fetch token data from grok2api and classify tokens.

        Returns (tokens, summary, last_updated, error).
        """
        if not _GROK_API_BASE or not _GROK_API_KEY:
            return [], {}, "", None
        try:
            resp = httpx.get(
                f"{_GROK_API_BASE}/admin/api/tokens?app_key={_GROK_API_KEY}",
                timeout=15,
            )
            if resp.status_code != 200:
                return [], {}, "", f"HTTP {resp.status_code}: {resp.text[:200]}"
            data = resp.json()
            raw_tokens = data.get("tokens", [])
            last_updated = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

            tokens = []
            summary = {"total": len(raw_tokens), "active": 0, "pools": {}}
            fast_total = 0
            fast_used = 0

            for t in raw_tokens:
                status = t.get("status", "unknown")
                pool = t.get("pool", "basic")
                quota = t.get("quota", {}) or {}
                use_count = t.get("use_count", 0)
                last_used = t.get("last_used_at")

                # Format last_used
                last_used_fmt = "—"
                if last_used:
                    try:
                        dt = datetime.fromtimestamp(last_used / 1000, tz=timezone.utc)
                        last_used_fmt = dt.strftime("%m/%d %H:%M")
                    except Exception:
                        last_used_fmt = str(last_used)[:16]

                if status == "active":
                    summary["active"] += 1

                # Pool aggregation
                if pool not in summary["pools"]:
                    summary["pools"][pool] = {"total": 0, "active": 0, "fast_remaining": 0, "fast_total": 0}
                summary["pools"][pool]["total"] += 1
                if status == "active":
                    summary["pools"][pool]["active"] += 1
                fq = quota.get("fast", {}) or {}
                summary["pools"][pool]["fast_remaining"] += fq.get("remaining", 0)
                summary["pools"][pool]["fast_total"] += fq.get("total", 0)
                fast_total += fq.get("total", 0)
                fast_used += (fq.get("total", 0) - fq.get("remaining", 0))

                tokens.append({
                    "token": t.get("token", ""),
                    "pool": pool,
                    "status": status,
                    "use_count": use_count,
                    "last_used_at_fmt": last_used_fmt,
                    "quota": quota,
                })

            summary["fast_total"] = fast_total
            summary["fast_used"] = fast_used
            return tokens, summary, last_updated, None
        except Exception as exc:
            return [], {}, "", str(exc)

    @app.get("/api/grok")
    def grok_api() -> dict:
        """JSON API for grok token data."""
        tokens, summary, last_updated, error = _fetch_grok_data()
        return {
            "tokens": tokens,
            "summary": summary,
            "last_updated": last_updated,
            "error": error,
        }

    # ------------------------------------------------------------------
    # Plotting Gallery – renders sci-fig template gallery
    # ------------------------------------------------------------------
    # Gallery storage is private by default. Individual catalog-declared assets
    # are served by an allowlisted route below; never mount this root wholesale.
    _PLOTTING_STATIC = Path(os.environ.get("BRAIN_PLOTTING_DIR", ""))

    # ------------------------------------------------------------------
    # Gallery REST API – catalog, templates, submit
    # ------------------------------------------------------------------
    import yaml as _yaml

    # Input shape → Chinese tags (v3 has no tags; derive from input_shape)
    _SHAPE_TAGS = {
        "point_table": ["散点", "差异表达"],
        "ordered_position_table": ["散点", "GWAS/QTL"],
        "matrix": ["热图", "聚类"],
        "pairwise_matrix": ["热图", "相关性"],
        "grouped_values": ["分布", "箱线"],
        "grouped_summary": ["柱状图", "分组比较"],
        "estimate_interval": ["临床", "森林图"],
        "ranked_term_table": ["散点", "富集"],
        "bipartite_links": ["散点", "富集"],
        "set_membership": ["集合图", "交集"],
        "embedding_table": ["散点", "降维"],
        "edge_table": ["网络/关系图", "互作"],
        "flow_table": ["网络/关系图", "冲积"],
        "classifier_curve": ["线图/曲线", "检验"],
        "time_to_event": ["线图/曲线", "生存"],
        "sparse_event_matrix": ["热图", "突变"],
        "positioned_events": ["散点", "位点标注"],
        "composition_table": ["面积图", "组成"],
        "ordered_composition_table": ["面积图", "组成"],
        "numeric_vector": ["分布", "直方图"],
        "embedding_with_loadings": ["散点", "降维", "载荷"],
        "aligned_event_matrix": ["热图", "神经信号", "事件对齐"],
        "time_aligned_events": ["线图/曲线", "神经信号", "事件对齐"],
        "mean_difference_table": ["散点", "差异表达"],
        "paired_feature_values": ["散点", "配对比较"],
        "regional_association_table": ["散点", "GWAS/QTL"],
        "interval_table": ["基因组", "区间标注"],
        "circular_track_table": ["特殊图", "基因组"],
        "paired_interval_table": ["特殊图", "比较基因组"],
        }

    # Chart id → Chinese description (v3 has no description; provide from title + input)
    _ID_DESC = {
        "volcano": "展示基因差异表达的fold change与显著性，标注关键基因",
        "manhattan": "GWAS/QTL全局显著性概览，突出峰值位点",
        "heatmap_clustered": "行列双向聚类的热图，展示表达模式",
        "correlation_heatmap": "相关性矩阵热图，展示变量间关联强度",
        "box_violin": "展示组间数值分布差异",
        "raincloud": "云雨图：密度+箱线+散点，全面展示分布",
        "ridgeline": "山峦图：多组分布对比，适合时间序列或分组比较",
        "grouped_bar": "分组柱状图：多组定量比较",
        "enrichment_bubble": "展示GO/KEGG富集分析结果",
        "enrichment_circos": "圈图展示富集分析结果与基因关联",
        "forest_plot": "森林图：估计值与置信区间的可视化比较",
        "lollipop": "棒棒糖图：基因/位点标注的排名展示",
        "pca_plot": "PCA降维散点图：样本分组与聚类",
        "umap_plot": "UMAP降维散点图：细胞/样本嵌入可视化",
        "roc_curve": "ROC曲线：分类器性能评估",
        "km_survival": "Kaplan-Meier生存曲线",
        "sankey": "桑基图：流量/分类转化可视化",
        "network_graph": "网络图：节点与边的互作关系可视化",
        "upset_plot": "UpSet图：集合交集的定量可视化",
        "oncoplot": "Oncoplot：突变矩阵热图",
        "scatter": "散点图：两变量关联与分组对比，支持回归线",
        "stacked_area": "堆叠面积图：组成比例随时间/阶段的变化",
        "histogram_density": "直方图+密度曲线：数值分布的可视化与组间比较",
        "line_ribbon": "趋势线+置信带：有序变量的均值与不确定性范围",
        "qq_plot": "QQ图：GWAS p值的观察分位vs期望分位，含lambda注释",
        "pca_biplot": "PCA双标图：散点+载荷箭头，展示特征对分组的贡献",
        "fiber_photometry": "光纤光度计热图：多trial z-score比较vehicle与drug",
        "syllable_frequency": "音节/行为频率比较：分组点图+SEM误差棒",
        "peri_event_raster": "事件对齐栅格图：per-trial轨迹+均值+热图",
        "precision_recall_curve": "精确率-召回率曲线：不平衡数据集分类器评估",
        "ma_plot": "MA图：差异表达与平均表达量的关系，检测系统偏差",
        "paired_scatter": "配对散点图：前后/配对条件对比，连线显示配对关系",
        "regional_association": "区域关联图(Locus Zoom)：GWAS区域信号与LD着色",
        "genomic_segments": "基因组区间轨道：多类型特征的线性坐标标注",
        "circos_plot": "圈图：多轨道圆形基因组概览",
        "synteny_links": "共线性链接图：比较基因组学同源区段可视化",
    }

    def _load_catalog() -> dict:
        """Load catalog.yaml and normalize v3 format to v2 schema.

        v3 uses top-level ``templates`` key with ``id``, ``demo_png``, ``input_shape``
        and other fields.  The gallery UI expects ``charts`` with ``name``, ``demo``,
        ``data_type``, ``tags``, ``description``, etc.  This function transparently
        converts v3 → v2 so the rest of the codebase stays unchanged.
        """
        _cat_path = _PLOTTING_STATIC / "catalog.yaml"
        try:
            with open(_cat_path) as _f:
                raw = _yaml.safe_load(_f) or {}
        except Exception:
            raw = {}

        if not isinstance(raw, dict):
            return {"charts": []}

        # Already v2 format? Keep only records that can be rendered safely.
        if "charts" in raw:
            raw_charts = raw.get("charts")
            if not isinstance(raw_charts, list):
                return {"charts": []}
            return {"charts": [chart for chart in raw_charts if isinstance(chart, dict)]}

        # ---- v3 normalization ----
        charts = []
        templates = raw.get("templates")
        if not isinstance(templates, list):
            templates = []
        for tpl in templates:
            if not isinstance(tpl, dict):
                continue
            _id = tpl.get("id", "")
            _shape = tpl.get("input_shape", "")
            entry = {
                "name": _id,
                "title": tpl.get("title", ""),
                "description": tpl.get("description", _ID_DESC.get(_id, "")),
                "tier": tpl.get("tier", "P2"),
                "status": tpl.get("status", "planned"),
                "data_type": _shape,
                "required_fields": tpl.get("required_fields", []),
                "optional_fields": tpl.get("optional_fields", []),
                "visual_encodings": tpl.get("visual_encodings", {}),
                "reusable_for": tpl.get("reusable_for", []),
                "tags": tpl.get("tags", _SHAPE_TAGS.get(_shape, [])),
                "template": tpl.get("template", ""),
                "demo": tpl.get("demo_png", tpl.get("demo", "")),
                "interactive": tpl.get("interactive_html", tpl.get("interactive", "")),
                "visual_grammar": tpl.get("visual_grammar", ""),
            }
            charts.append(entry)

        return {"charts": charts}

    @app.get("/gallery", response_class=HTMLResponse)
    def gallery_route() -> str:
        charts = _load_catalog().get("charts", [])
        allowed = _gallery_asset_allowlist(charts=charts)
        rendered = [_catalog_chart_for_render(chart, allowed=allowed) for chart in charts]
        return gallery_page(charts=rendered)


    def _safe_gallery_relative_path(value: object) -> str | None:
        """Normalize a catalog path without allowing absolute/traversal paths."""
        raw = str(value or "")
        if not raw or "\\" in raw or "\x00" in raw:
            return None
        candidate = Path(raw)
        if candidate.is_absolute() or any(part in ("", ".", "..") for part in candidate.parts):
            return None
        return candidate.as_posix()

    def _gallery_asset_allowlist(*, charts: list[dict] | None = None) -> set[str]:
        allowed: set[str] = set()
        if charts is None:
            charts = _load_catalog().get("charts", [])
        chart_names: set[str] = set()
        for chart in charts:
            chart_name = str(chart.get("name", ""))
            if chart_name:
                chart_names.add(chart_name)
            suffixes_by_key = {
                "demo": {".png", ".jpg", ".jpeg", ".webp"},
                "interactive": {".html", ".htm"},
                "template": {".py", ".r"},
            }
            for key, suffixes in suffixes_by_key.items():
                relative = _safe_gallery_relative_path(chart.get(key))
                if relative and Path(relative).suffix.lower() in suffixes:
                    allowed.add(relative)
            for ext in (".py", ".R"):
                relative = _safe_gallery_relative_path(f"templates/{chart_name}{ext}")
                if chart_name and relative:
                    allowed.add(relative)

        try:
            with _GALLERY_FEEDBACK.open(encoding="utf-8") as feedback:
                for line in feedback:
                    try:
                        entry = _json.loads(line)
                    except (TypeError, ValueError):
                        continue
                    if entry.get("action") != "upload_script" or str(entry.get("chart", "")) not in chart_names:
                        continue
                    filename = Path(str(entry.get("filename", ""))).name
                    relative = _safe_gallery_relative_path(f"templates/{filename}")
                    if relative and Path(filename).suffix.lower() in (".py", ".r"):
                        allowed.add(relative)
        except OSError:
            pass
        return allowed

    def _safe_gallery_file(relative: str | None, *, allowed: set[str] | None = None) -> Path | None:
        """Resolve an allowlisted gallery file beneath the private gallery root."""
        if relative is None:
            return None
        if allowed is None:
            allowed = _gallery_asset_allowlist()
        if relative not in allowed:
            return None
        root = _PLOTTING_STATIC.resolve()
        target = (root / relative).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            return None
        return target

    @app.get("/gallery/static/{asset_path:path}", response_class=FileResponse)
    def gallery_static_asset(asset_path: str):
        """Serve only files explicitly referenced by the local gallery catalog."""
        relative = _safe_gallery_relative_path(asset_path)
        target = _safe_gallery_file(relative)
        if target is None:
            raise HTTPException(status_code=404, detail="gallery asset not found")
        response = FileResponse(target)
        if target.suffix.lower() in (".html", ".htm"):
            response.headers["Content-Security-Policy"] = (
                "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                "img-src 'self' data:; connect-src 'none'; frame-ancestors 'self'; base-uri 'none'"
            )
        return response

    @app.get("/gallery/static", include_in_schema=False)
    def gallery_static_root():
        raise HTTPException(status_code=404, detail="gallery asset not found")

    def _catalog_chart_for_render(chart: dict, *, allowed: set[str]) -> dict:
        """Remove catalog asset references that are absent or unsafe to display."""
        rendered = dict(chart)
        for key in ("demo", "interactive"):
            relative = _safe_gallery_relative_path(rendered.get(key))
            if _safe_gallery_file(relative, allowed=allowed) is None:
                rendered[key] = ""
        return rendered

    @app.get("/gallery/{chart_name}", response_class=HTMLResponse)
    def gallery_detail_route(chart_name: str) -> str:
        charts = _load_catalog().get("charts", [])
        chart = next((entry for entry in charts if entry.get("name") == chart_name), None)
        return gallery_detail_page(
            chart=_catalog_chart_for_render(chart, allowed=_gallery_asset_allowlist(charts=charts)) if chart else None,
            chart_name=chart_name,
        )

    def _chart_status(name: str, chart: dict) -> dict:
        """Build per-chart status: has_template, has_demo, template_lang, template_size."""
        tpl_path = chart.get("template", "")
        files_found = []
        for ext in (".py", ".R"):
            fname = f"{name}{ext}"
            relative = _safe_gallery_relative_path(f"templates/{fname}")
            fpath = _safe_gallery_file(relative)
            if fpath is not None:
                files_found.append({
                    "filename": fname,
                    "lang": "Python" if ext == ".py" else "R",
                    "size": fpath.stat().st_size,
                })
        # Also check explicit template path
        if tpl_path:
            relative = _safe_gallery_relative_path(tpl_path)
            full_tpl = _safe_gallery_file(relative)
            tpl_fname = Path(tpl_path).name
            if full_tpl is not None and not any(t["filename"] == tpl_fname for t in files_found):
                ext = Path(tpl_fname).suffix.lower()
                files_found.append({
                    "filename": tpl_fname,
                    "lang": "Python" if ext == ".py" else "R",
                    "size": full_tpl.stat().st_size,
                })
        demo_file = chart.get("demo", "")
        has_demo = _safe_gallery_file(_safe_gallery_relative_path(demo_file)) is not None
        return {
            "has_template": len(files_found) > 0,
            "has_demo": has_demo,
            "template_files": files_found,
        }



    @app.get("/api/gallery/catalog")
    def gallery_catalog_api(name: str = None, tier: str = None, status: str = None) -> dict:
        """Return full catalog with per-chart status (template/demo availability) and repo diff info."""
        catalog = _load_catalog()
        charts = catalog.get("charts", [])
        if name:
            charts = [c for c in charts if c.get("name") == name]
        if tier:
            charts = [c for c in charts if c.get("tier") == tier]
        if status:
            charts = [c for c in charts if c.get("status") == status]

        result = []
        for c in charts:
            info = _chart_status(c.get("name", ""), c)
            entry = {
                "name": c.get("name", ""),
                "title": c.get("title", ""),
                "tier": c.get("tier", "P2"),
                "status": c.get("status", "planned"),
                "data_type": c.get("data_type", ""),
                "tags": c.get("tags", []),
                "has_template": info["has_template"],
                "has_demo": info["has_demo"],
                "template_files": info["template_files"],
            }
            result.append(entry)
        return {"ok": True, "total": len(result), "charts": result}

    @app.get("/api/gallery/catalog/{chart_name}")
    def gallery_catalog_single_api(chart_name: str) -> dict:
        """Return single chart detail with template source code."""
        catalog = _load_catalog()
        chart = None
        for c in catalog.get("charts", []):
            if c.get("name") == chart_name:
                chart = c
                break
        if not chart:
            return {"ok": False, "error": f"Chart '{chart_name}' not found"}
        info = _chart_status(chart_name, chart)
        # Read template source code
        sources = {}
        for ext in (".py", ".R"):
            filename = f"{chart_name}{ext}"
            relative = _safe_gallery_relative_path(f"templates/{filename}")
            fpath = _safe_gallery_file(relative)
            if fpath is not None:
                try:
                    sources[filename] = fpath.read_text(encoding="utf-8", errors="replace")
                except Exception:
                    sources[filename] = "[Error reading file]"
        # Check explicit template path
        tpl_path = chart.get("template", "")
        if tpl_path:
            relative = _safe_gallery_relative_path(tpl_path)
            full_tpl = _safe_gallery_file(relative)
            tpl_fname = Path(tpl_path).name
            if full_tpl is not None and tpl_fname not in sources:
                try:
                    sources[tpl_fname] = full_tpl.read_text(encoding="utf-8", errors="replace")
                except Exception:
                    sources[tpl_fname] = "[Error reading file]"

        # Read demo image info
        demo_file = chart.get("demo", "")
        demo_info = None
        if demo_file:
            relative = _safe_gallery_relative_path(demo_file)
            demo_path = _safe_gallery_file(relative)
            if demo_path is not None:
                demo_info = {"filename": relative, "size": demo_path.stat().st_size, "url": f"/gallery/static/{relative}"}

        return {
            "ok": True,
            "chart": {
                **chart,
                "has_template": info["has_template"],
                "has_demo": info["has_demo"],
                "template_files": info["template_files"],
                "sources": sources,
                "demo": demo_info,
            },
        }

    @app.get("/api/gallery/template/{filename:path}")
    def gallery_template_source_api(filename: str) -> dict:
        """Read a single template file source code."""
        if "\\" in filename or "\x00" in filename:
            return {"ok": False, "error": "Invalid filename"}
        relative = _safe_gallery_relative_path(filename)
        if relative is None or not relative.startswith("templates/"):
            relative = _safe_gallery_relative_path(f"templates/{filename}")
        fpath = _safe_gallery_file(relative)
        if fpath is None:
            return {"ok": False, "error": f"Template file '{filename}' not found"}
        ext = fpath.suffix.lower()
        if ext not in (".py", ".r"):
            return {"ok": False, "error": "Only .py and .R files allowed"}
        try:
            content = fpath.read_text(encoding="utf-8", errors="replace")
        except Exception as e:
            return {"ok": False, "error": str(e)}
        return {"ok": True, "filename": relative, "lang": "Python" if ext == ".py" else "R", "content": content, "size": fpath.stat().st_size}

    @app.post("/api/gallery/submit")
    async def gallery_submit_api(request: Request) -> dict:
        """Retired unsafe generic uploader; use the typed script upload route."""
        raise HTTPException(
            status_code=410,
            detail="generic gallery upload retired; use /api/gallery/upload_script",
        )

    # ------------------------------------------------------------------
    # Gallery feedback API – approve/suggest/reject for chart templates
    # ------------------------------------------------------------------
    import json as _json
    from datetime import datetime as _dt, timezone as _tz
    _GALLERY_FEEDBACK = Path(os.environ.get("BRAIN_PLOTTING_DIR", "")) / "gallery_feedback.jsonl"

    @app.post("/api/gallery/feedback")
    async def gallery_feedback(request: Request) -> dict:
        """Store gallery feedback (approve/suggest/reject) for a chart template."""
        body = await request.json()
        chart = body.get("chart", "")
        action = body.get("action", "")  # approve, suggest, reject
        suggestion = body.get("suggestion", "")
        if not chart or action not in ("approve", "suggest", "reject"):
            return {"ok": False, "error": "Invalid chart or action"}
        entry = {
            "chart": chart,
            "action": action,
            "suggestion": suggestion,
            "timestamp": _dt.now(_tz.utc).isoformat(),
        }
        with open(_GALLERY_FEEDBACK, "a") as f:
            f.write(_json.dumps(entry) + "\n")
        return {"ok": True, "action": action, "chart": chart}

    # ------------------------------------------------------------------
    # Gallery script upload – accept source templates only
    # ------------------------------------------------------------------
    _TEMPLATE_DIR = Path(os.environ.get("BRAIN_PLOTTING_DIR", "")) / "templates"
    _MAX_SCRIPT_UPLOAD_BYTES = 2 * 1024 * 1024

    @app.post("/api/gallery/upload_script")
    async def gallery_upload_script(request: Request) -> dict:
        """Upload a script file for a chart template."""
        _TEMPLATE_DIR.mkdir(parents=True, exist_ok=True)
        form = await request.form()
        chart_name = form.get("chart_name", "")
        upload = form.get("file")
        description = form.get("description", "")

        if not chart_name or not upload or not hasattr(upload, "filename"):
            return {"ok": False, "error": "chart_name and file required"}

        raw_name = upload.filename or ""
        normalized_name = raw_name.replace("\\", "/")
        if not raw_name or normalized_name != Path(normalized_name).name:
            raise HTTPException(status_code=422, detail="filename must not contain directories")

        # Security: only allow specific extensions. The client filename is never
        # used as the destination filename.
        ext = Path(normalized_name).suffix.lower()
        if ext not in (".py", ".r"):
            raise HTTPException(status_code=422, detail="Only .py and .R files allowed")

        data = await upload.read(_MAX_SCRIPT_UPLOAD_BYTES + 1)
        if len(data) > _MAX_SCRIPT_UPLOAD_BYTES:
            raise HTTPException(status_code=413, detail="script upload exceeds 2 MiB")
        if not data:
            raise HTTPException(status_code=422, detail="script upload is empty")

        template_root = _TEMPLATE_DIR.resolve()
        fname = f"{uuid4().hex}{ext}"
        dest = (template_root / fname).resolve()
        if not dest.is_relative_to(template_root) or dest.parent != template_root:
            raise HTTPException(status_code=422, detail="invalid upload destination")
        with dest.open("xb") as output:
            output.write(data)

        # Log to feedback
        entry = {
            "chart": chart_name,
            "action": "upload_script",
            "filename": fname,
            "description": description,
            "size_bytes": len(data),
            "timestamp": _dt.now(_tz.utc).isoformat(),
        }
        with open(_GALLERY_FEEDBACK, "a") as f:
            f.write(_json.dumps(entry) + "\n")

        return {"ok": True, "filename": fname, "size": len(data)}

    # ------------------------------------------------------------------
    # Custom palette submission
    # ------------------------------------------------------------------
    _CUSTOM_PALETTES = Path(os.environ.get("BRAIN_PLOTTING_DIR", "")) / "custom_palettes.jsonl"

    @app.post("/api/gallery/palette_submit")
    async def gallery_palette_submit(request: Request) -> dict:
        """Accept a custom palette submission and append to JSONL."""
        body = await request.json()
        name = (body.get("name") or "").strip()
        colors = body.get("colors") or []
        description = (body.get("description") or "").strip()
        source = (body.get("source") or "").strip()

        if not name:
            return {"ok": False, "error": "Palette name is required"}
        if not isinstance(colors, list) or len(colors) < 3:
            return {"ok": False, "error": "At least 3 colors are required"}
        # Validate hex format
        import re as _re
        for c in colors:
            if not _re.match(r"^#[0-9A-Fa-f]{3,8}$", str(c)):
                return {"ok": False, "error": f"Invalid hex color: {c}"}

        entry = {
            "name": name,
            "colors": colors,
            "description": description,
            "source": source,
            "timestamp": _dt.now(_tz.utc).isoformat(),
        }
        try:
            _CUSTOM_PALETTES.parent.mkdir(parents=True, exist_ok=True)
            with open(_CUSTOM_PALETTES, "a") as f:
                f.write(_json.dumps(entry) + "\n")
        except Exception as e:
            return {"ok": False, "error": str(e)}

        return {"ok": True, "name": name, "colors_count": len(colors)}


    # ------------------------------------------------------------------
    # Security Monitor – collects data from DO VPS + Proxy VPS
    # ------------------------------------------------------------------
    import subprocess as _sp

    def _collect_do_security() -> dict:
        """Collect security status from the local DO VPS."""
        result = {
            "ssh_port": "50022",
            "f2b_banned": [],
            "f2b_total": 0,
            "ufw_rules": [],
            "top_attackers": [],
            "uptime": "?",
            "sysctl": {},
        }
        try:
            out = _sp.run(["fail2ban-client", "status", "sshd"], capture_output=True, text=True, timeout=5).stdout
            import re as _re
            banned_match = _re.search(r"Banned IP list:\s*(.*)", out)
            total_match = _re.search(r"Total banned:\s*(\d+)", out)
            if banned_match:
                ips = banned_match.group(1).strip().split()
                result["f2b_banned"] = ips
            if total_match:
                result["f2b_total"] = int(total_match.group(1))
        except Exception:
            pass
        try:
            out = _sp.run(["ufw", "status", "numbered"], capture_output=True, text=True, timeout=5).stdout
            import ipaddress as _ip
            for line in out.splitlines():
                if "[" in line and ("ALLOW" in line or "REJECT" in line or "DENY" in line or "LIMIT" in line):
                    parts = line.strip().split()
                    action = next((p for p in parts if p in ("ALLOW", "REJECT", "DENY", "LIMIT")), "")
                    if not action:
                        continue
                    to_idx = parts.index(action) - 1 if action in parts else -1
                    to_port = parts[to_idx] if to_idx >= 0 else ""
                    comment = ""
                    if "#" in line:
                        comment = line.split("#", 1)[1].strip()
                    # Skip fail2ban auto-REJECT/DENY lines (no meaningful comment)
                    if action in ("REJECT", "DENY") and not comment:
                        continue
                    result["ufw_rules"].append({"action": action, "to": to_port, "comment": comment})
        except Exception:
            pass
        try:
            out = _sp.run(
                ["bash", "-c", "grep 'Failed password' /var/log/auth.log 2>/dev/null | grep -oP '(\\d{1,3}\\.){3}\\d{1,3}' | sort | uniq -c | sort -rn | head -8"],
                capture_output=True, text=True, timeout=5
            ).stdout
            for line in out.strip().splitlines():
                parts = line.strip().split()
                if len(parts) >= 2:
                    result["top_attackers"].append({"ip": parts[1], "count": int(parts[0])})
        except Exception:
            pass
        try:
            result["uptime"] = _sp.run(["uptime", "-p"], capture_output=True, text=True, timeout=3).stdout.strip()
        except Exception:
            pass
        try:
            syn = _sp.run(["sysctl", "-n", "net.ipv4.tcp_syncookies"], capture_output=True, text=True, timeout=3).stdout.strip()
            redir = _sp.run(["sysctl", "-n", "net.ipv4.conf.all.accept_redirects"], capture_output=True, text=True, timeout=3).stdout.strip()
            fwd = _sp.run(["sysctl", "-n", "net.ipv4.ip_forward"], capture_output=True, text=True, timeout=3).stdout.strip()
            result["sysctl"] = {"syncookies": syn == "1", "accept_redirects": redir != "0", "ip_forward": fwd != "0"}
        except Exception:
            pass
        return result

    def _collect_proxy_xui() -> list[dict]:
        """Fetch x-ui inbound traffic data via API (runs in parallel with SSH)."""
        proxy_traffic = []
        XUI_URL = os.environ.get("BRAIN_XUI_URL", "")
        XUI_USER = os.environ.get("BRAIN_XUI_USER", "")
        XUI_PASS = os.environ.get("BRAIN_XUI_PASS", "")
        if not XUI_URL:
            return proxy_traffic
        try:
            import ssl as _ssl
            import urllib.request as _ur
            import http.cookiejar as _cj
            import urllib.parse as _up
            ctx = _ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = _ssl.CERT_NONE
            cj = _cj.CookieJar()
            opener = _ur.build_opener(_ur.HTTPCookieProcessor(cj), _ur.HTTPSHandler(context=ctx))
            login_data = _up.urlencode({"username": XUI_USER, "password": XUI_PASS}).encode()
            req = _ur.Request(XUI_URL + "/login", data=login_data)
            opener.open(req, timeout=8)
            req = _ur.Request(XUI_URL + "/panel/api/inbounds/list")
            resp = opener.open(req, timeout=8)
            import json as _json
            data = _json.loads(resp.read().decode())
            for ib in data.get("obj", []):
                clients_data = []
                for cs in ib.get("clientStats", []):
                    clients_data.append({
                        "email": cs.get("email", "?"),
                        "up": cs.get("up", 0),
                        "down": cs.get("down", 0),
                        "enable": cs.get("enable", False),
                    })
                proxy_traffic.append({
                    "name": ib.get("remark", "?"),
                    "proto": ib.get("protocol", "?"),
                    "port": ib.get("port", 0),
                    "up": ib.get("up", 0),
                    "down": ib.get("down", 0),
                    "enable": ib.get("enable", False),
                    "clients": clients_data,
                })
        except Exception:
            pass
        return proxy_traffic

    def _collect_proxy_ssh() -> dict:
        """Fetch proxy VPS security data via SSH (runs in parallel with XUI)."""
        _ssh_key = os.environ.get("BRAIN_SSH_KEY", os.path.expanduser("~/.ssh/id_rsa"))
        _ssh_port = os.environ.get("BRAIN_SSH_PORT", "22")
        _ssh_host = os.environ.get("BRAIN_PROXY_HOST", "")
        proxy_status = {"f2b_banned": [], "f2b_total": 0,
                        "ssh_port": _ssh_port, "ufw_rules": [], "top_attackers": [], "uptime": "?", "sysctl": {}}
        import re as _re, logging as _logging
        _ssh_logger = _logging.getLogger("brain.security")
        _ssh_cmd = [
            "ssh", "-o", "StrictHostKeyChecking=no", "-o", "ConnectTimeout=8",
            "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=2",
            "-i", _ssh_key, "-p", _ssh_port, _ssh_host,
            "echo '===F2B==='; fail2ban-client status sshd 2>/dev/null || echo 'f2b-err'; "
            "echo '===UFW==='; ufw status numbered 2>/dev/null || echo 'ufw-err'; "
            "echo '===UPTIME==='; uptime -p; "
            "echo '===SYSCTL==='; sysctl -n net.ipv4.tcp_syncookies net.ipv4.conf.all.accept_redirects net.ipv4.ip_forward"
        ]
        out = None
        try:
            out = _sp.run(_ssh_cmd, capture_output=True, text=True, timeout=15)
            if out.returncode != 0 or not out.stdout.strip():
                _ssh_logger.warning("SSH RC=%s stderr=%s", out.returncode, out.stderr[:200])
                out = None
        except _sp.TimeoutExpired:
            _ssh_logger.warning("SSH timed out (15s)")
        if out and out.returncode == 0 and out.stdout.strip():
            _ssh_logger.info("SSH success RC=%s stdout_len=%s", out.returncode, len(out.stdout))
            text = out.stdout
            sections = text.split("===")
            # Parse fail2ban
            if "F2B" in text:
                f2b_section = text.split("===F2B===")[1].split("===UFW===")[0] if "===UFW===" in text else text.split("===F2B===")[1]
                banned_match = _re.search(r"Banned IP list:\s*(.*)", f2b_section)
                total_match = _re.search(r"Total banned:\s*(\d+)", f2b_section)
                if banned_match:
                    proxy_status["f2b_banned"] = banned_match.group(1).strip().split()
                if total_match:
                    proxy_status["f2b_total"] = int(total_match.group(1))
            # Parse UFW
            if "UFW" in text:
                ufw_section = text.split("===UFW===")[1].split("===UPTIME===")[0] if "===UPTIME===" in text else ""
                import ipaddress as _ip
                for line in ufw_section.splitlines():
                    if "[" in line and ("ALLOW" in line or "REJECT" in line or "DENY" in line):
                        parts = line.strip().split()
                        action = next((p for p in parts if p in ("ALLOW", "REJECT", "DENY", "LIMIT")), "")
                        if not action:
                            continue
                        to_idx = parts.index(action) - 1 if action in parts else -1
                        to_port = parts[to_idx] if to_idx >= 0 else ""
                        comment = ""
                        if "#" in line:
                            comment = line.split("#", 1)[1].strip()
                        # Skip fail2ban auto-REJECT/DENY lines (no meaningful comment)
                        if action in ("REJECT", "DENY") and not comment:
                            continue
                        proxy_status["ufw_rules"].append({"action": action, "to": to_port, "comment": comment})
            # Parse uptime
            if "UPTIME" in text:
                uptime_section = text.split("===UPTIME===")[1].split("===SYSCTL===")[0] if "===SYSCTL===" in text else ""
                proxy_status["uptime"] = uptime_section.strip()
            # Parse sysctl
            if "SYSCTL" in text:
                sysctl_section = text.split("===SYSCTL===")[1].strip().splitlines()
                if len(sysctl_section) >= 3:
                    proxy_status["sysctl"] = {
                        "syncookies": sysctl_section[0].strip() == "1",
                        "accept_redirects": sysctl_section[1].strip() != "0",
                        "ip_forward": sysctl_section[2].strip() != "0",
                    }
        else:
            _ssh_logger.warning("SSH failed: no data")

        return proxy_status

    @app.get("/api/security", response_model=None)
    def security_api() -> dict:
        data = _collect_dashboard_data()
        return {"do": data["do"], "proxy": data["proxy_status"], "proxy_traffic": data["proxy_traffic"]}

    # ------------------------------------------------------------------
    # Settings page
    # ------------------------------------------------------------------

    _PROFILE_PATH = Path(os.environ.get("BRAIN_PROFILE_PATH", str(Path.home() / "ops/brain/profile.json")))
    _PROFILE_DEFAULTS = {
        "display_name": "探索者",
        "avatar_url": "",
        "theme": "light",
        "lang": "zh",
    }

    def _read_profile() -> dict[str, str]:
        profile = dict(_PROFILE_DEFAULTS)
        try:
            if _PROFILE_PATH.exists():
                data = json.loads(_PROFILE_PATH.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    for key in profile:
                        if isinstance(data.get(key), str):
                            profile[key] = data[key]
        except Exception:
            pass
        return profile

    def _write_profile(profile: dict[str, str]) -> dict[str, str]:
        cleaned = dict(_PROFILE_DEFAULTS)
        for key in cleaned:
            val = str(profile.get(key, "")).strip()
            cleaned[key] = val
        if cleaned["theme"] not in {"light", "modern-dark"}:
            cleaned["theme"] = _PROFILE_DEFAULTS["theme"]
        if cleaned["lang"] not in {"zh", "en"}:
            cleaned["lang"] = _PROFILE_DEFAULTS["lang"]
        if len(cleaned["display_name"]) > 40:
            cleaned["display_name"] = cleaned["display_name"][:40]
        avatar_url = cleaned["avatar_url"]
        if len(avatar_url) > 2048:
            raise HTTPException(status_code=413, detail="avatar URL too large")
        if avatar_url:
            parsed_avatar = urlparse(avatar_url)
            is_https = parsed_avatar.scheme == "https" and bool(parsed_avatar.netloc)
            is_local_path = (
                not parsed_avatar.scheme
                and not parsed_avatar.netloc
                and avatar_url.startswith("/")
                and not avatar_url.startswith("//")
                and "\\" not in avatar_url
                and all(ord(char) >= 32 and ord(char) != 127 for char in avatar_url)
            )
            if not (is_https or is_local_path):
                raise HTTPException(status_code=422, detail="avatar URL must use HTTPS or a local absolute path")
        _PROFILE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = _PROFILE_PATH.with_suffix(".tmp")
        tmp_path.write_text(json.dumps(cleaned, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp_path.replace(_PROFILE_PATH)
        return cleaned

    def _settings_page(*, error="", success=""):
        return workspace_settings_page(profile=_read_profile(), error=error, success=success,
                                       pipeline=knowledge_pipeline(), auth_enabled=auth_enabled,
                                       password_enabled=bool(config.auth_username))

    @app.get("/settings", response_class=HTMLResponse)
    def settings_get() -> str:
        return _settings_page()

    @app.get("/profile", response_class=HTMLResponse)
    def profile_get():
        return RedirectResponse("/settings", status_code=301)

    @app.get("/api/settings/profile")
    def settings_profile_get() -> dict[str, str]:
        return _read_profile()

    @app.post("/api/settings/profile")
    def settings_profile_post(
        display_name: str = Form(""),
        avatar_url: str = Form(""),
        theme: str = Form("light"),
        lang: str = Form("zh"),
    ) -> dict[str, object]:
        profile = _write_profile({
            "display_name": display_name,
            "avatar_url": avatar_url,
            "theme": theme,
            "lang": lang,
        })
        return {"ok": True, "profile": profile}

    @app.get("/api/health")
    def api_health():
        """Server-side health check for external services."""
        import asyncio
        services = []  # Configure via BRAIN_HEALTH_SERVICES env var (JSON list)
        results = {}
        def check_one(svc):
            start = _time.monotonic()
            try:
                r = httpx.get(svc["url"], timeout=6, follow_redirects=True)
                ms = int((_time.monotonic() - start) * 1000)
                results[svc["name"]] = {"alive": r.status_code < 500, "ms": ms}
            except Exception:
                ms = int((_time.monotonic() - start) * 1000)
                results[svc["name"]] = {"alive": False, "ms": ms}
        with ThreadPoolExecutor(max_workers=3) as pool:
            futures = [pool.submit(check_one, s) for s in services]
            for f in as_completed(futures):
                f.result()
        return results

    password_change_lock = Lock()

    @app.post("/settings/password")
    def settings_password(request: Request, current_password: str = Form(""), new_password: str = Form(""), confirm_password: str = Form("")):
        if not config.auth_username:
            return HTMLResponse(_settings_page(error="当前使用访问令牌登录，令牌由服务配置管理"), status_code=400)
        with password_change_lock:
            if current_password != config.auth_password:
                return HTMLResponse(_settings_page(error="当前密码不正确"), status_code=400)
            if new_password != confirm_password:
                return HTMLResponse(_settings_page(error="两次输入的新密码不一致"), status_code=400)
            if len(new_password) < 6:
                return HTMLResponse(_settings_page(error="密码至少6个字符"), status_code=400)
            if any(ch in new_password for ch in "\0\r\n"):
                return HTMLResponse(_settings_page(error="密码中请勿使用换行符或空字符"), status_code=400)
            try:
                save_login_password(sync_root, new_password)
            except (OSError, UnicodeError):
                return HTMLResponse(_settings_page(error="密码保存失败，当前密码仍可使用"), status_code=503)
            # Browser login credentials and agent access tokens have separate lifetimes.
            object.__setattr__(config, "auth_password", new_password)
        return _set_auth_cookie(HTMLResponse(_settings_page(success="密码已更新")), request)

    # ------------------------------------------------------------------
    # Portable Brain loop protocol + installable skill package
    # ------------------------------------------------------------------
    from hermes.skill_routes import register_skill_routes
    register_skill_routes(app, sync_root, scoped_registry=scoped_registry)
    register_brain_protocol_routes(app, repo=repo, sync_root=sync_root, scoped_registry=scoped_registry)
    proposal_followup.register_routes(app, repo, scoped_registry, owner_auth_enabled=auth_enabled)
    register_source_protocol_routes(app, config=config, session_cookie_value=_make_cookie_value(), scoped_registry=scoped_registry)

    # ------------------------------------------------------------------
    # Gold-pair labeling UI (auth-protected; MUST be before SPA catch-all)
    # ------------------------------------------------------------------
    register_label_gold_routes(app)

    # ------------------------------------------------------------------
    # SPA fallback: redirect unknown non-API paths to /
    # ------------------------------------------------------------------
    @app.get("/{path:path}", response_class=HTMLResponse, include_in_schema=False)
    def spa_fallback(path: str):
        """Catch-all: redirect unknown page routes to homepage for SPA-like UX."""
        # Skip API, exports, static, gallery routes (they have their own handlers)
        if path.startswith(("api/", "exports/", "gallery/", "login", "label-gold")):
            from fastapi import HTTPException
            raise HTTPException(status_code=404, detail="Not found")
        return RedirectResponse(url="/", status_code=302)

    # ------------------------------------------------------------------
    # Admin: hot-reload templates without full restart
    # ------------------------------------------------------------------
    @app.post("/api/admin/reload")
    def admin_reload_templates(request: Request) -> dict:
        """Hot-reload hermes.templates module (no process restart needed)."""
        if auth_enabled and not _has_valid_cookie(request):
            from fastapi import HTTPException
            raise HTTPException(status_code=403, detail="Admin authentication required")
        import importlib
        from hermes import templates as _tmpl_mod
        try:
            importlib.reload(_tmpl_mod)
            # Re-bind all template functions in this module's scope
            from hermes.templates import (
                dashboard_page, gallery_page, knowledge_detail_page, knowledge_tree_page as knowledge_page,
                linuxdo_board_page, login_page, profile_page,
                review_detail_page, review_queue_page,
                security_page, settings_page,
            )
            return {"ok": True, "message": "Templates reloaded successfully"}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    _start_bg_runtime_if_needed(repo, config, exporter)

    return app
# ---------------------------------------------------------------------------
# Background runtime loop: scan + retrospect + rebuild exports
# Runs inside the serve process to avoid a second process competing for SQLite.
# ---------------------------------------------------------------------------
import threading as _threading
import logging as _logging

_bg_logger = _logging.getLogger("hermes.bg_runtime")
_bg_logger.setLevel(_logging.INFO)

_bg_started = False

def _bg_runtime_loop(repo: HermesRepository, config: HermesConfig, exporter: ExportCompiler, *, interval: int = 120, retrospect_interval: int = 10):
    """Background thread that periodically runs scan_cycle + rebuild + retrospect."""
    from hermes.runtime import HermesRuntime
    from hermes.ingest import IngestionService
    runtime = HermesRuntime(config=config, repo=repo)
    cycle = 0
    _bg_logger.info("background runtime loop started (scan every %ds, retrospect every %d cycles)", interval, retrospect_interval)
    while True:
        try:
            runtime.run_scan_cycle()
            pipeline_result = runtime.run_knowledge_pipeline()
            _bg_logger.info("knowledge pipeline cycle %d: %s", cycle, pipeline_result)
            runtime.rebuild_exports()
            if cycle % retrospect_interval == 0:
                result = runtime.run_retrospect_cycle()
                _bg_logger.info("retrospect cycle %d: %s", cycle, result)
            cycle += 1
        except Exception as exc:
            _bg_logger.warning("background cycle %d error: %s", cycle, exc)
        _threading.Event().wait(timeout=interval)


def _start_bg_runtime_if_needed(repo: HermesRepository, config: HermesConfig, exporter: ExportCompiler):
    """Start the background runtime loop once per process."""
    global _bg_started
    if _bg_started:
        return
    _bg_started = True
    t = _threading.Thread(
        target=_bg_runtime_loop,
        args=(repo, config, exporter),
        kwargs={"interval": 120, "retrospect_interval": 10},
        daemon=True,
        name="hermes-bg-runtime",
    )
    t.start()
    _bg_logger.info("background runtime thread launched")
