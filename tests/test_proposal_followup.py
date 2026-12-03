from datetime import datetime, timezone
import json
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from hermes.app import create_app
from hermes.config import HermesConfig
from hermes.event_store import EventStore, StaticPrincipalAdapter
from hermes.proposal_followup import target
from hermes.repository import HermesRepository
from hermes.review_notes import ReviewNotes
from hermes.runtime import HermesRuntime
from hermes.scoped_auth import ScopedPrincipalRegistry


def auth(actor):
    return {'Authorization': f'Bearer test-{actor}'}


@pytest.fixture
def setup(tmp_path):
    registry = tmp_path / 'tokens.json'
    registry.write_text(json.dumps({'version': 1, 'tokens': [
        {'actor': actor, 'workspace': 'workspace', 'projects': ['general', 'other-project'],
         'token_sha256': ScopedPrincipalRegistry.token_digest(f'test-{actor}'),
         'permissions': ['proposals:read', 'proposals:write']}
        for actor in ('submitter', 'other-agent')
    ]}))
    config = HermesConfig(sync_root=tmp_path / 'sync', db_path=tmp_path / 'brain.sqlite3', auth_token='test-owner',
                          brain_v2_enabled=True, brain_v2_actor='owner', brain_v2_workspace='workspace',
                          brain_v2_project='general', brain_scoped_tokens_file=str(registry))
    repo = HermesRepository(config.db_path)
    client = TestClient(create_app(repo=repo, sync_root=config.sync_root, config=config), follow_redirects=False)
    return config, repo, client


def submit_v1(config, repo, client, headers):
    submission = client.post('/api/v1/brain/propose', headers=headers, json={
        'summary': 'Attach the scheduler log to a completed rerun',
        'observation': 'The stored result did not identify which exact execution it came from.',
        'why_it_matters': 'Reviewers need an origin for a reported check.',
        'suggested_memory': 'Keep a scheduler log reference with the completion record.',
        'category': 'workflow_hint', 'risk_level': 'low', 'session_id': 'source-session',
        'agent': 'other-agent',
        'evidence': [{'source_type': 'test', 'source_uri': 'test://status', 'quoted_excerpt': 'rerun completed'}],
    })
    assert submission.status_code == 202, submission.text
    proposal_id = submission.json()['proposal_id']
    assert HermesRuntime(config=config, repo=repo).run_scan_cycle().ingested_count == 1
    return proposal_id


def request_from_owner(repo, client, lane, proposal_id, actor='submitter', prompt='提供调度日志'):
    with repo._connect() as conn:
        revision = target(conn, lane, proposal_id)['revision']
    return client.post(f'/api/review/evidence/{lane}/{proposal_id}', headers=auth('owner'), data={
        'revision': revision, 'prompt': prompt, 'actor': actor, 'workspace': 'workspace', 'project': 'general',
    })


def test_verify_note_dispatches_only_to_authenticated_submitter_and_renders_reply(setup):
    config, repo, client = setup
    proposal_id = submit_v1(config, repo, client, auth('submitter'))
    item = repo.get_proposal(proposal_id)
    notes = ReviewNotes(repo)
    notes.record('proposal', item, reviewer='reviewer', session_id='reviewer-session', title_zh='调度日志',
                 summary_zh='查阅对应的日志。', disposition='verify', reasoning='缺少执行记录。',
                 next_step='请提供调度日志。', expected_digest=notes.digest('proposal', item))
    inbox = '/api/v1/brain/evidence-requests'
    response = client.get(inbox, headers=auth('submitter'))
    assert response.status_code == 200, response.text
    request, = response.json()['items']
    assert request['proposal_id'] == proposal_id and request['source_session_id'] == 'source-session'
    assert request['prompt'] == '请提供调度日志。'
    assert client.get(inbox, headers=auth('other-agent')).json() == {'items': []}
    different_project = auth('submitter') | {'X-Brain-Project': 'other-project'}
    assert client.get(inbox, headers=different_project).json() == {'items': []}
    reply_url = f"{inbox}/{request['id']}/reply"
    reply = {'result': 'provided', 'note': '找到了调度输出。', 'evidence': [
        {'source_type': 'fixture', 'source_uri': 'test://scheduler/log', 'quoted_excerpt': 'job 42 exited 0 <fixture>'}
    ]}
    assert client.post(reply_url, headers=auth('other-agent'), json=reply).status_code == 404
    assert client.post(reply_url, headers=different_project, json=reply).status_code == 404
    assert client.post(reply_url, headers=auth('submitter'), json=reply | {'evidence': []}).status_code == 422
    assert client.post(reply_url, headers=auth('submitter'), json=reply).json()['status'] == 'replied'
    assert client.post(reply_url, headers=auth('submitter'), json=reply).json()['status'] == 'already_replied'
    assert client.post(reply_url, headers=auth('submitter'), json=reply | {'note': 'different'}).status_code == 409
    assert client.get(inbox, headers=auth('submitter')).json() == {'items': []}
    page = client.get(f'/review/{proposal_id}', headers=auth('owner'))
    assert page.status_code == 200 and '已提供证据' in page.text and 'job 42 exited 0 &lt;fixture&gt;' in page.text
    assert repo.get_proposal(proposal_id)['state'] == item['state']


def test_unknown_legacy_submitter_can_be_assigned_and_stale_reply_is_rejected(setup):
    config, repo, client = setup
    proposal_id = submit_v1(config, repo, client, auth('owner'))
    assert request_from_owner(repo, client, 'v1', proposal_id, actor='unknown').status_code == 422
    assert request_from_owner(repo, client, 'v1', proposal_id, actor='other-agent').status_code == 303
    assert request_from_owner(repo, client, 'v1', proposal_id, actor='other-agent').status_code == 303
    inbox = '/api/v1/brain/evidence-requests'
    item, = client.get(inbox, headers=auth('other-agent')).json()['items']
    assert not item['source_session_id']
    with repo._connect() as conn:
        conn.execute('UPDATE proposals SET summary=? WHERE proposal_id=?', ('Updated proposal', proposal_id))
    reply = {'result': 'not_found', 'note': '已检查任务输出目录。'}
    assert client.post(f"{inbox}/{item['id']}/reply", headers=auth('other-agent'), json=reply).status_code == 409
    assert client.get(inbox, headers=auth('other-agent')).json() == {'items': []}


def test_v2_request_reply_returns_to_the_same_proposal(setup):
    config, repo, client = setup
    now = datetime.now(timezone.utc)
    proposal_id, event_id = uuid4(), uuid4()
    store = EventStore(config.db_path, principal=StaticPrincipalAdapter(actor='submitter', workspace='workspace', project='general'))
    store.record_event(id=event_id, project_id='general', agent_id='submitter', occurred_at=now,
                       action='Check rerun', result='completed')
    store.create_proposal(id=proposal_id, project_id='general', agent_id='submitter', occurred_at=now,
                          action='Check rerun', result='completed', lesson='Keep the scheduler log reference.',
                          draft=True, source_refs=[{'type': 'execution', 'id': str(event_id)}])
    store.close()
    assert request_from_owner(repo, client, 'v2', proposal_id).status_code == 303
    inbox = '/api/v1/brain/evidence-requests'
    item, = client.get(inbox, headers=auth('submitter')).json()['items']
    assert item['lane'] == 'v2' and item['proposal_id'] == str(proposal_id)
    reply = client.post(f"{inbox}/{item['id']}/reply", headers=auth('submitter'),
                        json={'result': 'not_found', 'note': '检查了归档目录，没有找到运行日志。'})
    assert reply.status_code == 200, reply.text
    logged_in = client.post('/login', data={'username': 'owner', 'password': 'test-owner'},
                            headers={'Origin': 'http://testserver'})
    assert logged_in.status_code in (200, 303)
    page = client.get(f'/proposals/{proposal_id}', headers=auth('owner'))
    assert page.status_code == 200 and '已检查，未找到证据' in page.text
    assert '检查了归档目录' in page.text


def test_agent_prompt_and_cli_reply_use_assigned_request(monkeypatch, tmp_path, capsys):
    import runpy
    import sys
    from pathlib import Path

    scripts = Path(__file__).resolve().parents[1] / 'skills' / 'brain-loop' / 'scripts'
    monkeypatch.syspath_prepend(str(scripts))
    import brain

    request_id = str(uuid4())
    request_calls = []

    def request(path, **kwargs):
        request_calls.append((path, kwargs))
        if path.endswith('/reply'):
            return {'status': 'replied'}
        return {'items': [{'id': request_id, 'prompt': 'Stored request text'}]}

    monkeypatch.setenv('BRAIN_URL', 'https://brain.example.invalid')
    monkeypatch.setenv('BRAIN_TOKEN', 'fixture-token')
    monkeypatch.setenv('BRAIN_AGENT', 'fixture-agent')
    monkeypatch.setenv('BRAIN_REVIEW_PROJECT', 'general')
    monkeypatch.setenv('BRAIN_SESSION_ID', 'reply-session')
    monkeypatch.setattr(brain, 'request', request)
    monkeypatch.setattr(brain, 'resolve_token', lambda: 'fixture-token')
    monkeypatch.setattr(sys, 'argv', ['brain_hook_launcher.py', 'evidence-prompt', 'codex'])
    with pytest.raises(SystemExit) as hook_exit:
        runpy.run_path(str(scripts / 'brain_hook_launcher.py'), run_name='__main__')
    assert hook_exit.value.code == 0
    output = json.loads(capsys.readouterr().out)['hookSpecificOutput']
    assert output['hookEventName'] == 'UserPromptSubmit'
    assert 'evidence-inbox' in output['additionalContext'] and 'Stored request text' not in output['additionalContext']
    assert request_calls[0] == ('/api/v1/brain/evidence-requests', {'write': True, 'timeout': 1.0, 'project': 'general'})

    reply_file = tmp_path / 'reply.json'
    reply_file.write_text(json.dumps({'result': 'not_found', 'note': 'Checked the original run directory.'}))
    args = brain.parser().parse_args(['evidence-reply', request_id, str(reply_file)])
    assert args.handler(args) == {'status': 'replied'}
    assert request_calls[-1][0] == f'/api/v1/brain/evidence-requests/{request_id}/reply'
    assert request_calls[-1][1]['payload']['session_id'] == 'reply-session'
    assert request_calls[-1][1]['project'] == 'general'
