"""Evidence requests assigned to authenticated agents, independent of approval."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import json
from urllib.parse import parse_qsl, quote
from uuid import uuid4

from fastapi import HTTPException, Request
from fastapi.responses import RedirectResponse
from hermes.sensitive import SensitiveContentError, default_gate

ACTIVE = {'pending', 'approved_db_only', 'approved_for_export'}


def initialize(repo):
    with closing(repo._connect()) as conn:
        conn.executescript('''
        CREATE TABLE IF NOT EXISTS proposal_submitters (
            proposal_id TEXT PRIMARY KEY, actor TEXT NOT NULL, workspace TEXT NOT NULL,
            project TEXT NOT NULL, session_id TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS proposal_evidence_requests (
            id TEXT PRIMARY KEY, lane TEXT NOT NULL, proposal_id TEXT NOT NULL, revision TEXT NOT NULL,
            actor TEXT NOT NULL, workspace TEXT NOT NULL, project TEXT NOT NULL,
            prompt TEXT NOT NULL, requested_at TEXT NOT NULL, reviewer TEXT NOT NULL,
            reply TEXT, replied_at TEXT,
            UNIQUE(lane, proposal_id, revision, actor, workspace, project, prompt)
        );
        CREATE INDEX IF NOT EXISTS proposal_evidence_inbox
            ON proposal_evidence_requests(workspace, project, actor, reply, requested_at);
        ''')


def bind_submitter(repo, proposal_id, principal, session_id):
    with closing(repo._connect()) as conn, conn:
        conn.execute('INSERT INTO proposal_submitters VALUES (?,?,?,?,?)',
                     (proposal_id, principal.actor, principal.workspace, principal.project, session_id))


def target(conn, lane, proposal_id):
    proposal_id = str(proposal_id)
    if lane == 'v1':
        from hermes.review_notes import ReviewNotes
        row = conn.execute('SELECT * FROM proposals WHERE proposal_id=?', (proposal_id,)).fetchone()
        if row:
            retired = conn.execute('SELECT 1 FROM proposal_knowledge_retirements WHERE proposal_id=?',
                                   (proposal_id,)).fetchone()
            return dict(revision=ReviewNotes._digest('proposal', dict(row), conn),
                        active=row['state'] in ACTIVE and retired is None, title=row['summary'])
    if lane == 'v2' and conn.execute("SELECT 1 FROM sqlite_master WHERE name='proposal_current'").fetchone():
        row = conn.execute('''SELECT c.version,c.digest,c.workflow_state,r.lesson,r.principal_workspace,r.principal_project
            FROM proposal_current c JOIN proposal_revisions r ON r.id=c.id AND r.version=c.version WHERE c.id=?''',
                           (proposal_id,)).fetchone()
        if row:
            return dict(revision=f"{row['version']}:{row['digest']}", active=row['workflow_state'] != 'rejected',
                        title=row['lesson'], workspace=row['principal_workspace'], project=row['principal_project'])
    return None


def recipient(conn, lane, proposal_id):
    if lane == 'v1':
        row = conn.execute('SELECT actor,workspace,project,session_id FROM proposal_submitters WHERE proposal_id=?',
                           (proposal_id,)).fetchone()
    else:
        row = conn.execute('''SELECT principal_actor AS actor,principal_workspace AS workspace,principal_project AS project,
            '' AS session_id FROM proposal_revisions WHERE id=? AND version=1''', (proposal_id,)).fetchone()
    return dict(row) if row else None


def enqueue(conn, lane, proposal_id, revision, assignee, prompt, reviewer):
    conn.execute('''INSERT INTO proposal_evidence_requests
        (id,lane,proposal_id,revision,actor,workspace,project,prompt,requested_at,reviewer)
        VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(lane,proposal_id,revision,actor,workspace,project,prompt) DO NOTHING''',
                 (str(uuid4()), lane, proposal_id, revision, assignee['actor'], assignee['workspace'],
                  assignee['project'], prompt, _now(), reviewer))


def _now():
    return datetime.now(timezone.utc).isoformat()


def _text(body, field, limit, required=True):
    value = body.get(field, '')
    if not isinstance(value, str) or len(value.strip()) > limit or (required and not value.strip()):
        raise HTTPException(422, f'invalid {field}')
    return value.strip()


def _privacy(value):
    try:
        default_gate().check(value, field='proposal_evidence_followup')
    except SensitiveContentError as exc:
        raise HTTPException(422, 'payload rejected by privacy gate') from exc


def review_panel(conn, lane, proposal_id, current, prefill=''):
    from html import escape
    rows = conn.execute('''SELECT * FROM proposal_evidence_requests WHERE lane=? AND proposal_id=?
        ORDER BY requested_at DESC,id LIMIT 25''', (lane, proposal_id)).fetchall()
    entries = []
    for row in rows:
        stale = row['revision'] != current['revision']
        reply = json.loads(row['reply']) if row['reply'] else None
        status = '已回复' if reply else '等待 Agent 回复'
        if stale:
            status += ' · 提案版本已变'
        rendered = ''
        if reply:
            result = '已提供证据' if reply['result'] == 'provided' else '已检查，未找到证据'
            evidence = '\n\n'.join(f"{item['source_uri']}\n{item['quoted_excerpt']}" for item in reply['evidence'])
            rendered = f"<p>{result} · {escape(row['replied_at'])}</p><pre class='raw'>{escape(reply['note'] + chr(10) + evidence)}</pre>"
        entries.append(f"<article><h3>{escape(row['actor'])} · {status}</h3><p>{escape(row['prompt'])}</p>{rendered}</article>")
    form = ''
    if current['active']:
        owner = recipient(conn, lane, proposal_id)
        fields = ''.join(f"<label>{label}<input name='{field}' maxlength='200' value='{escape((owner or {}).get(field, ''))}' required></label>"
                         for field, label in [('actor', 'Agent'), ('workspace', '工作空间'), ('project', '项目')])
        form = f'''<form method="post" action="/api/review/evidence/{lane}/{quote(proposal_id, safe='')}">
          <input type="hidden" name="revision" value="{escape(current['revision'])}">
          {fields}<label>需要补充的证据<textarea name="prompt" maxlength="2400" required>{escape(prefill)}</textarea></label>
          <button class="btn" type="submit">派给 Agent 补证</button></form>'''
    return f'<section class="panel" id="evidence-followup"><h2>Agent 补证</h2>{"".join(entries)}{form}</section>' if form or entries else ''


async def _body(request, limit):
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > limit:
            raise HTTPException(413, 'evidence request body too large')
        body.extend(chunk)
    return body


def register_routes(app, repo, registry, *, owner_auth_enabled):
    def principal(request):
        actor = registry.authenticate(request, permission='proposals:write') if registry else None
        if actor is None:
            raise HTTPException(403, 'scoped Brain agent credentials required')
        return actor

    @app.get('/api/v1/brain/evidence-requests')
    def inbox(request: Request):
        actor = principal(request)
        items = []
        with closing(repo._connect()) as conn:
            rows = conn.execute('''SELECT * FROM proposal_evidence_requests
                WHERE actor=? AND workspace=? AND project=? AND reply IS NULL ORDER BY requested_at,id''',
                                (actor.actor, actor.workspace, actor.project))
            for row in rows:
                item = target(conn, row['lane'], row['proposal_id'])
                if not item or not item['active'] or item['revision'] != row['revision']:
                    continue
                original = recipient(conn, row['lane'], row['proposal_id'])
                keys = ('id', 'lane', 'proposal_id', 'revision', 'prompt', 'requested_at')
                items.append({**{key: row[key] for key in keys}, 'title': (item['title'] or '')[:500],
                              'source_session_id': original['session_id'] if original and
                              (original['actor'], original['workspace'], original['project']) ==
                              (actor.actor, actor.workspace, actor.project) else ''})
                if len(items) == 20:
                    break
        return {'items': items}

    @app.post('/api/v1/brain/evidence-requests/{request_id}/reply')
    async def reply(request: Request, request_id: str):
        actor = principal(request)
        body = await _body(request, 16_384)
        try:
            value = json.loads(body)
        except (ValueError, UnicodeError) as exc:
            raise HTTPException(422, 'invalid evidence reply') from exc
        if not isinstance(value, dict) or value.keys() - {'result', 'note', 'evidence', 'session_id'}:
            raise HTTPException(422, 'invalid evidence reply fields')
        result = _text(value, 'result', 32)
        evidence = value.get('evidence', [])
        if (result not in {'provided', 'not_found'} or not isinstance(evidence, list) or len(evidence) > 5
                or (result == 'provided' and not evidence)):
            raise HTTPException(422, 'provide evidence or report what was checked and not found')
        entries = []
        for entry in evidence:
            if not isinstance(entry, dict) or entry.keys() != {'source_type', 'source_uri', 'quoted_excerpt'}:
                raise HTTPException(422, 'invalid evidence entry')
            entries.append({key: _text(entry, key, limit) for key, limit in
                            [('source_type', 60), ('source_uri', 700), ('quoted_excerpt', 1600)]})
        payload = dict(result=result, note=_text(value, 'note', 2400), evidence=entries,
                       session_id=_text(value, 'session_id', 200, required=False))
        _privacy(payload)
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        with closing(repo._connect()) as conn, conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT * FROM proposal_evidence_requests WHERE id=? AND actor=? AND workspace=? AND project=?',
                               (request_id, actor.actor, actor.workspace, actor.project)).fetchone()
            if row is None:
                raise HTTPException(404, 'evidence request not found')
            if row['reply']:
                if row['reply'] == encoded:
                    return {'id': request_id, 'status': 'already_replied'}
                raise HTTPException(409, 'request already has a reply')
            item = target(conn, row['lane'], row['proposal_id'])
            if not item or not item['active'] or item['revision'] != row['revision']:
                raise HTTPException(409, 'proposal changed since this request')
            conn.execute('UPDATE proposal_evidence_requests SET reply=?,replied_at=? WHERE id=?', (encoded, _now(), request_id))
        return {'id': request_id, 'status': 'replied'}

    @app.post('/api/review/evidence/{lane}/{proposal_id}')
    async def request_from_review(request: Request, lane: str, proposal_id: str):
        if not owner_auth_enabled:
            raise HTTPException(403, 'configure Brain owner authentication first')
        if request.headers.get('content-type', '').split(';', 1)[0] != 'application/x-www-form-urlencoded':
            raise HTTPException(415, 'send form-encoded evidence request')
        body = await _body(request, 24_576)
        try:
            fields = parse_qsl(body.decode('utf-8'), keep_blank_values=True, max_num_fields=5, errors='strict')
        except (UnicodeError, ValueError) as exc:
            raise HTTPException(422, 'invalid evidence request form') from exc
        form = dict(fields)
        if form.keys() != {'revision', 'prompt', 'actor', 'workspace', 'project'}:
            raise HTTPException(422, 'invalid evidence request fields')
        prompt = _text(form, 'prompt', 2400)
        revision = _text(form, 'revision', 120)
        assignee = {key: _text(form, key, 200) for key in ('actor', 'workspace', 'project')}
        _privacy(prompt)
        with closing(repo._connect()) as conn, conn:
            conn.execute('BEGIN IMMEDIATE')
            item = target(conn, lane, proposal_id)
            if item is None:
                raise HTTPException(404, 'proposal not found')
            if not item['active'] or item['revision'] != revision:
                raise HTTPException(409, 'proposal changed since the page was loaded')
            if not registry or not registry.can_reply(**assignee):
                raise HTTPException(422, 'select a registered Agent with write access to this project')
            original = recipient(conn, lane, proposal_id)
            if original and (original['workspace'], original['project']) != (assignee['workspace'], assignee['project']):
                raise HTTPException(422, 'select an Agent in the original proposal project')
            enqueue(conn, lane, proposal_id, revision, assignee, prompt, 'owner')
        prefix = '/review/' if lane == 'v1' else '/proposals/'
        return RedirectResponse(prefix + quote(proposal_id, safe='') + '#evidence-followup', status_code=303)
