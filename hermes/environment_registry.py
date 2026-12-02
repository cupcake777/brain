"""Owner-confirmed machine identities and historical record classifications.

Registration does not prove capture is connected. Mentions do not establish
submission provenance or grant applicability.
"""
from __future__ import annotations
import json
import re
from datetime import datetime, timezone

SCHEMA = """
CREATE TABLE IF NOT EXISTS brain_machine_registry (
 machine_id TEXT PRIMARY KEY, display_name TEXT NOT NULL,
 kind TEXT NOT NULL CHECK(kind IN ('hpc','server','vps')), purpose TEXT NOT NULL,
 user_root TEXT NOT NULL, aliases TEXT NOT NULL DEFAULT '[]',
 evidence TEXT NOT NULL, registered_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS brain_machine_classifications (
 entity_type TEXT NOT NULL CHECK(entity_type IN ('proposal','knowledge')),
 entity_id TEXT NOT NULL, machine_id TEXT NOT NULL,
 basis TEXT NOT NULL, evidence TEXT NOT NULL, classified_at TEXT NOT NULL,
 PRIMARY KEY(entity_type,entity_id,machine_id));
"""


def migrate_machine_kinds(connection):
    """Extend the legacy catalog to independent servers, preserving its rows."""
    row = connection.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='brain_machine_registry'").fetchone()
    if not row or "'server'" in row[0]:
        return False
    schema = SCHEMA.split('CREATE TABLE IF NOT EXISTS brain_machine_classifications', 1)[0]
    schema = schema.replace('IF NOT EXISTS brain_machine_registry', 'brain_machine_registry_expanded')
    dependent = [r[0] for r in connection.execute(
        "SELECT sql FROM sqlite_master WHERE tbl_name='brain_machine_registry' AND type IN ('index','trigger') AND sql IS NOT NULL")]
    connection.execute('SAVEPOINT expand_machine_kinds')
    try:
        connection.execute(schema)
        connection.execute('INSERT INTO brain_machine_registry_expanded SELECT * FROM brain_machine_registry')
        connection.execute('DROP TABLE brain_machine_registry')
        connection.execute('ALTER TABLE brain_machine_registry_expanded RENAME TO brain_machine_registry')
        for sql in dependent:
            connection.execute(sql)
        connection.execute('RELEASE expand_machine_kinds')
    except Exception:
        connection.execute('ROLLBACK TO expand_machine_kinds')
        connection.execute('RELEASE expand_machine_kinds')
        raise
    return True


def profiles(connection):
    if not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='brain_machine_registry'").fetchone():
        return []
    result = []
    for row in connection.execute('SELECT * FROM brain_machine_registry ORDER BY kind,machine_id'):
        item = dict(row)
        item['aliases'] = json.loads(item['aliases'])
        result.append(item)
    return result


def validate_profiles(items):
    from .environment_scope import context
    if not isinstance(items, list) or not items:
        raise ValueError('a nonempty machine catalog is required')
    result, identities = [], {}
    for raw in items:
        if not isinstance(raw, dict):
            raise ValueError('machine profiles must be objects')
        item = {key: raw.get(key, '') for key in ('machine_id','display_name','kind','purpose','user_root','evidence')}
        if not all(isinstance(value, str) and value.strip() for value in item.values()):
            raise ValueError('machine identity, root, purpose and evidence are required')
        if item['kind'] not in {'hpc', 'server', 'vps'}:
            raise ValueError('invalid machine kind')
        item['machine_id'] = item['machine_id'].strip()
        if any(ord(ch) < 32 for value in item.values() for ch in value):
            raise ValueError('invalid machine metadata')
        item['user_root'] = context({'server_id': item['machine_id'], 'user_root': item['user_root']})['user_root']
        aliases = raw.get('aliases', [])
        if not isinstance(aliases, list) or any(not isinstance(alias, str) or not alias.strip() for alias in aliases):
            raise ValueError('machine aliases must be nonblank strings')
        item['aliases'] = list(dict.fromkeys(alias.strip() for alias in aliases))
        for alias in [item['machine_id'], item['display_name'], *item['aliases']]:
            normalized = alias.casefold()
            if normalized in identities and identities[normalized] != item['machine_id']:
                raise ValueError('ambiguous machine alias')
            identities[normalized] = item['machine_id']
        if any(existing['machine_id'] == item['machine_id'] for existing in result):
            raise ValueError('duplicate machine identity')
        result.append(item)
    return result


def register(connection, items):
    items = validate_profiles(items)
    migrate_machine_kinds(connection)
    existing = {item['machine_id']: item for item in profiles(connection)}
    updated = {item['machine_id'] for item in items}
    validate_profiles([*(item for key,item in existing.items() if key not in updated), *items])
    now = datetime.now(timezone.utc).isoformat()
    for item in items:
        connection.execute('''INSERT INTO brain_machine_registry VALUES (?,?,?,?,?,?,?,?)
          ON CONFLICT(machine_id) DO UPDATE SET display_name=excluded.display_name,
          kind=excluded.kind,purpose=excluded.purpose,user_root=excluded.user_root,
          aliases=excluded.aliases,evidence=excluded.evidence''',
          tuple(item[key] for key in ('machine_id','display_name','kind','purpose','user_root')) +
          (json.dumps(item['aliases'],ensure_ascii=False), item['evidence'], now))


def under(path, root):
    return bool(path and root and (path == root or path.startswith(root.rstrip('/') + '/')))


def path_mentions(text, items):
    return {item['machine_id'] for item in items if item['kind'] in {'hpc', 'server'}
            and re.search(r'(?<![A-Za-z0-9_./-])' + re.escape(item['user_root']) + r'(?=/|[^A-Za-z0-9_.-]|$)', text)}


def alias_mentions(text, items):
    return {item['machine_id'] for item in items
            if any(re.search(r'(?<![A-Za-z0-9_.-])' + re.escape(alias) + r'(?![A-Za-z0-9_.-])', text, re.I)
                   for alias in [item['machine_id'], item['display_name'], *item.get('aliases', [])])}


def resolve_context(connection, value=None):
    from .environment_scope import context
    current = context(value)
    items = profiles(connection)
    if not items or not current['server_id']:
        return current
    named = [item for item in items if current['server_id'].casefold() in
             {alias.casefold() for alias in [item['machine_id'], item['display_name'], *item['aliases']]}]
    roots = [item for item in items if item['kind'] in {'hpc', 'server'} and
             (current['user_root'] == item['user_root'] or under(current['project_root'], item['user_root']))]
    if named:
        current['server_id'] = named[0]['machine_id']
    elif len(roots) == 1 and current['server_id'] != '__unresolved__':
        current['server_id'] = roots[0]['machine_id']
    return current


def classification_inventory(connection):
    items = profiles(connection)
    if not items:
        return {'registered_machines': [], 'unidentified_personal_vps': {'proposals': 0, 'knowledge': 0}}
    counts = {}
    for row in connection.execute('''SELECT c.machine_id,c.entity_type,COUNT(*) count
          FROM brain_machine_classifications c
          LEFT JOIN knowledge_nodes k ON c.entity_type='knowledge' AND k.id=c.entity_id
          LEFT JOIN proposals p ON c.entity_type='proposal' AND p.proposal_id=c.entity_id
          WHERE (c.entity_type='proposal' AND p.proposal_id IS NOT NULL)
             OR (c.entity_type='knowledge' AND k.stage IN ('canonized','verified','refined'))
          GROUP BY c.machine_id,c.entity_type'''):
        counts[(row['machine_id'], row['entity_type'])] = row['count']
    for item in items:
        item['proposal_count'] = counts.get((item['machine_id'], 'proposal'), 0)
        item['knowledge_count'] = counts.get((item['machine_id'], 'knowledge'), 0)
        item['capture_status'] = 'unverified'
    return {'registered_machines': items,
            'unidentified_personal_vps': {'proposals': counts.get(('__personal_vps__','proposal'),0),
                                         'knowledge': counts.get(('__personal_vps__','knowledge'),0)}}
