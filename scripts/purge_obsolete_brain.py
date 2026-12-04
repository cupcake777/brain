#!/usr/bin/env python3
"""Delete reviewed legacy material; keep only IDs to prevent old inbox files resurrecting it."""
from __future__ import annotations
import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from hermes.repository import HermesRepository
from hermes.editorial_relations import EditorialRelations


def encode(value):
    return json.dumps(value,ensure_ascii=False,sort_keys=True,indent=2)


def snapshot(c):
    result={}
    for table in ('proposals','knowledge_nodes','proposal_knowledge_links','proposal_knowledge_retirements','editorial_relationships','editorial_relationship_retirements','brain_environment_scopes','academic_steps'):
        if c.execute("SELECT 1 FROM sqlite_master WHERE name=?",(table,)).fetchone():
            result[table]=[dict(r) for r in c.execute(f'SELECT * FROM {table} ORDER BY 1')]
    return result


def digest(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


def plan(repo):
    view=EditorialRelations(repo).snapshot()
    current={e['id'] for e in view['edges']}
    with repo._connect() as c:
        source=snapshot(c)
        proposals={r['proposal_id']:r for r in source['proposals']}
        nodes={r['id']:r for r in source['knowledge_nodes']}
        retired={r['proposal_id']:r['reason'] for r in source['proposal_knowledge_retirements']}
        links={r['proposal_id']:r['knowledge_id'] for r in source['proposal_knowledge_links']}
        dead={identity:'stage=deprecated' for identity,r in nodes.items() if r['stage']=='deprecated'}
        selected={}
        for identity,p in proposals.items():
            if p['state'] in {'rejected','superseded'}:
                selected[identity]='state='+p['state']
            elif identity in retired:
                selected[identity]='previously retired: '+retired[identity]
            elif links.get(identity) in dead:
                selected[identity]='linked knowledge is deprecated'
        relationships=[]
        for edge in source['editorial_relationships']:
            endpoints=[(edge['source_type'],edge['source_id']),(edge['target_type'],edge['target_id'])]
            if edge['id'] not in current or any(identity in (selected if kind=='proposal' else dead) for kind,identity in endpoints):
                relationships.append(edge['id'])
        # Never conflate the versioned proposal protocol with this legacy cleanup.
        if selected and c.execute("SELECT 1 FROM sqlite_master WHERE name='proposal_current'").fetchone():
            if any(r[0] in selected for r in c.execute('SELECT id FROM proposal_current')):
                raise ValueError('legacy deletion overlaps live versioned proposal records')
    return dict(source_digest=digest(source),proposals=selected,knowledge=dead,relationships=relationships,
                generated_at=datetime.now(timezone.utc).isoformat())


def apply(repo, reviewed):
    # A fresh plan checks both endpoints; no age-only or "not retrieved" inference is added here.
    fresh=plan(repo)
    for field in ('source_digest','proposals','knowledge','relationships'):
        if fresh[field]!=reviewed[field]:
            raise ValueError('cleanup input changed; generate a new plan')
    changes={}
    with repo._connect() as c:
        c.execute('BEGIN IMMEDIATE')
        before=snapshot(c)
        if digest(before)!=reviewed['source_digest']:
            raise ValueError('cleanup input changed before transaction')
        sources_before=c.execute('SELECT COUNT(*) FROM source_events').fetchone()[0] if c.execute("SELECT 1 FROM sqlite_master WHERE name='source_events'").fetchone() else 0
        c.execute('CREATE TEMP TABLE purge_proposals(id TEXT PRIMARY KEY)')
        c.execute('CREATE TEMP TABLE purge_knowledge(id TEXT PRIMARY KEY)')
        c.execute('CREATE TEMP TABLE purge_relations(id TEXT PRIMARY KEY)')
        for table,values in [('purge_proposals',reviewed['proposals']),('purge_knowledge',reviewed['knowledge']),('purge_relations',reviewed['relationships'])]:
            c.executemany(f'INSERT INTO {table} VALUES (?)',[(key,) for key in values])
        now=datetime.now(timezone.utc).isoformat()
        for kind,values in [('proposal',reviewed['proposals']),('knowledge',reviewed['knowledge'])]:
            c.executemany('INSERT OR IGNORE INTO brain_deleted_entities VALUES (?,?,?,?)',[(kind,key,reason,now) for key,reason in values.items()])
        clauses={
          'editorial_relationship_retirements':'relation_id IN (SELECT id FROM purge_relations)',
          'editorial_relationships':'id IN (SELECT id FROM purge_relations)',
          'proposal_knowledge_links':'proposal_id IN (SELECT id FROM purge_proposals) OR knowledge_id IN (SELECT id FROM purge_knowledge)',
          'proposal_knowledge_retirements':'proposal_id IN (SELECT id FROM purge_proposals)',
          'observations':'proposal_id IN (SELECT id FROM purge_proposals)',
          'thought_chains':'node_id IN (SELECT id FROM purge_knowledge)',
          'knowledge_nodes_fts':'id IN (SELECT id FROM purge_knowledge)',
          'memory_edges':'from_id IN (SELECT id FROM purge_proposals UNION SELECT id FROM purge_knowledge) OR to_id IN (SELECT id FROM purge_proposals UNION SELECT id FROM purge_knowledge)',
          'proposals':'proposal_id IN (SELECT id FROM purge_proposals)',
          'knowledge_nodes':'id IN (SELECT id FROM purge_knowledge)',
        }
        for table in ('entity_embeddings','entity_embeddings_v2','brain_environment_scopes','brain_environment_origins','brain_machine_classifications','editorial_reviews','editorial_topic_members'):
            clauses[table]="(entity_type='proposal' AND entity_id IN (SELECT id FROM purge_proposals)) OR (entity_type='knowledge' AND entity_id IN (SELECT id FROM purge_knowledge))"
        # Children and indices first; the main rows are always last.
        for table,where in sorted(clauses.items(),key=lambda item:item[0] in {'proposals','knowledge_nodes'}):
            if c.execute("SELECT 1 FROM sqlite_master WHERE name=?",(table,)).fetchone():
                changes[table]=c.execute(f'DELETE FROM {table} WHERE {where}').rowcount
        after=snapshot(c)
        expected_proposals=[r for r in before['proposals'] if r['proposal_id'] not in reviewed['proposals']]
        expected_nodes=[r for r in before['knowledge_nodes'] if r['id'] not in reviewed['knowledge']]
        if after['proposals']!=expected_proposals or after['knowledge_nodes']!=expected_nodes:
            raise ValueError('surviving content changed')
        if before.get('academic_steps')!=after.get('academic_steps'):
            raise ValueError('project causal records changed')
        sources_after=c.execute('SELECT COUNT(*) FROM source_events').fetchone()[0] if c.execute("SELECT 1 FROM sqlite_master WHERE name='source_events'").fetchone() else 0
        if sources_after!=sources_before:
            raise ValueError('source sessions changed')
        if c.execute('PRAGMA foreign_key_check').fetchall() or c.execute('PRAGMA quick_check').fetchone()[0]!='ok':
            raise ValueError('integrity check failed')
    return dict(deleted=changes,remaining_proposals=len(after['proposals']),remaining_knowledge=len(after['knowledge_nodes']),
                surviving_content_unchanged=True,source_sessions_unchanged=True,academic_steps_unchanged=True,integrity='ok',applied_at=now)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--db',required=True,type=Path)
    p.add_argument('--output',required=True,type=Path)
    p.add_argument('--plan',type=Path)
    p.add_argument('--apply',action='store_true')
    args=p.parse_args()
    repo=HermesRepository(args.db)
    if args.apply:
        if not args.plan:p.error('--apply requires --plan')
        result=apply(repo,json.loads(args.plan.read_text()))
    else:
        result=plan(repo)
    args.output.write_text(encode(result)+'\n')
    summary=result if args.apply else dict(proposals=len(result['proposals']),knowledge=len(result['knowledge']),relationships=len(result['relationships']))
    print(encode(summary))

if __name__=='__main__':main()
