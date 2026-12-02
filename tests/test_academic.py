from __future__ import annotations
import json
import sqlite3
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from hermes.academic import AcademicProjects, locate
from hermes.academic_ui import index_page, project_page, evidence_page
from hermes.environment_registry import register, resolve_context
from hermes.environment_scope import assign, get_scope, scope_matches
from hermes.event_store import EventStore, StaticPrincipalAdapter
from hermes.repository import HermesRepository
from test_project_activity import _app

MACHINES = [dict(machine_id=name,display_name=name,kind='hpc',purpose='学术任务',user_root=root,aliases=[],evidence='owner-confirmation:test') for name,root in [('fixture-cluster-a','/gpfs/hpc/home/group/fixture-user'),('fixture-cluster-b','/hpc/home/fixture-user'),('fixture-research-server','/zs32/home/fixture-user')]]
NOW=datetime(2026,12,1,tzinfo=timezone.utc)


def setup(path):
    repo=HermesRepository(path)
    with repo._connect() as c:
        register(c,MACHINES)
    view=AcademicProjects(path)
    view.initialize()
    return repo,view


def event(path, *, cwd='/hpc/home/fixture-user/project/work/apa', text='整理完成', day=30, workspace='personal', identity=None):
    store=EventStore(path,principal=StaticPrincipalAdapter(actor='codex',workspace=workspace,project='apa'))
    try:
        return store.record_event(id=identity or str(uuid4()),project_id='apa',agent_id='codex',occurred_at=datetime(2026,11,day,tzinfo=timezone.utc),action='summary',result='completed',capture={'kind':'summary','text':text,'cwd':cwd,'session_id':'s','host_hash':'h'})
    finally:
        store.close()


def test_registry_corrects_known_paths_without_broadening_or_changing_origin(tmp_path):
    repo,_=setup(tmp_path/'db')
    with repo._connect() as c:
        raw=dict(server_id='hpc-login01',user_root=MACHINES[0]['user_root'],project_root=MACHINES[0]['user_root']+'/project/work/apa')
        assert resolve_context(c,raw)['server_id']=='fixture-cluster-a'
        scope=dict(server_id='fixture-cluster-a',user_root=MACHINES[0]['user_root'],project_root=raw['project_root'])
        assert scope_matches(scope,raw,connection=c)
        assert not scope_matches(scope,dict(server_id='hpc-login01',user_root='/hpc/home/fixture-user',project_root='/hpc/home/fixture-user/project/work/apa'),connection=c)
        assert resolve_context(c,{'server_id':'vps','user_root':'/root'})['server_id']=='vps'
        assert resolve_context(c,{'server_id':'__unresolved__','user_root':'/hpc/home/fixture-user'})['server_id']=='__unresolved__'
        assign(c,'knowledge','k',raw)
        assert get_scope(c,'knowledge','k')['server_id']=='fixture-cluster-a'


def test_projects_use_actual_cwd_latest_revisions_and_workspace_boundaries(tmp_path):
    path=tmp_path/'db';_,view=setup(path)
    first=event(path,text='old')
    event(path,identity=first['id'],text='latest')
    event(path,cwd='/hpc/home/fixture-user/project/work/apa/pub',day=29)
    event(path,workspace='other',text='separate')
    event(path,cwd='/root',text='not academic')
    event(path,cwd='/hpc/home/fixture-user2/project/work/leak',text='wrong prefix')
    event(path,cwd='/hpc/home/fixture-user/.cache/probe',text='temporary')
    event(path,cwd='',text='mentions /gpfs/hpc/home/group/fixture-user/project/work/apa only')
    with sqlite3.connect(path) as c:
        before=c.execute('select * from source_events order by id,version').fetchall()
    data=view.snapshot(now=NOW)
    assert len(data['machines'])==3
    assert len(data['projects'])==2
    personal=next(p for p in data['projects'] if p['workspace']=='personal')
    assert personal['event_count']==2
    assert personal['root']=='/hpc/home/fixture-user/project/work/apa'
    assert personal['session_count']==1
    assert len(personal['paths'])==2
    assert personal['recent'][0]['text']=='latest'
    assert all('not academic' not in e['text'] for p in data['projects'] for e in p['recent'])
    assert not data['machines'][0]['captured_projects']
    with sqlite3.connect(path) as c:
        assert before==c.execute('select * from source_events order by id,version').fetchall()


def test_week_window_does_not_delete_old_evidence_or_invent_a_completed_chain(tmp_path):
    path=tmp_path/'db';_,view=setup(path)
    old=event(path,day=20)
    event(path,day=30)
    p=view.snapshot(now=NOW)['projects'][0]
    assert p['event_count']==2 and len(p['recent'])==1
    assert p['step_count']==0 and not p['steps']
    assert view.evidence(p['key'],old['id'],1)['id']==old['id']


def test_steps_keep_provenance_old_versions_and_project_identity(tmp_path):
    path=tmp_path/'db';_,view=setup(path)
    first=event(path)
    p=view.snapshot(now=NOW)['projects'][0]
    ref=dict(id=first['id'],version=1)
    step=view.save_step(p['key'],title='明确来源',input_text='input',operation_text='script',output_text='output',source_refs=[ref])
    with pytest.raises(ValueError,match='版本'):
        view.save_step(p['key'],title='缺版本',input_text='input',operation_text='op',output_text='output',state='recorded')
    revised=view.save_step(p['key'],title='补齐版本',input_text='sha256:input',operation_text='script@abc',output_text='run-001/out',version_note='input digest + script commit abc',state='recorded',replaces=step)
    assert view.project(p['key'])['steps'][0]['source_refs']==[ref]
    with pytest.raises(ValueError,match='已更新'):
        view.save_step(p['key'],title='旧表单',input_text='',operation_text='',output_text='',replaces=step)
    event(path,identity=first['id'],cwd='/root',text='new revision moved')
    saved=view.project(p['key'])
    assert saved['step_count']==1 and saved['steps'][0]['id']==revised
    assert view.evidence(p['key'],first['id'],1)['text']=='整理完成'
    assert view.evidence(p['key'],first['id'],2) is None
    with sqlite3.connect(path) as c:
        assert c.execute('select count(*) from academic_steps').fetchone()[0]==2


def test_cross_project_evidence_rejected_and_ui_escapes_captured_text(tmp_path):
    path=tmp_path/'db';_,view=setup(path)
    payload='<img src=x onerror="boom()">'
    first=event(path,text=payload)
    other=event(path,cwd='/hpc/home/fixture-user/project/work/ati')
    p=next(p for p in view.snapshot(now=NOW)['projects'] if p['name']=='apa')
    assert view.evidence(p['key'],other['id'],1) is None
    with pytest.raises(ValueError,match='来源'):
        view.save_step(p['key'],title='错误来源',input_text='',operation_text='',output_text='',source_refs=[dict(id=other['id'],version=1)])
    for html in [project_page(p),evidence_page(p,view.evidence(p['key'],first['id'],1))]:
        assert payload not in html and '&lt;img' in html
    assert 'href="/projects?view=all">全部活动' in index_page(view.snapshot(now=NOW))
    assert locate('/hpc/home/fixture-user/../fixture-user2/work',MACHINES) is None


def test_owner_endpoints_and_form_preserve_auth_and_csrf(tmp_path):
    client,path=_app(tmp_path,auth=True,scoped=True)
    _,view=setup(path)
    first=event(path)
    p=view.snapshot(now=NOW)['projects'][0]
    url='/academic/projects/'+p['key']
    for endpoint in ['/','/projects',url,url+'/evidence/'+first['id']+'/1','/api/workspace/academic']:
        assert client.get(endpoint,follow_redirects=False).status_code in (303,401)
        assert client.get(endpoint,headers={'Authorization':'Bearer agent-token'},follow_redirects=False).status_code in (303,401,403)
        assert client.get(endpoint,headers={'Authorization':'Bearer owner-token'}).status_code==200
    headers={'Authorization':'Bearer owner-token'}
    response=client.post(url+'/steps',headers=headers,data={'title':'new','input_text':'in','operation_text':'op','output_text':'out','state':'draft'},follow_redirects=False)
    assert response.status_code==303
    assert client.get('/api/workspace/academic',headers=headers).headers['cache-control']=='no-store'
    login=client.post('/login',data={'username':'owner','password':'owner-token'},headers={'Origin':'http://testserver'},follow_redirects=False)
    assert login.status_code==303
    assert 'academic-workbench' in client.get('/').text
    assert client.post(url+'/steps',headers={'Origin':'https://evil.test'},data={'title':'bad'}).status_code==403
    assert view.project(p['key'])['draft_count']==1
    assert client.get('/projects?view=all',headers=headers).status_code==200


def test_single_save_button_handles_drafts_and_complete_steps(tmp_path):
    client, path = _app(tmp_path)
    _, view = setup(path)
    event(path)
    project = view.project(view.snapshot(now=NOW)['projects'][0]['key'])
    url = '/academic/projects/' + project['key']

    page = client.get(url)
    assert page.text.count('value="auto"') == 1
    projects = client.get('/projects').text
    assert f'href="{url}?write=1"' in projects
    writing = client.get(url + '?write=1')
    assert 'id="new-step" open' in writing.text
    assert 'required autofocus' in writing.text
    draft = client.post(url + '/steps', data={'title': '记下结果', 'state': 'auto'})
    assert draft.status_code == 200 and '已存为草稿。' in draft.text
    home = client.get('/').text
    assert 'id="quick-start-title"' not in home
    header = home.split('<header class="academic-index-header">', 1)[1].split('</header>', 1)[0]
    assert 'href="/start">试着记一步</a>' in header
    saved_id = view.project(project['key'])['steps'][0]['id']
    projects = client.get('/projects').text
    assert f'href="{url}?edit={saved_id}#step-{saved_id}"' in projects
    editing = client.get(url + '?edit=' + saved_id)
    assert '<details open><summary>编辑步骤</summary>' in editing.text

    saved = client.post(url + '/steps', data={
        'replaces': saved_id, 'title': '记下结果', 'state': 'auto',
        'input_text': 'data.tsv', 'operation_text': '分析', 'output_text': 'summary.tsv',
        'version_note': '文件批次 4',
    })
    assert saved.status_code == 200 and '步骤已保存。' in saved.text
    current = view.project(project['key'])
    assert current['step_count'] == 1 and current['draft_count'] == 0


def test_practice_is_available_without_project_data(tmp_path):
    client, _ = _app(tmp_path)
    page = client.get('/start')
    assert page.status_code == 200
    assert 'id="practice-form"' in page.text
    assert '练习内容只在这页显示。' in page.text
    assert 'href="/projects#my-projects">去项目列表' in page.text
    assert client.get('/workspace-assets/practice.js').status_code == 200
    assert client.get('/api/workspace/academic').json()['projects'] == []


def test_classification_is_reviewed_idempotent_and_preserves_original_records(tmp_path):
    from hermes.integrate import integrate
    from hermes.review_notes import ReviewNotes
    from scripts.classify_brain_machines import build_plan,apply_plan,capture
    path=tmp_path/'db'
    repo=HermesRepository(path)
    node=integrate(content='Check /gpfs/hpc/home/group/fixture-user/project/work/apa/input.tsv before reuse.',source='fixture',category='rule',domain='science',evidence=['fixture://path'],repo=repo,environment={'server_id':'hpc-login01','user_root':'/hpc/home/fixture-user'})
    repo.update_knowledge_node(node.node_id,stage='verified')
    ReviewNotes(repo)
    with repo._connect() as c:
        plan=build_plan(c,MACHINES,session_id='fixture',reviewer='codex')
        before=capture(c)
    assert len(plan['scope_updates'])==1
    assert plan['scope_updates'][0]['environment']['server_id']=='fixture-cluster-b'
    assert any(i['machine_id']=='fixture-cluster-a' for i in plan['classifications'])
    assert apply_plan(path,plan)['applied']
    with repo._connect() as c:
        after=capture(c)
        assert get_scope(c,'knowledge',node.node_id)['user_root']==MACHINES[1]['user_root']
        for table in ('proposals','knowledge_nodes','brain_environment_origins','proposal_knowledge_links'):
            assert before[table]==after[table]
        rerun=build_plan(c,MACHINES,session_id='fixture-2',reviewer='codex')
    assert not rerun['scope_updates']
    repo.update_knowledge_node(node.node_id,summary='Changed after preview')
    with pytest.raises(ValueError,match='input changed'):
        apply_plan(path,rerun)


def test_legacy_vps_labels_are_explicit_and_persist_through_apply(tmp_path):
    from hermes.review_notes import ReviewNotes
    from scripts.classify_brain_machines import apply_plan, build_plan
    from test_pipeline import _proposal

    path = tmp_path / 'db'
    repo = HermesRepository(path)
    ReviewNotes(repo)
    host = 'fixture-legacy-vps'
    repo.insert_proposal(dict(_proposal('legacy-proposal', state='pending'), source_host=host))
    catalog = [dict(MACHINES[0], kind='vps')]
    with repo._connect() as connection:
        default = build_plan(connection, catalog, session_id='fixture', reviewer='codex')
        with_label = build_plan(connection, catalog, session_id='fixture', reviewer='codex', legacy_vps_hosts=[host])

    assert default['classifications'] == []
    assert with_label['classifications'][0]['machine_id'] == '__personal_vps__'
    assert apply_plan(path, with_label)['applied']
    assert repo.get_proposal('legacy-proposal')['source_host'] == host


def test_purge_deletes_obsolete_content_keeps_shared_knowledge_and_blocks_reimport(tmp_path):
    from hermes.integrate import integrate
    from hermes.proposals import ProposalWriter
    from hermes.ingest import IngestionService
    from hermes.exporter import ExportCompiler
    from scripts.purge_obsolete_brain import plan,apply
    from test_pipeline import _proposal
    path=tmp_path/'db';repo,view=setup(path)
    dropped_id=str(uuid4())
    proposal=_proposal(dropped_id,state='rejected')
    repo.insert_proposal(proposal)
    repo.insert_proposal(_proposal('kept',state='approved_for_export'))
    repo.insert_proposal(_proposal('old-copy',state='superseded'))
    old=integrate(content='Unique obsolete content alpha.',source='test',category='rule',domain='tech',repo=repo)
    good=integrate(content='Independent maintained content beta.',source='test',category='rule',domain='tech',repo=repo)
    repo.update_knowledge_node(old.node_id,stage='deprecated')
    repo.update_knowledge_node(good.node_id,stage='verified',confidence=.9)
    repo.link_proposal_knowledge(dropped_id,old.node_id,action='created')
    repo.link_proposal_knowledge('kept',good.node_id,action='created')
    repo.link_proposal_knowledge('old-copy',good.node_id,action='merged')
    first=event(path)
    project=view.snapshot(now=NOW)['projects'][0]
    view.save_step(project['key'],title='preserve',input_text='',operation_text='',output_text='',source_refs=[{'id':first['id'],'version':1}])
    export=lambda:{n.id for n in ExportCompiler(repo=repo,sync_root=tmp_path)._exportable_knowledge_nodes()}
    before=export()
    reviewed=plan(repo)
    assert set(reviewed['proposals'])=={dropped_id,'old-copy'}
    assert set(reviewed['knowledge'])=={old.node_id}
    result=apply(repo,reviewed)
    assert result['remaining_proposals']==1 and result['remaining_knowledge']==1
    assert repo.get_knowledge_node(old.node_id) is None
    assert repo.get_knowledge_node(good.node_id).stage=='verified'
    assert export()==before
    assert view.project(project['key'])['draft_count']==1
    assert repo.is_entity_deleted('proposal',dropped_id)
    assert repo.is_entity_deleted('knowledge',old.node_id)
    with pytest.raises(ValueError,match='deleted'):
        repo.insert_proposal(proposal)
    with repo._connect() as c:
        with pytest.raises(sqlite3.IntegrityError,match='deleted'):
            c.execute("INSERT INTO proposals SELECT ?,source_agent,source_host,created_at,project_key,category,risk_level,summary,observation,why_it_matters,suggested_memory,scope,evidence,state,semantic_hash,semantic_duplicate_of,supersedes,reviewer_priority,retrieval_count_30d,inserted_at,weight,domain FROM proposals WHERE proposal_id='kept'",(dropped_id,))
    writer=ProposalWriter(tmp_path/'inbox')
    candidate=writer.write(source_agent='test',source_host='ci',project_key='brain',category='rule',risk_level='medium',summary='Old content',observation='old',why_it_matters='old',suggested_memory='old',scope='project',evidence='old')
    candidate.write_text(candidate.read_text().replace(candidate.stem,dropped_id))
    outcome=IngestionService(repo=repo,sync_root=tmp_path).ingest_path(candidate)
    assert outcome.route=='deleted' and not repo.has_proposal(dropped_id)
    assert not plan(repo)['proposals'] and not plan(repo)['knowledge']


def test_remote_mentions_are_locations_and_never_create_projects(tmp_path):
    from hermes.academic import StorageLocations
    from hermes.academic_ui import locations_page
    from test_pipeline import _proposal
    path=tmp_path/'db';repo,view=setup(path)
    remote='/zs32/home/fixture-user/data/COHORT_A'
    first=event(path,cwd='/hpc/home/fixture-user/project/work/apa',text='数据位于 '+remote)
    proposal=_proposal(str(uuid4()),state='pending')
    proposal['summary']='COHORT_A 数据位置'
    proposal['suggested_memory']='COHORT_A 输入保存在 `'+remote+'`。'
    proposal['observation']='在 /gpfs/hpc/home/group/fixture-user/project/work/remote_copy 只提及路径。'
    proposal['evidence']=json.dumps(['/gpfs/hpc/home/group/fixture-user/.codex/proposals/private.md'])
    repo.insert_proposal(proposal)
    data=view.snapshot(now=NOW)
    assert len(data['projects'])==1
    assert data['projects'][0]['machine_id']=='fixture-cluster-b'
    assert not any(p['workspace']=='__historical__' for p in data['projects'])
    location=next(i for i in data['locations'] if i['path']==remote)
    assert location['host']=='fixture-research-server'
    assert location['checked_at'] is None and location['status']=='historical_mention'
    assert location['sources'][0]['id']==proposal['proposal_id']
    assert not any('/.codex/' in item['path'] for item in data['locations'])
    assert any(i['host']=='fixture-research-server' and i['status']=='owner_reported' for i in data['locations'])
    assert StorageLocations(path).search('COHORT_A 数据位置')[0]['path']==remote
    assert StorageLocations(path).search('totally-unrelated-keyword')==[]
    html=index_page(data)
    assert '先选机器' not in html and '历史项目线索' not in html and 'class="machine"' not in html
    assert 'href="/locations">数据与脚本' in html
    assert '/proposals/'+proposal['proposal_id'] in locations_page([location])
    assert view.evidence(data['projects'][0]['key'],first['id'],1)


def test_location_retrieval_is_host_independent_and_preserves_owner_boundary(tmp_path, monkeypatch):
    import asyncio
    from hermes.mcp_server import _execute_tool
    from test_pipeline import _proposal
    client,path=_app(tmp_path,auth=True,scoped=True)
    repo,_=setup(path)
    remote='/zs32/home/fixture-user/data/COHORT_B'
    proposal=_proposal(str(uuid4()),state='pending')
    proposal['summary']='COHORT_B 输入数据'
    proposal['suggested_memory']='COHORT_B 数据保存在 '+remote
    repo.insert_proposal(proposal)
    body=dict(query='COHORT_B 数据在哪里',session_id='location-test',environment={'server_id':'my-vps','user_root':'/root'})
    embedding_calls=[]
    def forbidden_embedding(*args, **kwargs):
        embedding_calls.append(args)
        return None
    monkeypatch.setattr('hermes.embedding.embed_text',forbidden_embedding)
    payload=client.post('/api/v1/brain/retrieve',headers={'Authorization':'Bearer owner-token'},json=body).json()
    assert payload['locations'][0]['host']=='fixture-research-server' and payload['locations'][0]['path']==remote
    assert payload['results']==[] and payload['outcome_required'] is False
    assert payload['retrieval_id']==''
    assert client.get('/locations',headers={'Authorization':'Bearer owner-token'}).status_code==200
    assert client.get('/locations',headers={'Authorization':'Bearer agent-token'},follow_redirects=False).status_code in (303,401,403)
    mcp=json.loads(asyncio.run(_execute_tool(repo,'retrieve_knowledge',body))[0].text)
    assert mcp['locations'][0]['path']==remote and mcp['outcome_required'] is False
    assert embedding_calls==[]
    # Give the scoped token knowledge:read; this is still not an owner-wide directory grant.
    tokens=json.loads((tmp_path/'tokens.json').read_text())
    tokens['tokens'][0]['permissions'].append('knowledge:read')
    (tmp_path/'tokens.json').write_text(json.dumps(tokens))
    scoped=client.post('/api/v1/brain/retrieve',headers={'Authorization':'Bearer agent-token'},json=body)
    assert scoped.status_code==200 and scoped.json()['locations']==[]
