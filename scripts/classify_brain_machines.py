#!/usr/bin/env python3
"""Classify historical records using an owner-confirmed machine catalog.

Preview by default. --apply requires the exact preview and rechecks its input
before one transaction. Classification does not rewrite submission provenance.
"""
from __future__ import annotations
import argparse
import hashlib
import json
import re
import sqlite3
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from hermes.environment_registry import alias_mentions, path_mentions, profiles, register, under, validate_profiles
from hermes.environment_scope import assign
from hermes.repository import HermesRepository
from hermes.review_notes import ReviewNotes

DEFAULT_LEGACY_VPS_HOSTS = frozenset({'vps', 'do-vps', 'seoul', 'seoul-brain'})
ROOT_PATH = re.compile(r'(?<![A-Za-z0-9_./-])/root(?=/|[^A-Za-z0-9_.-]|$)')


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2)


def capture(connection):
    result = {}
    for table in ('proposals','knowledge_nodes','proposal_knowledge_links','proposal_knowledge_retirements',
                  'brain_environment_scopes','brain_environment_origins','editorial_reviews','editorial_topic_members',
                  'editorial_relationships'):
        exists = connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
        rows = [dict(row) for row in connection.execute(f'SELECT * FROM {table} ORDER BY 1')] if exists else []
        # Usage counters may change during a preview; they are not classification evidence.
        for row in rows:
            for key in ('retrieval_count','last_used_at','outcome_count','last_outcome_at','retrieval_count_30d'):
                row.pop(key, None)
        result[table] = rows
    return result


def digest(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


def build_plan(connection, catalog, *, session_id, reviewer, legacy_vps_hosts=()):
    catalog = validate_profiles(catalog)
    legacy_vps_hosts = sorted({host.strip() for host in legacy_vps_hosts if host.strip()})
    vps_labels = DEFAULT_LEGACY_VPS_HOSTS.union(legacy_vps_hosts)
    has_vps = any(machine['kind'] == 'vps' for machine in catalog)
    snapshot = capture(connection)
    pm = {row['proposal_id']: row for row in snapshot['proposals']}
    nm = {row['id']: row for row in snapshot['knowledge_nodes']}
    linked = {row['knowledge_id']: pm.get(row['proposal_id'],{}) for row in snapshot['proposal_knowledge_links']}
    scopes = {(row['entity_type'],row['entity_id']): row for row in snapshot['brain_environment_scopes']}
    by_machine = {row['machine_id']: row for row in catalog}
    classifications, updates = [], []
    for kind, items in [('proposal',pm),('knowledge',nm)]:
        for identity,item in items.items():
            proposal = item if kind == 'proposal' else linked.get(identity, pm.get(identity,{}))
            # The operative claim takes priority over supporting source locations.
            claim = '\n'.join(str(item.get(key) or '') for key in
                              (('suggested_memory','summary','scope') if kind == 'proposal' else ('content','summary','use_when','avoid_when')))
            supporting = '\n'.join(str(proposal.get(key) or '') for key in ('observation','evidence'))
            original_claim = '\n'.join(str(proposal.get(key) or '') for key in ('suggested_memory','summary','scope'))
            mentioned = path_mentions(claim+'\n'+supporting+'\n'+original_claim,catalog)
            named = alias_mentions(claim+'\n'+supporting+'\n'+original_claim,catalog)
            for machine in sorted(mentioned | named):
                classifications.append(dict(entity_type=kind,entity_id=identity,machine_id=machine,
                  basis='confirmed_directory_mentioned' if machine in mentioned else 'confirmed_name_mentioned'))
            full_text = claim+'\n'+supporting+'\n'+original_claim
            if has_vps and (ROOT_PATH.search(full_text) or proposal.get('source_host') in vps_labels):
                if not any(by_machine[machine]['kind']=='vps' for machine in named):
                    classifications.append(dict(entity_type=kind,entity_id=identity,machine_id='__personal_vps__',basis='owner_root_or_legacy_vps_label'))
            current = scopes.get((kind,identity))
            if not current or not current['server_id']:
                continue
            # Mentions describe storage, not where this advice executes. Only
            # canonicalize the already recorded applicability context.
            # Resolve against the proposed catalog without mutating the live registry.
            if current['server_id'] == '__unresolved__':
                continue
            matches = [machine for machine in catalog if
                       current['server_id'] in {machine['machine_id'], *machine['aliases']}]
            if not matches:
                matches = [machine for machine in catalog if machine['kind'] in {'hpc','server'} and
                           (current['user_root']==machine['user_root'] or under(current['project_root'],machine['user_root']))]
            if len(matches)!=1:
                continue
            environment = {key:current[key] for key in ('server_id','user_root','project_root')}
            environment['server_id'] = matches[0]['machine_id']
            if any(environment[key]!=current[key] for key in environment):
                updates.append(dict(entity_type=kind,entity_id=identity,before=current,environment=environment,
                                    attribution='owner-confirmed-machine-catalog'))
    return dict(schema=1,session_id=session_id,reviewer=reviewer,catalog=catalog,legacy_vps_hosts=legacy_vps_hosts,
                source_digest=digest(snapshot),scope_updates=updates,classifications=classifications,
                generated_at=datetime.now(timezone.utc).isoformat(),applied=False,
                classification_semantics='Historical record mentions; not submission origin or capture connectivity.')


def apply_plan(db, plan):
    # Repository initialization applies only additive, idempotent schema setup.
    repo = HermesRepository(db)
    notes = ReviewNotes(repo)
    now = datetime.now(timezone.utc).isoformat()
    with repo._connect() as connection:
        connection.execute('BEGIN IMMEDIATE')
        before = capture(connection)
        if digest(before) != plan['source_digest']:
            raise ValueError('classification input changed; prepare a fresh preview')
        expected = build_plan(
            connection, plan['catalog'], session_id=plan['session_id'], reviewer=plan['reviewer'],
            legacy_vps_hosts=plan.get('legacy_vps_hosts', ()),
        )
        for key in ('scope_updates','classifications'):
            if expected[key]!=plan[key]:
                raise ValueError('preview does not match its source and catalog')
        register(connection,plan['catalog'])
        for item in plan['classifications']:
            evidence = json.dumps([profile["evidence"] for profile in plan["catalog"]],ensure_ascii=False)
            connection.execute('''INSERT INTO brain_machine_classifications VALUES (?,?,?,?,?,?)
             ON CONFLICT(entity_type,entity_id,machine_id) DO UPDATE SET basis=excluded.basis,
             evidence=excluded.evidence,classified_at=excluded.classified_at
             WHERE basis<>excluded.basis OR evidence<>excluded.evidence''',
             (item['entity_type'],item['entity_id'],item['machine_id'],item['basis'],evidence,now))
        pm = {row['proposal_id']:row for row in before['proposals']}
        nm = {row['id']:row for row in before['knowledge_nodes']}
        latest = {(row['entity_type'],row['entity_id']):row for row in sorted(before['editorial_reviews'],key=lambda row:(row['reviewed_at'],row['id']))}
        valid_notes = {}
        for update in plan['scope_updates']:
            key = (update['entity_type'],update['entity_id'])
            item = (pm if key[0]=='proposal' else nm)[key[1]]
            previous = latest.get(key)
            valid_notes[key] = previous if previous and previous['content_digest']==notes._digest(key[0],item,connection) else None
        refreshed = 0
        for update in plan['scope_updates']:
            kind,identity = update['entity_type'],update['entity_id']
            item = (pm if kind=='proposal' else nm)[identity]
            assign(connection,kind,identity,update['environment'],update['attribution'])
            new_digest = notes._digest(kind,item,connection)
            # Topic membership is navigation; only applicability changed here.
            topic = connection.execute('SELECT * FROM editorial_topic_members WHERE entity_type=? AND entity_id=? ORDER BY created_at DESC,id DESC LIMIT 1',(kind,identity)).fetchone() if before['editorial_topic_members'] else None
            if topic:
                connection.execute('INSERT INTO editorial_topic_members VALUES (?,?,?,?,?,?,?,?)',
                   (str(uuid5(NAMESPACE_URL,plan['session_id']+':machine-topic:'+kind+':'+identity)),topic['topic_id'],kind,identity,new_digest,plan['reviewer'],plan['session_id'],now))
            previous = valid_notes[(kind,identity)]
            if not previous:
                continue
            target = update['environment']['server_id']
            remains_open = previous['disposition'] in {'verify','conflict'}
            reasoning = (previous['reasoning']+'\n' if remains_open else '') + f'本轮仅复核环境归属：用户确认的机器与目录映射为 {target}。正文及原始证据的有效性仍按内容复核处理。'
            next_step = previous['next_step'] if remains_open else '在已确认的机器、用户和原项目范围内使用；继续核对当前数据与流程是否仍适用。'
            connection.execute('INSERT INTO editorial_reviews VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (str(uuid5(NAMESPACE_URL,plan['session_id']+':machine-review:'+kind+':'+identity)),kind,identity,new_digest,
                 plan['reviewer'],plan['session_id'],previous['title_zh'],previous['summary_zh'],
                 previous['disposition'] if remains_open else ('verify' if target=='__unresolved__' else 'scope'),reasoning,
                 next_step,previous['related_id'],'owner_confirmed_scope_only',now))
            refreshed += 1
        after = capture(connection)
        for table in ('proposals','knowledge_nodes','proposal_knowledge_links','proposal_knowledge_retirements','brain_environment_origins','editorial_relationships'):
            if before[table]!=after[table]:
                raise ValueError(f'protected historical data changed: {table}')
        if connection.execute('PRAGMA quick_check').fetchone()[0]!='ok':
            raise ValueError('database integrity check failed')
    result = dict(plan,applied=True,scope_review_notes_added=refreshed,
                  scopes_by_machine=dict(Counter(item['environment']['server_id'] for item in plan['scope_updates'])))
    return result


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db',required=True,type=Path)
    parser.add_argument('--catalog',type=Path)
    parser.add_argument('--session-id')
    parser.add_argument('--reviewer',default='codex')
    parser.add_argument('--plan',type=Path)
    parser.add_argument('--legacy-vps-host', action='append', default=[],
                        help='Additional historical VPS label to recognize in the preview (repeatable).')
    parser.add_argument('--apply',action='store_true')
    parser.add_argument('--output',required=True,type=Path)
    args=parser.parse_args(argv)
    if args.apply:
        if not args.plan:parser.error('--apply requires --plan')
        if args.legacy_vps_host:parser.error('--legacy-vps-host requires a fresh preview')
        result=apply_plan(args.db,json.loads(args.plan.read_text()))
    else:
        if not args.catalog or not args.session_id:parser.error('preview requires --catalog and --session-id')
        catalog=validate_profiles(json.loads(args.catalog.read_text())['machines'])
        with sqlite3.connect(f'file:{args.db}?mode=ro',uri=True) as connection:
            connection.row_factory=sqlite3.Row
            connection.execute('BEGIN')
            result=build_plan(connection,catalog,session_id=args.session_id,reviewer=args.reviewer,
                              legacy_vps_hosts=args.legacy_vps_host)
    args.output.write_text(encode(result)+'\n')
    print(encode(dict(applied=result['applied'],scope_updates=len(result['scope_updates']),
                     classifications=len(result['classifications']),
                     scopes_by_machine=dict(Counter(item['environment']['server_id'] for item in result['scope_updates'])))))

if __name__=='__main__':main()
