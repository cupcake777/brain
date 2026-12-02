from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from uuid import uuid4

from hermes.academic import AcademicProjects, StorageLocations
from hermes.environment_registry import SCHEMA, migrate_machine_kinds, profiles, register, resolve_context
from hermes.environment_scope import inventory, page
from hermes.event_store import EventStore, StaticPrincipalAdapter
from hermes.repository import HermesRepository


def machine(name='fixture-research-server', kind='server'):
    return dict(machine_id=name, display_name=name, kind=kind, purpose='学术任务',
                user_root='/zs32/home/owner', aliases=[], evidence='test://owner-confirmation')


def test_legacy_catalog_migrates_transactionally_and_keeps_rows():
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA.replace("('hpc','server','vps')", "('hpc','vps')"))
    conn.execute("INSERT INTO brain_machine_registry VALUES ('legacy','legacy','hpc','academic','/old','[]','test://old','original')")
    conn.execute('CREATE INDEX registry_purpose ON brain_machine_registry(purpose)')
    before = [tuple(r) for r in conn.execute('SELECT * FROM brain_machine_registry')]
    assert migrate_machine_kinds(conn)
    assert before == [tuple(r) for r in conn.execute('SELECT * FROM brain_machine_registry')]
    assert not migrate_machine_kinds(conn)
    register(conn, [machine()])
    assert next(p for p in profiles(conn) if p['machine_id']=='fixture-research-server')['kind']=='server'
    assert conn.execute("SELECT 1 FROM sqlite_master WHERE name='registry_purpose'").fetchone()
    assert conn.execute('PRAGMA integrity_check').fetchone()[0]=='ok'


def test_standalone_server_remains_academic_and_has_accurate_label(tmp_path):
    path=tmp_path/'brain.sqlite3'
    repo=HermesRepository(path)
    with repo._connect() as conn:
        register(conn,[machine()])
        assert resolve_context(conn,dict(server_id='historical',user_root='/zs32/home/owner'))['server_id']=='fixture-research-server'
        html=page(inventory(conn))
        assert '独立服务器' in html and '个人 VPS' not in html
    store=EventStore(path,principal=StaticPrincipalAdapter(actor='codex',workspace='personal',project='apa'))
    try:
        store.record_event(id=str(uuid4()),project_id='apa',agent_id='codex',occurred_at=datetime.now(timezone.utc),
                           action='summary',result='completed',
                           capture={'kind':'summary','text':'result','cwd':'/zs32/home/owner/project/work/apa','session_id':'real-fixture','host_hash':'fixture-research-server'})
    finally:
        store.close()
    data=AcademicProjects(path).snapshot()
    assert data['machines'][0]['kind']=='server'
    assert len(data['projects'])==1 and data['projects'][0]['machine_id']=='fixture-research-server'
    locations=StorageLocations(path).snapshot()
    assert any(item['host']=='fixture-research-server' for item in locations)
