"""Authenticated HTTP + UI surface for the private skill registry.

Server-side counterpart of ``scripts/skill_sync.py`` (the CLI client) and the
storage layer ``hermes/skill_registry.py``. This module is route/transport
only: every lifecycle rule — post-check validation, auto-publish of immutable
revisions, optimistic concurrency via ``base_revision``, hash re-verification,
"blocked while installed" deletes — is delegated to
:class:`~hermes.skill_registry.SkillRegistry`. Nothing here executes skill
content, and nothing writes outside ``sync_root``.

The parent application (``hermes.app.create_app``) is the only intended
caller of :func:`register_skill_routes`; it owns the global auth stack
(``TokenAuthMiddleware`` + ``CSRFMiddleware``), which keeps these pages and
APIs behind the workspace login. The module deliberately does NOT import
``hermes.app`` (no circular import) and registers routes on the app it is
given, before the SPA catch-all.

Request/response contract (server = authority; mirrored from the CLI's
ground-truth shapes — if either side changes, fix both together):

* ``GET /api/skills[?kind=owned|external&include_deleted=…]`` → registry
  ``list()`` result; each skill also carries ``name`` and ``latest_revision``
  aliases for pull clients.
* ``POST /api/skills/NAME/revisions`` — body ``{"kind", "source", "agent",
  "base_revision", "files": {relpath: base64}, "note"?}``. ``base_revision``
  accepts int, decimal string, ``"rN"`` or ``""``/missing (0 → new skill);
  a stale or empty base on an existing skill is a 409 conflict, exactly like
  the registry's optimistic-concurrency semantics. Success returns the
  registry publish result (``{"status": "published", "revision": N, …}``).
* ``GET /api/skills/NAME[?revision=N]`` → registry ``detail()`` plus
  ``name``/``latest_revision`` aliases; ``files`` is the manifest of the
  *pinned* revision. ``GET /api/skills/NAME/revisions`` returns just the
  history list.
* ``GET /api/skills/NAME/files/PATH[?revision=N]`` → RAW BYTES (not JSON)
  with ``Content-Disposition: attachment``, ``application/octet-stream`` and
  ``X-Content-Type-Options: nosniff``, so stored HTML/SVG/SVG-in-HTML can
  never execute in a browser context. The ETag is the file's sha256.
* ``POST /api/skills/NAME/usage`` — CLI shape ``{"event_id", "agent",
  "kind": "read"|"execute"}`` (registry-native ``action`` also accepted);
  telemetry only, idempotent on ``event_id``.
* ``POST /api/skills/NAME/installations`` — CLI shape ``{"agent",
  "revision", "status": "installed"|"partial"|"uninstalled"}`` or
  registry-native ``{"agent", "action": "install"|"uninstall", "revision"}``.
  ``"partial"`` reports a divergent local copy; the registry still records
  the pinned revision as an installation row and the response echoes
  ``reported_status``.
* ``GET /api/skills/NAME/diff?from_revision=A&to_revision=B`` → per-file
  status, sizes, hashes and capped ``text_diff``.
* ``DELETE /api/skills/NAME`` — body ``{"agent", "base_revision"}``; blocked
  (400) while any agent still has the skill installed.

Request bodies for writes are capped at ~registry ``max_total_bytes``
(base64 inflation + slack): larger bodies get 413 before JSON parsing.
The effective registry limits stay at the conservative
``skill_registry.DEFAULT_LIMITS`` unless the operator opts in via
``BRAIN_SKILL_REGISTRY_LIMITS`` (see ``skill_registry.limits_from_env``;
values are clamped to ``LIMIT_CEILINGS`` = 1000 files / 4 MiB per file /
64 MiB per revision, mirroring the gallery bridge bundle scope). Registry
errors map to 400/404/409 per ``skill_registry.HTTP_STATUS``; a
failed publish leaves the previously published revision fully intact.

Scoped tokens: scoped bearer tokens get bounded, per-skill authority. A
scoped record may carry an optional ``skills`` allowlist (exact skill ids);
without a non-empty allowlist no skill asset is reachable even when
``skills:read``/``skills:write``/``skills:usage``/``skills:install``
permissions are set (default deny). ``ScopedPrincipalRegistry.authorize_http``
lets ``TokenAuthMiddleware`` pass only: ``GET /api/skills`` with read
authority, and individual ``/api/skills/{name}`` paths whose exact id is
allowlisted and whose operation matches the permission (read → ``skills:read``
or ``skills:write``, publish → ``skills:write``, usage → ``skills:usage``,
install reports → ``skills:install``). DELETE is never granted to a scoped
token, and the browser pages under ``/skills`` are never granted either. As
defense in depth every handler re-checks the same rule (see
``_enforce_scoped_authority``), the list handler filters rows down to the
allowlist so unlisted skills never leak metadata, and usage/install/publish
requests must report the authenticated actor's own name — impersonating
another agent is rejected.

Browser UI: ``/skills`` is a compact, proposal-like inventory (owned/external
filter pills, usage frequency, last use, installations, revision/update
history); ``/skills/NAME`` is a detail page with a file selector, text
editor, save-as-new-revision (using ``base_revision``), diff, revision
history and install/uninstall/delete controls. Pages reuse the shared
workspace shell (``hermes.workspace.shell``); all dynamic values are
HTML-escaped, page data reaches the editor JS as a single JSON blob, and
mutating calls from the page go through the JSON API above, relying on the
existing CSRF checks (valid bearer, ``X-CSRF-Token``, or same-origin
Origin/Referer — see ``hermes.auth.CSRFMiddleware``). Binary files are
download-only in the editor. Skill assets stay private: the store lives
under gitignored ``sync_root`` and never enters the public git tree.
"""
from __future__ import annotations

import base64
import json
import re
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse

from hermes.scoped_auth import ScopedPrincipalRegistry
from hermes.skill_registry import (
    HTTP_STATUS,
    SkillNotFound,
    SkillRegistry,
    SkillRegistryError,
    limits_from_env,
)
from hermes.workspace import e, icon, shell

__all__ = ["register_skill_routes"]


# ---------------------------------------------------------------------------
# Route-level validation helpers
# ---------------------------------------------------------------------------

_ROUTE_NAME_RE = re.compile(r"^[A-Za-z0][A-Za-z0-9._-]{0,127}$")
_BODY_SLACK_BYTES = 65_536
_LIST_KINDS = ("", "all", "owned", "external")
_USAGE_KINDS = ("read", "execute")
_INSTALL_STATUS_TO_ACTION = {
    "installed": "install",
    "partial": "install",
    "uninstalled": "uninstall",
    "uninstall": "uninstall",
}


def _registry_error(exc: SkillRegistryError) -> HTTPException:
    """Map a registry failure onto the matching HTTP error."""
    return HTTPException(status_code=HTTP_STATUS.get(type(exc), 500), detail=str(exc))


def _check_route_name(name: str) -> None:
    if not _ROUTE_NAME_RE.match(name or ""):
        raise HTTPException(status_code=400, detail="invalid skill name")


def _check_file_path(path: str) -> None:
    if not path or path.startswith("/") or path.startswith("~") or "\\" in path or "\x00" in path:
        raise HTTPException(status_code=400, detail="invalid file path")
    for segment in path.split("/"):
        if segment in ("", ".", ".."):
            raise HTTPException(status_code=400, detail="invalid file path")


def _revision_param(value: Any, *, field: str) -> int | None:
    """Coerce a revision from int, ``"3"``, ``"r3"``; ``None``/``""`` → None."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise HTTPException(status_code=400, detail=f"{field} must be a revision number")
    if isinstance(value, int):
        if value < 0:
            raise HTTPException(
                status_code=400, detail=f"{field} must be a non-negative revision number"
            )
        return value
    text = str(value).strip()
    if text[:1] in ("r", "R") and len(text) > 1:
        text = text[1:]
    if text.isdigit():
        return int(text)
    raise HTTPException(status_code=400, detail=f"{field} must be a revision number")


def _max_body_bytes(registry: SkillRegistry) -> int:
    """Cap request bodies just above registry ``max_total_bytes`` (base64)."""
    total = int(registry.limits.get("max_total_bytes", 10_000_000))
    return total * 4 // 3 + _BODY_SLACK_BYTES


async def _read_json_object(request: Request, *, cap: int) -> dict:
    """Read a JSON object body, refusing oversized payloads with 413."""
    declared = request.headers.get("content-length")
    if declared:
        try:
            declared_len = int(declared)
        except ValueError as exc:
            raise HTTPException(
                status_code=400, detail="invalid Content-Length header"
            ) from exc
        if declared_len > cap:
            raise HTTPException(
                status_code=413, detail=f"request body exceeds {cap} bytes"
            )
    body = await request.body()
    if len(body) > cap:
        raise HTTPException(status_code=413, detail=f"request body exceeds {cap} bytes")
    if not body:
        raise HTTPException(status_code=400, detail="request body must be a JSON object")
    try:
        payload = json.loads(body)
    except json.JSONDecodeError as exc:
        raise HTTPException(
            status_code=400, detail=f"invalid JSON body: {exc}"
        ) from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="request body must be a JSON object")
    return payload


def _scoped_record(request: Request) -> dict | None:
    """Resolve the request's bearer token to a scoped principal record.

    Global tokens (not present in the scoped registry), cookie/session
    principals, and stacks without a scoped registry return ``None`` — the
    outer ``TokenAuthMiddleware`` remains their authority.
    """
    scoped_registry = getattr(request.app.state, "skill_scoped_registry", None)
    if scoped_registry is None:
        return None
    header = request.headers.get("authorization", "")
    if not header.startswith("Bearer "):
        return None
    return scoped_registry.record_for_request(request)


# Operation → permissions that grant it. "ui" and "delete" have no granting
# permission: scoped tokens never get the browser pages or asset deletion.
_SCOPED_SKILL_OPERATIONS = {
    "read": frozenset({"skills:read", "skills:write"}),
    "write": frozenset({"skills:write"}),
    "usage": frozenset({"skills:usage"}),
    "install": frozenset({"skills:install"}),
    "ui": frozenset(),
    "delete": frozenset(),
}


def _enforce_scoped_authority(
    request: Request, *, operation: str, skill_id: str | None = None
) -> None:
    """Reject scoped bearer tokens outside their bounded skill authority.

    The global ``TokenAuthMiddleware`` (via
    ``ScopedPrincipalRegistry.authorize_http``) is the primary gate; this
    guard is defense in depth for stacks where the outer middleware is
    absent (unit tests) or later extended, and mirrors its rules exactly:

    * browser pages (``operation="ui"``) and deletion
      (``operation="delete"``) are always rejected for scoped tokens;
    * the operation's permission must be present on the record;
    * a request naming an individual skill must name one listed in the
      record's ``skills`` allowlist (exact id; an absent or empty allowlist
      denies every skill even when permissions are set).

    ``operation="read"`` with no ``skill_id`` (the list endpoint) passes the
    permission check; the handler filters rows down to the allowlist.
    """
    record = _scoped_record(request)
    if record is None:
        return  # global token or unknown token: outer middleware decides
    if operation in ("ui", "delete"):
        raise HTTPException(
            status_code=403,
            detail="scoped tokens cannot use the skill UI or delete skill assets",
        )
    permissions = set(record.get("permissions") or [])
    required = _SCOPED_SKILL_OPERATIONS.get(operation, frozenset())
    if not permissions.intersection(required):
        raise HTTPException(
            status_code=403,
            detail="scoped token has no explicit authority for the skill registry",
        )
    if skill_id is not None and skill_id not in (record.get("skills") or frozenset()):
        raise HTTPException(
            status_code=403,
            detail="skill is not in the scoped token's allowlist",
        )


def _enforce_scoped_actor(request: Request, payload: dict) -> None:
    """Bind usage/install/publish requests to the authenticated actor.

    A scoped token reporting telemetry or publishing a revision must name
    itself as the ``agent``; any other agent name is impersonation and is
    rejected, so every recorded event keeps the authenticated identity.
    """
    record = _scoped_record(request)
    if record is None:
        return
    agent = payload.get("agent")
    if not isinstance(agent, str) or agent.strip() != record.get("actor"):
        raise HTTPException(
            status_code=403,
            detail="scoped token must act as its own authenticated actor",
        )


# ---------------------------------------------------------------------------
# Formatting helpers (display only; everything is escaped at render time)
# ---------------------------------------------------------------------------


def _fmt_bytes(size: Any) -> str:
    value = float(size or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024.0 or unit == "GB":
            if unit == "B":
                return f"{int(value)} {unit}"
            return f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{int(value)} GB"


def _fmt_when(timestamp: Any) -> str:
    text = str(timestamp or "")
    return text.replace("T", " ")[:16]


def _skill_href(name: str) -> str:
    return "/skills/" + quote(str(name), safe="")


# ---------------------------------------------------------------------------
# Browser pages (shared workspace shell)
# ---------------------------------------------------------------------------


def _list_record_html(row: dict) -> str:
    name = str(row["skill_id"])
    href = _skill_href(name)
    kind_tag = (
        '<span class="tag green">自有</span>'
        if row.get("kind") == "owned"
        else '<span class="tag purple">外部</span>'
    )
    extra_tags = ""
    if row.get("kind") == "external" and row.get("source"):
        extra_tags += f'<span class="tag amber" title="{e(row["source"])}">来源</span>'
    if row.get("status") == "deleted":
        extra_tags += '<span class="tag red">已删除</span>'
    usage = row.get("usage") or {}
    installs = int(row.get("active_installations") or 0)
    install_tag = f'<span class="tag green">{installs} 安装</span>' if installs else ""
    read_count = int(usage.get("read") or 0)
    execute_count = int(usage.get("execute") or 0)
    revision_count = int(row.get("revision_count") or 1)
    description = e(row.get("description") or "")
    updated = e(_fmt_when(row.get("updated_at")))
    last_use = e(_fmt_when(row.get("last_use"))) or "—"
    file_count = int(row.get("file_count") or 0)
    size_text = _fmt_bytes(row.get("total_bytes"))
    current_revision = int(row.get("current_revision") or 1)
    return (
        '<div class="record">'
        '<div class="record-copy">'
        f'<a class="record-title" href="{href}">{e(name)}</a>'
        f'<p class="record-desc">{description}</p>'
        '<div class="record-meta">'
        f"{kind_tag}"
        f'<span class="tag">r{current_revision}</span>'
        f'<span class="tag">{revision_count} 个版本</span>'
        f'<span class="tag">{file_count} 文件 · {size_text}</span>'
        f"{install_tag}{extra_tags}"
        "</div>"
        "</div>"
        f'<span class="record-date">{updated}<br><span class="muted">最近使用 {last_use}</span></span>'
        f'<span class="record-date">读 {read_count}<br>执行 {execute_count}</span>'
        "</div>"
    )


def _list_page_html(kind: str, rows: list[dict]) -> str:
    total = len(rows)
    owned = sum(1 for row in rows if row.get("kind") == "owned")
    external = total - owned
    uses = sum(
        int((row.get("usage") or {}).get("read") or 0)
        + int((row.get("usage") or {}).get("execute") or 0)
        for row in rows
    )
    installs = sum(int(row.get("active_installations") or 0) for row in rows)

    active_kind = kind or "all"
    pills = ""
    for value, label in (("all", "全部"), ("owned", "自有"), ("external", "外部")):
        href = "/skills" if value == "all" else f"/skills?kind={value}"
        active = " active" if value == active_kind else ""
        pills += f'<a class="pill{active}" href="{href}">{label}</a>'

    if rows:
        records = "".join(_list_record_html(row) for row in rows)
        list_html = (
            '<div class="list">'
            '<div class="list-head"><span>技能</span><span>更新 / 最近使用</span><span>使用情况</span></div>'
            f"{records}"
            "</div>"
        )
    else:
        list_html = (
            '<div class="empty"><strong>还没有技能</strong>'
            "用 <code>scripts/skill_sync.py import</code> 发布第一个技能，"
            "或在其他 agent 上安装后回来查看。</div>"
        )

    body = f"""
{pills}
<div class="queue-summary">
  <div><strong>{total}</strong><span>技能</span></div>
  <div><strong>{owned}</strong><span>自有</span></div>
  <div><strong>{external}</strong><span>外部</span></div>
  <div><strong>{uses}</strong><span>使用事件</span></div>
  <div><strong>{installs}</strong><span>agent 安装中</span></div>
</div>
{list_html}
<p class="footer-note">技能资产是私有数据（存储在 sync_root，不入公开 git）。每次发布都经过 post-check 验证后自动生成不可变版本；失败不会影响已发布版本。</p>
"""
    return shell("技能库 – Brain", body, active="skills")


def _revision_entry_html(name: str, revision: dict, current_revision: int) -> str:
    rev = int(revision.get("revision") or 0)
    base = int(revision.get("base_revision") or 0)
    current_mark = '<span class="tag green">当前</span>' if rev == current_revision else ""
    note = str(revision.get("note") or "")
    note_html = (
        f'<small class="muted" style="display:block;margin-top:6px;overflow-wrap:anywhere">{e(note)}</small>'
        if note
        else ""
    )
    href = _skill_href(name) + f"?revision={rev}"
    file_count = int(revision.get("file_count") or 0)
    size_text = _fmt_bytes(revision.get("total_bytes"))
    return (
        '<div class="review-step">'
        f'<span>r{rev} ← 基于 r{base} · {e(revision.get("agent"))} · {e(_fmt_when(revision.get("published_at")))}</span>'
        '<div class="record-meta" style="margin-top:6px">'
        f"{current_mark}"
        f'<span class="tag">{file_count} 文件 · {size_text}</span>'
        f'<a class="text-link" href="{href}">查看此版本</a>'
        "</div>"
        f"{note_html}"
        "</div>"
    )


def _installation_entry_html(installation: dict) -> str:
    agent = str(installation.get("agent") or "")
    status = str(installation.get("status") or "")
    installed = status == "installed"
    rev = int(installation.get("revision") or 0)
    tag = '<span class="tag green">已安装</span>' if installed else '<span class="tag">已卸载</span>'
    action = "uninstall" if installed else "install"
    label = "卸载" if installed else "重装"
    return (
        '<div class="review-step">'
        f'<span>{e(agent)} · r{rev} · {e(_fmt_when(installation.get("updated_at")))}</span>'
        '<div class="record-meta" style="margin-top:6px">'
        f"{tag}"
        f'<button type="button" class="btn" data-agent="{e(agent)}" data-revision="{rev}" data-skill-agent-action="{action}">{label} r{rev}</button>'
        "</div>"
        "</div>"
    )


def _usage_entry_html(event: dict) -> str:
    action = str(event.get("action") or "")
    tag = (
        '<span class="tag amber">执行</span>' if action == "execute" else '<span class="tag">读取</span>'
    )
    rev = int(event.get("revision") or 0)
    return (
        '<div class="review-step">'
        f'<span>{e(event.get("agent"))} · {e(_fmt_when(event.get("recorded_at")))}</span>'
        '<div class="record-meta" style="margin-top:6px">'
        f"{tag}"
        f'<span class="tag">r{rev}</span>'
        "</div>"
        "</div>"
    )


def _detail_page_html(detail: dict) -> str:
    name = str(detail["skill_id"])
    kind = str(detail.get("kind") or "owned")
    source = str(detail.get("source") or "")
    status = str(detail.get("status") or "active")
    description = str(detail.get("description") or "")
    current_revision = int(detail.get("current_revision") or 1)
    pinned = int(detail.get("revision") or current_revision)
    files = list(detail.get("files") or [])
    revisions = list(detail.get("revisions") or [])
    installations = list(detail.get("installations") or [])
    usage = detail.get("usage") or {}
    events = list(usage.get("events") or [])
    read_count = int(usage.get("read") or 0)
    execute_count = int(usage.get("execute") or 0)
    last_use = _fmt_when(events[0].get("recorded_at")) if events else ""
    active_installs = sum(1 for i in installations if i.get("status") == "installed")
    total_bytes = sum(int(f.get("size") or 0) for f in files)
    href = _skill_href(name)

    kind_tag = (
        '<span class="tag green">自有</span>' if kind == "owned" else '<span class="tag purple">外部</span>'
    )
    source_html = f'<span class="tag amber" title="{e(source)}">来源 {e(source)}</span>' if source else ""
    status_tag = '<span class="tag red">已删除</span>' if status == "deleted" else ""
    pinned_callout = ""
    if pinned != current_revision:
        pinned_callout = (
            '<div class="callout"><div class="copy">'
            f"<strong>正在查看历史版本 r{pinned}</strong>"
            f"<p>当前最新版本是 r{current_revision}。在此页保存会以 r{pinned} 为基准（base_revision），如果已过期会返回 409 冲突。</p>"
            f'</div><a class="text-link" href="{href}">回到最新</a></div>'
        )

    file_options = ""
    for file_row in files:
        path = str(file_row.get("path") or "")
        selected = " selected" if path == "SKILL.md" else ""
        file_options += (
            f'<option value="{e(path)}"{selected}>{e(path)} · {_fmt_bytes(file_row.get("size"))}</option>'
        )
    if not file_options:
        file_options = '<option value="">（此版本没有文件）</option>'

    diff_defaults_from = int(revisions[1].get("revision")) if len(revisions) > 1 else (int(revisions[0]["revision"]) if revisions else 0)
    diff_defaults_to = int(revisions[0]["revision"]) if revisions else 0
    revision_options = "".join(
        f'<option value="{int(r.get("revision") or 0)}">r{int(r.get("revision") or 0)}</option>'
        for r in revisions
    )
    diff_from_options = ""
    diff_to_options = ""
    for revision_row in revisions:
        rev = int(revision_row.get("revision") or 0)
        selected_from = " selected" if rev == diff_defaults_from else ""
        selected_to = " selected" if rev == diff_defaults_to else ""
        diff_from_options += f'<option value="{rev}"{selected_from}>r{rev}</option>'
        diff_to_options += f'<option value="{rev}"{selected_to}>r{rev}</option>'
    diff_note = (
        '<p class="subtle-note">该技能目前只有一个版本，暂无可比较的历史。</p>'
        if len(revisions) < 2
        else '<p class="subtle-note">比较两个版本的文件差异（文本差异有行数上限）。</p>'
    )

    revision_entries = "".join(
        _revision_entry_html(name, revision_row, current_revision) for revision_row in revisions
    )
    installation_entries = (
        "".join(_installation_entry_html(installation) for installation in installations)
        or '<p class="muted" style="font-size:12px">还没有 agent 报告安装。</p>'
    )
    usage_entries = (
        "".join(_usage_entry_html(event) for event in events)
        or '<p class="muted" style="font-size:12px">还没有使用记录。</p>'
    )

    body = f"""
<section class="page-head">
  <div>
    <h1>{icon("code")} {e(name)}</h1>
    <p>{e(description or f"技能 {name}")}</p>
    <div class="detail-meta" style="margin:12px 0 0">
      {kind_tag}{source_html}{status_tag}
      <span class="tag">创建 {e(_fmt_when(detail.get("created_at")))}</span>
      <span class="tag">更新 {e(_fmt_when(detail.get("updated_at")))}</span>
    </div>
  </div>
  <a class="text-link" href="/skills">{icon("arrow")} 返回技能列表</a>
</section>
{pinned_callout}
<div class="mini-stats">
  <div><strong>r{current_revision}</strong><span>当前版本（共 {len(revisions)} 个）</span></div>
  <div><strong>{len(files)}</strong><span>文件 · {_fmt_bytes(total_bytes)}</span></div>
  <div><strong>{read_count + execute_count}</strong><span>使用（读 {read_count} / 执行 {execute_count}）</span></div>
  <div><strong>{active_installs}</strong><span>agent 安装中</span></div>
  <div><strong>{e(last_use) or "—"}</strong><span>最近使用</span></div>
</div>
<div class="detail-grid">
  <div>
    <div class="panel">
      <div class="panel-title">
        <h2>文件编辑器</h2>
        <span class="muted">基准 r{pinned} · {len(files)} 个文件</span>
      </div>
      <div class="form-stack">
        <label>选择文件
          <select id="file-select">{file_options}</select>
        </label>
        <textarea id="file-editor" rows="20" spellcheck="false" autocomplete="off" aria-label="技能文件内容" style="width:100%;min-height:340px;font:12px/1.75 ui-monospace,Menlo,Consolas,monospace;border:1px solid var(--line);border-radius:8px;background:var(--bg);color:var(--ink);padding:12px;white-space:pre;resize:vertical"></textarea>
        <small class="muted" id="binary-note" hidden>这个文件是二进制内容：只支持下载，不能在浏览器里编辑。</small>
      </div>
      <div class="filters" style="margin-top:14px">
        <label class="form-field" style="flex:1;min-width:170px">备注
          <input id="revision-note" maxlength="500" placeholder="本次修改说明（可选）">
        </label>
        <label class="form-field" style="flex:1;min-width:150px">发布 agent
          <input id="publish-agent" maxlength="64" value="web-ui">
        </label>
        <button type="button" class="btn primary" id="save-btn">以 r{pinned} 为基准保存新版本</button>
        <a class="btn" id="download-link" href="#" download>下载当前文件</a>
      </div>
      <p class="form-status" id="editor-status" role="status" aria-live="polite"></p>
      <p class="subtle-note">保存会把整个文件集（未编辑的文件按基准版本原样）作为新版本发布：先跑完整的 post-check 验证，通过后自动发布；验证或版本冲突失败时，已发布的版本保持不变。</p>
    </div>
    <div class="panel">
      <div class="panel-title">
        <h2>版本差异</h2>
        <span class="muted">from（旧） → to（新）</span>
      </div>
      <div class="filters" style="margin-bottom:12px">
        <select id="diff-from" class="filter-select" style="max-width:150px" aria-label="差异起始版本">{diff_from_options}</select>
        <select id="diff-to" class="filter-select" style="max-width:150px" aria-label="差异目标版本">{diff_to_options}</select>
        <button type="button" class="btn" id="diff-btn">比较</button>
      </div>
      {diff_note}
      <p class="form-status" id="diff-status" role="status"></p>
      <pre class="raw" id="diff-output" style="min-height:120px"></pre>
    </div>
  </div>
  <aside class="detail-aside">
    <div class="panel">
      <h2>版本历史</h2>
      {revision_entries}
    </div>
    <div class="panel">
      <h2>安装情况</h2>
      {installation_entries}
      <div class="form-stack" style="margin-top:14px">
        <label>Agent
          <input id="install-agent" maxlength="64" placeholder="agent 名称，例如 claude / codex">
        </label>
        <div class="detail-actions">
          <button type="button" class="btn" id="install-btn">安装 r{pinned}</button>
          <button type="button" class="btn" id="uninstall-btn">卸载</button>
        </div>
        <p class="form-status" id="install-status" role="status"></p>
      </div>
    </div>
    <div class="panel">
      <h2>使用记录</h2>
      <p class="muted" style="font-size:12px">读 {read_count} 次 · 执行 {execute_count} 次（最近 {len(events)} 条）</p>
      {usage_entries}
    </div>
    <div class="panel">
      <h2>危险操作</h2>
      <div class="form-stack">
        <label>执行删除的 agent
          <input id="delete-agent" maxlength="64" value="web">
        </label>
        <div class="detail-actions">
          <button type="button" class="btn" id="delete-btn">删除技能</button>
        </div>
        <p class="form-status" id="delete-status" role="status"></p>
        <small>删除会保留历史版本文件，但该技能之后不能再拉取或发布（除非换新名字）。仍有 agent 安装时会拒绝。</small>
      </div>
    </div>
  </aside>
</div>
"""
    data = {
        "name": name,
        "kind": kind,
        "source": source,
        "baseRevision": pinned,
        "currentRevision": current_revision,
        "files": [
            {"path": str(file_row.get("path") or ""), "size": int(file_row.get("size") or 0)}
            for file_row in files
        ],
    }
    data_js = (
        "window.SKILL_DATA = "
        + json.dumps(data, separators=(",", ":")).replace("</", "<\\/")
        + ";\n"
    )
    return shell(
        f"技能 {name} – Brain",
        body,
        active="skills",
        extra_js=data_js + _EDITOR_JS,
    )


def _not_found_page_html(name: str) -> str:
    body = f"""
<section class="page-head">
  <div>
    <h1>{icon("code")} 技能不存在</h1>
    <p>没有找到可用的技能 <strong>{e(name)}</strong>（可能已被删除或从未发布）。</p>
  </div>
  <a class="text-link" href="/skills">{icon("arrow")} 返回技能列表</a>
</section>
<div class="empty"><strong>404</strong>私有技能注册表中没有这个技能。</div>
"""
    return shell(f"技能 {name} – Brain", body, active="skills")


# Inline editor script. Pure static JavaScript: the page injects all dynamic
# values as ``window.SKILL_DATA`` (JSON blob) so no server-side interpolation
# happens inside this string. Mutating fetches rely on the existing CSRF
# checks (same-origin Origin header, as enforced by hermes.auth.CSRFMiddleware).
_EDITOR_JS = """(() => {
  "use strict";
  const DATA = window.SKILL_DATA || {};
  const state = { path: null, binary: false };
  const byId = (id) => document.getElementById(id);

  const setStatus = (id, message, isError) => {
    const el = byId(id);
    if (!el) return;
    el.textContent = message || "";
    el.classList.toggle("error-text", Boolean(isError));
  };

  const api = async (path, options) => {
    const response = await fetch(path, Object.assign({ credentials: "same-origin" }, options || {}));
    if (!response.ok) {
      let detail = "";
      try {
        const body = await response.json();
        detail = body && body.detail ? String(body.detail) : "";
      } catch (err) {
        detail = "";
      }
      throw new Error(detail || ("HTTP " + response.status));
    }
    return response;
  };

  const apiUrl = (suffix) => "/api/skills/" + encodeURIComponent(DATA.name) + suffix;
  const fileUrl = (path) =>
    apiUrl("/files/" + path.split("/").map(encodeURIComponent).join("/") +
      "?revision=" + encodeURIComponent(String(DATA.baseRevision)));

  const b64FromBytes = (bytes) => {
    const parts = [];
    for (let i = 0; i < bytes.length; i += 0x8000) {
      parts.push(String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000)));
    }
    return btoa(parts.join(""));
  };

  const loadFile = async () => {
    const select = byId("file-select");
    if (!select || !select.value) return;
    state.path = select.value;
    setStatus("editor-status", "正在加载 " + state.path + " …", false);
    try {
      const response = await api(fileUrl(state.path));
      const buffer = await response.arrayBuffer();
      let text = "";
      let binary = false;
      try {
        text = new TextDecoder("utf-8", { fatal: true }).decode(buffer);
      } catch (err) {
        binary = true;
      }
      state.binary = binary;
      const editor = byId("file-editor");
      const binaryNote = byId("binary-note");
      const downloadLink = byId("download-link");
      if (downloadLink) downloadLink.href = fileUrl(state.path);
      if (binary) {
        editor.value = "";
        editor.disabled = true;
        binaryNote.hidden = false;
        setStatus("editor-status", "二进制文件：只支持下载，不能在线编辑。", false);
      } else {
        editor.value = text;
        editor.disabled = false;
        binaryNote.hidden = true;
        setStatus("editor-status", "已加载 " + state.path + "（基准 r" + DATA.baseRevision + "）", false);
      }
    } catch (err) {
      setStatus("editor-status", "加载失败：" + err.message, true);
    }
  };

  const saveRevision = async () => {
    const editor = byId("file-editor");
    const noteInput = byId("revision-note");
    const agentInput = byId("publish-agent");
    if (!editor || editor.disabled) {
      setStatus("editor-status", "当前文件不可编辑（二进制或未加载）。", true);
      return;
    }
    if (!state.path) {
      setStatus("editor-status", "请先选择一个文件。", true);
      return;
    }
    setStatus("editor-status", "正在读取基准版本的全部文件 …", false);
    try {
      const files = {};
      for (const entry of DATA.files || []) {
        if (entry.path === state.path) {
          files[entry.path] = b64FromBytes(new TextEncoder().encode(editor.value));
        } else {
          const response = await api(fileUrl(entry.path));
          files[entry.path] = b64FromBytes(new Uint8Array(await response.arrayBuffer()));
        }
      }
      const payload = {
        kind: DATA.kind,
        source: DATA.source || "",
        agent: (agentInput && agentInput.value.trim()) || "web-ui",
        base_revision: DATA.baseRevision,
        note: (noteInput && noteInput.value.trim()) || "",
        files: files
      };
      setStatus("editor-status", "正在发布新版本 …", false);
      const response = await api(apiUrl("/revisions"), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload)
      });
      const result = await response.json();
      setStatus("editor-status", "已发布 r" + (result.revision || "?") + "，正在刷新页面 …", false);
      window.location.reload();
    } catch (err) {
      setStatus("editor-status", "保存失败：" + err.message + "（版本冲突时请刷新页面后重试）", true);
    }
  };

  const showDiff = async () => {
    const fromSelect = byId("diff-from");
    const toSelect = byId("diff-to");
    const output = byId("diff-output");
    if (!fromSelect || !toSelect || !output) return;
    const fromRevision = fromSelect.value;
    const toRevision = toSelect.value;
    setStatus("diff-status", "正在计算差异 …", false);
    output.textContent = "";
    try {
      const query = "?from_revision=" + encodeURIComponent(fromRevision) +
        "&to_revision=" + encodeURIComponent(toRevision);
      const response = await api(apiUrl("/diff" + query));
      const result = await response.json();
      const summary = result.summary || {};
      const entries = result.files || [];
      const lines = [];
      lines.push("新增 " + (summary.added || 0) + " · 删除 " + (summary.removed || 0) +
        " · 修改 " + (summary.modified || 0) + " · 未变 " + (summary.unchanged || 0));
      lines.push("");
      for (const entry of entries) {
        lines.push("== " + entry.path + " (" + entry.status + ")");
        for (const line of entry.text_diff || []) {
          lines.push(line);
        }
        lines.push("");
      }
      if (!entries.length) {
        lines.push("两个版本之间没有文件差异。");
      }
      output.textContent = lines.join("\\n");
      setStatus("diff-status", "差异就绪（r" + fromRevision + " → r" + toRevision + "）。", false);
    } catch (err) {
      setStatus("diff-status", "差异计算失败：" + err.message, true);
    }
  };

  const installationAction = async (agent, action, revision) => {
    const trimmed = String(agent || "").trim();
    if (!trimmed) {
      setStatus("install-status", "请填写 agent 名称。", true);
      return;
    }
    setStatus("install-status", "正在提交 " + action + " …", false);
    try {
      const payload = { agent: trimmed, action: action };
      if (action === "install") {
        payload.revision = revision != null ? revision : DATA.baseRevision;
      }
      await api(apiUrl("/installations"), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload)
      });
      window.location.reload();
    } catch (err) {
      setStatus("install-status", "操作失败：" + err.message, true);
    }
  };

  const deleteSkill = async () => {
    const agentInput = byId("delete-agent");
    if (!agentInput || !agentInput.value.trim()) {
      setStatus("delete-status", "请填写执行删除的 agent。", true);
      return;
    }
    if (!window.confirm("确认删除技能 " + DATA.name + "？历史版本文件会保留，但该技能将不再可用。")) {
      return;
    }
    setStatus("delete-status", "正在删除 …", false);
    try {
      await api(apiUrl(""), {
        method: "DELETE",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ agent: agentInput.value.trim(), base_revision: DATA.baseRevision })
      });
      window.location.assign("/skills");
    } catch (err) {
      setStatus("delete-status", "删除失败：" + err.message, true);
    }
  };

  const init = () => {
    const select = byId("file-select");
    if (select) {
      select.addEventListener("change", loadFile);
      if (select.options.length) {
        loadFile();
      }
    }
    const bind = (id, handler) => {
      const el = byId(id);
      if (el) el.addEventListener("click", handler);
    };
    bind("save-btn", saveRevision);
    bind("diff-btn", showDiff);
    bind("install-btn", () => {
      const agentInput = byId("install-agent");
      installationAction(agentInput ? agentInput.value : "", "install", null);
    });
    bind("uninstall-btn", () => {
      const agentInput = byId("install-agent");
      installationAction(agentInput ? agentInput.value : "", "uninstall", null);
    });
    bind("delete-btn", deleteSkill);
    document.querySelectorAll("[data-skill-agent-action]").forEach((button) => {
      button.addEventListener("click", () => {
        const revision = button.getAttribute("data-revision");
        const parsed = revision != null && revision !== "" ? Number(revision) : null;
        installationAction(
          button.getAttribute("data-agent") || "",
          button.getAttribute("data-skill-agent-action") || "",
          parsed
        );
      });
    });
  };
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
"""


# ---------------------------------------------------------------------------
# Route registration
# ---------------------------------------------------------------------------


def register_skill_routes(
    app: FastAPI,
    sync_root: str | Path,
    *,
    registry: SkillRegistry | None = None,
    scoped_registry: ScopedPrincipalRegistry | None = None,
) -> None:
    """Register the authenticated ``/skills`` pages and JSON API on *app*.

    Only the parent application (``hermes.app.create_app``) should call this,
    with its global ``TokenAuthMiddleware``/``CSRFMiddleware`` already in the
    stack, before the SPA catch-all route. All persistence is delegated to
    :class:`~hermes.skill_registry.SkillRegistry` rooted at ``sync_root``; an
    existing instance can be injected via ``registry`` (useful for tests),
    otherwise one is created and left on ``app.state`` for later reuse.

    When this function owns registry construction the limits stay at the
    conservative :data:`~hermes.skill_registry.DEFAULT_LIMITS` unless the
    operator opts in explicitly via the
    ``BRAIN_SKILL_REGISTRY_LIMITS`` environment variable (parsed and
    ceiling-clamped by :func:`~hermes.skill_registry.limits_from_env`; e.g.
    the gallery-bundle scope ``{"max_files": 1000, "max_file_bytes":
    4194304, "max_total_bytes": 67108864}``). That is what lets an operator
    edit an existing large gallery revision (such as a ~16 MB / 118-file
    ``viz-templates`` bundle) through the HTTP UI while the request-body cap
    keeps scaling with the effective limits. An injected ``registry`` always
    keeps full ownership of its own limits.
    """
    store = (
        registry
        if registry is not None
        else SkillRegistry(Path(sync_root), limits=limits_from_env())
    )
    app.state.skill_registry = store
    app.state.skill_scoped_registry = scoped_registry
    body_cap = _max_body_bytes(store)

    # ----------------------------- UI pages -------------------------------

    @app.get("/skills", response_class=HTMLResponse, include_in_schema=False)
    def skills_list_page(
        request: Request,
        kind: str = Query(default="", max_length=16),
    ) -> HTMLResponse:
        _enforce_scoped_authority(request, operation="ui")
        if kind not in _LIST_KINDS:
            raise HTTPException(status_code=400, detail="kind must be owned or external")
        result = store.list(kind=None if kind in ("", "all") else kind)
        rows = []
        for summary in result["skills"]:
            row = dict(summary)
            row["name"] = row["skill_id"]
            row["latest_revision"] = row["current_revision"]
            try:
                detail = store.detail(row["skill_id"])
                events = (detail.get("usage") or {}).get("events") or []
                row["last_use"] = events[0].get("recorded_at") if events else ""
                row["revision_count"] = len(detail.get("revisions") or [])
            except SkillRegistryError:
                # Skill vanished between list and detail (deleted meanwhile).
                row["last_use"] = ""
                row["revision_count"] = row["current_revision"]
            rows.append(row)
        rows.sort(key=lambda row: (row.get("last_use") or row.get("updated_at") or ""), reverse=True)
        return HTMLResponse(_list_page_html(kind, rows))

    @app.get("/skills/{name}", response_class=HTMLResponse, include_in_schema=False)
    def skill_detail_page(
        request: Request,
        name: str,
        revision: str = Query(default="", max_length=32),
    ) -> HTMLResponse:
        _enforce_scoped_authority(request, operation="ui")
        _check_route_name(name)
        pinned = _revision_param(revision, field="revision")
        try:
            detail = store.detail(name, revision=pinned)
        except SkillNotFound:
            return HTMLResponse(_not_found_page_html(name), status_code=404)
        except SkillRegistryError as exc:
            raise _registry_error(exc) from exc
        return HTMLResponse(_detail_page_html(detail))

    # ----------------------------- JSON API -------------------------------

    @app.get("/api/skills")
    def api_list_skills(
        request: Request,
        kind: str = Query(default="", max_length=16),
        include_deleted: bool = Query(default=False),
    ) -> dict:
        _enforce_scoped_authority(request, operation="read")
        if kind not in _LIST_KINDS:
            raise HTTPException(status_code=400, detail="kind must be owned or external")
        try:
            result = store.list(
                kind=None if kind in ("", "all") else kind,
                include_deleted=include_deleted,
            )
        except SkillRegistryError as exc:
            raise _registry_error(exc) from exc
        scoped = _scoped_record(request)
        if scoped is not None:
            # Scoped principals see only their allowlisted skills; unlisted
            # rows (and their metadata) never leave the server.
            allowed = scoped.get("skills") or frozenset()
            result["skills"] = [
                summary for summary in result["skills"] if summary["skill_id"] in allowed
            ]
            result["count"] = len(result["skills"])
        for summary in result["skills"]:
            summary["name"] = summary["skill_id"]
            summary["latest_revision"] = summary["current_revision"]
        return result

    @app.get("/api/skills/{name}")
    def api_skill_detail(
        request: Request,
        name: str,
        revision: str = Query(default="", max_length=32),
    ) -> dict:
        _enforce_scoped_authority(request, operation="read", skill_id=name)
        _check_route_name(name)
        pinned = _revision_param(revision, field="revision")
        try:
            detail = store.detail(name, revision=pinned)
        except SkillRegistryError as exc:
            raise _registry_error(exc) from exc
        detail["name"] = detail["skill_id"]
        detail["latest_revision"] = detail["current_revision"]
        return detail

    @app.get("/api/skills/{name}/revisions")
    def api_skill_revisions(request: Request, name: str) -> dict:
        _enforce_scoped_authority(request, operation="read", skill_id=name)
        _check_route_name(name)
        try:
            detail = store.detail(name)
            revisions = detail["revisions"]
        except SkillRegistryError as exc:
            raise _registry_error(exc) from exc
        return {
            "name": name,
            "skill_id": name,
            "revision": detail["current_revision"],
            "count": len(revisions),
            "revisions": revisions,
        }

    @app.get("/api/skills/{name}/files/{file_path:path}")
    def api_skill_file(
        request: Request,
        name: str,
        file_path: str,
        revision: str = Query(default="", max_length=32),
    ) -> Response:
        _enforce_scoped_authority(request, operation="read", skill_id=name)
        _check_route_name(name)
        _check_file_path(file_path)
        pinned = _revision_param(revision, field="revision")
        try:
            result = store.file(name, file_path, revision=pinned)
        except SkillRegistryError as exc:
            raise _registry_error(exc) from exc
        data = base64.b64decode(result["content_base64"], validate=True)
        filename = PurePosixPath(file_path).name or "file"
        ascii_name = (
            filename
            if filename.isascii() and re.fullmatch(r"[A-Za-z0-9._-]+", filename)
            else "file"
        )
        return Response(
            content=data,
            media_type="application/octet-stream",
            headers={
                "Content-Disposition": (
                    f'attachment; filename="{ascii_name}"; '
                    f"filename*=UTF-8''{quote(filename)}"
                ),
                "X-Content-Type-Options": "nosniff",
                "ETag": f'"{result["sha256"]}"',
                "Cache-Control": "private, no-store",
            },
        )

    @app.get("/api/skills/{name}/diff")
    def api_skill_diff(
        request: Request,
        name: str,
        from_revision: str = Query(default="", max_length=32),
        to_revision: str = Query(default="", max_length=32),
    ) -> dict:
        _enforce_scoped_authority(request, operation="read", skill_id=name)
        _check_route_name(name)
        from_rev = _revision_param(from_revision, field="from_revision")
        to_rev = _revision_param(to_revision, field="to_revision")
        if from_rev is None or to_rev is None:
            raise HTTPException(
                status_code=400, detail="from_revision and to_revision are required"
            )
        if from_rev == to_rev:
            raise HTTPException(
                status_code=400, detail="from_revision and to_revision must differ"
            )
        try:
            return store.diff(name, from_revision=from_rev, to_revision=to_rev)
        except SkillRegistryError as exc:
            raise _registry_error(exc) from exc

    @app.post("/api/skills/{name}/revisions")
    async def api_publish_revision(request: Request, name: str) -> dict:
        _enforce_scoped_authority(request, operation="write", skill_id=name)
        _check_route_name(name)
        payload = await _read_json_object(request, cap=body_cap)
        _enforce_scoped_actor(request, payload)
        files = payload.get("files")
        if not isinstance(files, dict) or not files:
            raise HTTPException(
                status_code=400,
                detail="files must be a non-empty mapping of relative path to base64",
            )
        base = _revision_param(payload.get("base_revision"), field="base_revision")
        base_revision = base if base is not None else 0
        try:
            return store.publish(
                files=files,
                kind=payload.get("kind"),
                agent=payload.get("agent"),
                base_revision=base_revision,
                source=payload.get("source") or "",
                name=name,
                note=payload.get("note") or "",
            )
        except SkillRegistryError as exc:
            raise _registry_error(exc) from exc

    @app.post("/api/skills/{name}/usage")
    async def api_record_usage(request: Request, name: str) -> dict:
        _enforce_scoped_authority(request, operation="usage", skill_id=name)
        _check_route_name(name)
        payload = await _read_json_object(request, cap=body_cap)
        _enforce_scoped_actor(request, payload)
        action = payload.get("action") or payload.get("kind")
        if action not in _USAGE_KINDS:
            raise HTTPException(
                status_code=400, detail='usage kind must be "read" or "execute"'
            )
        revision = _revision_param(payload.get("revision"), field="revision")
        try:
            result = store.usage(
                skill_id=name,
                event_id=payload.get("event_id"),
                action=action,
                agent=payload.get("agent"),
                revision=revision,
            )
        except SkillRegistryError as exc:
            raise _registry_error(exc) from exc
        return {**result, "recorded": True, "kind": action, "name": name}

    @app.post("/api/skills/{name}/installations")
    async def api_record_installation(request: Request, name: str) -> dict:
        _enforce_scoped_authority(request, operation="install", skill_id=name)
        _check_route_name(name)
        payload = await _read_json_object(request, cap=body_cap)
        _enforce_scoped_actor(request, payload)
        revision = _revision_param(payload.get("revision"), field="revision")
        action = payload.get("action")
        status = payload.get("status")
        reported = None
        if action is None and status is not None:
            status_text = str(status).strip().lower()
            if status_text not in _INSTALL_STATUS_TO_ACTION:
                raise HTTPException(
                    status_code=400,
                    detail="installation status must be installed, partial or uninstalled",
                )
            action = _INSTALL_STATUS_TO_ACTION[status_text]
            reported = status_text
        elif action is not None:
            action_text = str(action).strip().lower()
            if action_text not in ("install", "uninstall"):
                raise HTTPException(
                    status_code=400, detail="installation action must be install or uninstall"
                )
            action = action_text
        else:
            raise HTTPException(
                status_code=400, detail="installation requires an action or status"
            )
        try:
            result = store.installation(
                skill_id=name,
                agent=payload.get("agent"),
                action=action,
                revision=revision,
            )
        except SkillRegistryError as exc:
            raise _registry_error(exc) from exc
        response = {**result, "recorded": True, "name": name}
        if reported is not None:
            response["reported_status"] = reported
        return response

    @app.delete("/api/skills/{name}")
    async def api_delete_skill(request: Request, name: str) -> dict:
        _enforce_scoped_authority(request, operation="delete")
        _check_route_name(name)
        payload = await _read_json_object(request, cap=body_cap)
        agent = payload.get("agent")
        if not isinstance(agent, str) or not agent.strip():
            raise HTTPException(status_code=400, detail="agent is required for delete")
        base = _revision_param(payload.get("base_revision"), field="base_revision")
        if base is None:
            raise HTTPException(
                status_code=400, detail="base_revision is required for delete"
            )
        try:
            return store.delete(skill_id=name, agent=agent.strip(), base_revision=base)
        except SkillRegistryError as exc:
            raise _registry_error(exc) from exc
