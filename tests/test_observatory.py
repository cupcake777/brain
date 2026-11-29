from __future__ import annotations
from dataclasses import asdict
from datetime import datetime, timezone
import hashlib
import json
import sqlite3
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

from hermes.app import create_app
from hermes.config import HermesConfig
from hermes.editorial_relations import EditorialRelations
from hermes.event_store import EventStore, StaticPrincipalAdapter
from hermes.observatory import Observatory
from hermes.observatory_ui import observatory_page
from hermes.repository import HermesRepository
from tests.test_knowledge_detail import _stored_node
from tests.test_pipeline import _proposal


def add_event(path, *, workspace='personal', project='brain', agent='codex', kind='tool',
              command='python build.py', text='', status='completed', hour=12, identity=None):
    store = EventStore(path, principal=StaticPrincipalAdapter(actor=agent, workspace=workspace, project=project))
    try:
        return store.record_event(id=identity or str(uuid4()), project_id=project, agent_id=agent,
            occurred_at=datetime(2026, 11, 29, hour, tzinfo=timezone.utc),
            action=agent + ' ' + status, result=status,
            capture=dict(kind=kind, text=text, status=status, cwd='/projects/' + project,
                         session_id=agent + '-session', host_hash='fixture-host', input={'command': command}))
    finally:
        store.close()


def retrieval(repo, identity, agent, *, traffic='task', candidates=None, status=None, used=True):
    with repo._connect() as conn:
        conn.execute('INSERT INTO knowledge_retrieval_events(id,query,agent,node_ids,created_at,traffic_kind,session_id,host_id) VALUES(?,?,?,?,?,?,?,?)',
            (identity, 'fixture question', agent, json.dumps(candidates if candidates is not None else ['rule']),
             '2026-11-29T12:30:00Z', traffic, agent + '-session', 'fixture-host'))
        if status:
            conn.execute('INSERT INTO outcome_log(id,retrieval_log_id,memory_id,used,helpfulness,task_success,verification_note,created_at) VALUES(?,?,?,?,?,?,?,?)',
                ('outcome-' + identity, identity, 'rule', int(used), status, 'success', 'fixture test passed', '2026-11-29T12:35:00Z'))


@pytest.fixture
def observatory(tmp_path):
    repo = HermesRepository(tmp_path / 'brain.sqlite3')
    repo.insert_knowledge_node(_stored_node('rule', summary='确认测试通过后记录证据'))
    relations = EditorialRelations(repo)
    return repo, relations, Observatory(repo, relations, cache_seconds=0)


def test_project_phase_tracks_evidence_and_never_claims_acceptance(observatory):
    repo, _, view = observatory
    event = add_event(repo.db_path, kind='request', text='构建自动项目总览', hour=10)
    add_event(repo.db_path, command='pytest -q', hour=11)
    project = view.snapshot()['projects'][0]
    assert project['phase'] == '验证中'
    assert project['goal']['id'] == event['id']
    assert [m['observed'] for m in project['milestones']] == [True, True, False, False]
    add_event(repo.db_path, kind='summary', text='实现已完成，下一步浏览器检查。', hour=12)
    project = view.snapshot()['projects'][0]
    assert project['phase'] == '待验收'
    assert not project['milestones'][-1]['observed']
    add_event(repo.db_path, command='pytest -q', status='failed', hour=13)
    project = view.snapshot()['projects'][0]
    assert project['phase_tone'] == 'amber'
    assert '是否阻塞待确认' in project['phase_basis']
    assert 'progress' not in project


def test_workspace_ambiguity_does_not_assign_legacy_memories(observatory):
    repo, _, view = observatory
    add_event(repo.db_path, workspace='first')
    add_event(repo.db_path, workspace='second')
    repo.insert_proposal(_proposal('source', state='approved_db_only'))
    repo.link_proposal_knowledge('source', 'rule', action='created')
    data = view.snapshot()
    assert len(data['projects']) == 2
    assert data['agreements'][0]['projects'] == []
    assert all(not p['agreements'] for p in data['projects'])
    assert len({p['key'] for p in data['projects']}) == 2


def test_unique_project_provenance_connects_experience_without_changing_scope(observatory):
    repo, _, view = observatory
    add_event(repo.db_path)
    repo.insert_proposal(_proposal('source', state='approved_db_only'))
    repo.link_proposal_knowledge('source', 'rule', action='created')
    data = view.snapshot()
    project = data['projects'][0]
    assert project['learning_count'] == 1
    assert project['agreements'][0]['scope'] == '未限定环境'
    assert data['agreements'][0]['projects'] == [project['key']]


def test_task_feedback_excludes_probes_non_candidates_and_partial_help(observatory):
    repo, _, view = observatory
    retrieval(repo, 'first', 'codex', status='helpful')
    retrieval(repo, 'second', 'hermes', status='applied')
    retrieval(repo, 'probe', 'probe-client', traffic='probe', status='contradicted')
    retrieval(repo, 'unknown', 'old-client', traffic='unknown', status='helpful')
    retrieval(repo, 'missing', 'codex')
    retrieval(repo, 'partial', 'partial-client', status='partially_helped')
    retrieval(repo, 'not-candidate', 'invalid-client', candidates=[], status='contradicted')
    data = view.snapshot()
    agreement = data['agreements'][0]
    assert agreement['agents'] == ['codex', 'hermes']
    assert agreement['stage'] == '多 Agent 采用'
    assert agreement['uses'] == 2
    assert agreement['issues'] == 0
    assert agreement['verified'] == 2
    assert data['metrics']['pending_feedback'] == 1
    assert data['metrics']['retrievals'] == 5
    assert data['metrics']['feedback'] == 3
    assert data['metrics']['unclassified'] == 1
    assert data['metrics']['shared_adoptions'] == 1
    retrieval(repo, 'negative', 'third', status='contradicted')
    data = view.snapshot()
    assert data['agreements'][0]['stage'] == '有分歧待核对'
    assert data['metrics']['shared_adoptions'] == 0


def test_stale_comparisons_do_not_become_current_disagreements(observatory):
    repo, relations, view = observatory
    repo.insert_knowledge_node(_stored_node('peer'))
    left, right = asdict(repo.get_knowledge_node('rule')), asdict(repo.get_knowledge_node('peer'))
    relations.link('knowledge', 'rule', 'knowledge', 'peer', 'conflicts_with',
        source_digest=relations.notes.digest('knowledge', left), target_digest=relations.notes.digest('knowledge', right),
        reasoning='内容相互冲突', evidence=[{'source_uri':'fixture://compare','quoted_excerpt':'内容相互冲突'}],
        reviewer='reviewer', session_id='fixture-review')
    assert all(a['conflict'] for a in view.snapshot()['agreements'])
    repo.update_knowledge_node('peer', content='new content')
    data = view.snapshot()
    assert all(not a['conflict'] for a in data['agreements'])
    assert data['attention'][0]['kind'] == 'stale'


def test_reading_preserves_every_source_row_and_old_capture_schema(observatory):
    repo, _, view = observatory
    add_event(repo.db_path)
    with repo._connect() as conn:
        conn.execute('DROP INDEX idx_source_events_project_activity')
        conn.execute('ALTER TABLE source_events DROP COLUMN capture')
    def digest():
        conn = sqlite3.connect(repo.db_path)
        result = hashlib.sha256('\n'.join(conn.iterdump()).encode()).hexdigest()
        conn.close()
        return result
    before = digest()
    data = view.snapshot()
    assert data['projects'][0]['goal'] is None
    assert not data['projects'][0]['milestones'][-1]['observed']
    assert digest() == before


def test_ui_escapes_event_titles_and_never_embeds_raw_records_as_script(observatory):
    repo, _, view = observatory
    payload = '</script><img src=x onerror="window.injected=true">'
    add_event(repo.db_path, kind='request', text=payload)
    repo.update_knowledge_node('rule', summary=payload, content=payload)
    html = observatory_page(view.snapshot())
    assert payload not in html
    assert '&lt;img' in html
    assert '<script src="/workspace-assets/observatory.js" defer>' in html
    assert 'id="brain-observatory"' in html
    assert 'aria-label="总览导航"' in html


def test_owner_projection_endpoints_keep_authentication_boundary(tmp_path):
    token_file = tmp_path / 'tokens.json'
    token_file.write_text(json.dumps({'version':1,'tokens':[dict(name='agent', actor='codex',workspace='personal',
        projects=['brain'],default_project='brain',token_sha256=hashlib.sha256(b'agent-token').hexdigest(),
        permissions=['events:read','knowledge:read'])]}))
    config = HermesConfig(sync_root=tmp_path, db_path=tmp_path/'brain.sqlite3', auth_token='owner-token',
        brain_scoped_tokens_file=str(token_file), brain_v2_enabled=True)
    repo = HermesRepository(config.db_path)
    client = TestClient(create_app(repo=repo,sync_root=tmp_path,config=config))
    add_event(repo.db_path)
    for url in ['/api/workspace/observatory', '/api/workspace/observatory/view',
                '/api/workspace/observatory/view?mode=projects']:
        assert client.get(url).status_code == 401
        assert client.get(url,headers={'Authorization':'Bearer agent-token'}).status_code == 401
        response = client.get(url,headers={'Authorization':'Bearer owner-token'})
        assert response.status_code == 200
        assert 'no-store' in response.headers['cache-control']
    assert client.get('/api/workspace/observatory/view?mode=oops',headers={'Authorization':'Bearer owner-token'}).status_code == 422
    assert client.get('/api/workspace/observatory/view?mode=project&key=missing',headers={'Authorization':'Bearer owner-token'}).status_code == 404
