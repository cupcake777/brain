"""Academic session projects, causal records, and separately discoverable storage locations."""
from __future__ import annotations

import hashlib
import json
import posixpath
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from .environment_registry import profiles, under
from .project_activity import ProjectActivity, describe_event

SCHEMA = """
CREATE TABLE IF NOT EXISTS academic_steps (
 id TEXT PRIMARY KEY, project_key TEXT NOT NULL, replaces TEXT UNIQUE,
 title TEXT NOT NULL, input_text TEXT NOT NULL, operation_text TEXT NOT NULL,
 output_text TEXT NOT NULL, version_note TEXT NOT NULL, note TEXT NOT NULL,
 state TEXT NOT NULL CHECK(state IN ('draft','recorded')),
 source_refs TEXT NOT NULL, recorded_at TEXT NOT NULL, project_context TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_academic_steps_project ON academic_steps(project_key,recorded_at);
"""


def project_key(machine, workspace, root):
    return hashlib.sha256(json.dumps([machine, workspace, root], ensure_ascii=False).encode()).hexdigest()[:24]


def locate(path, machines):
    """Only a captured cwd under a confirmed root establishes live membership."""
    if not isinstance(path, str) or not path.startswith('/'):
        return None
    path = posixpath.normpath(path)
    matches = [m for m in machines if under(path, m['user_root'])]
    if len(matches) != 1:
        return None
    machine = matches[0]
    relative = path[len(machine['user_root']):].strip('/')
    parts = relative.split('/') if relative else []
    if any(part.startswith('.') for part in parts):
        return None  # caches, plugins, and hidden implementation directories
    if parts[:2] == ['project', 'work'] and len(parts) >= 3:
        suffix = '/'.join(parts[:3])
    elif parts:
        suffix = '/'.join(parts[:2])
    else:
        suffix = ''
    root = machine['user_root'] + ('/' + suffix if suffix else '')
    return machine, root, (root.rsplit('/', 1)[-1] if suffix else '用户目录 · 通用经验')


def _date(value):
    try:
        return datetime.fromisoformat(value.replace('Z', '+00:00')).astimezone(timezone.utc)
    except (ValueError, TypeError, AttributeError):
        return datetime.min.replace(tzinfo=timezone.utc)


class AcademicProjects:
    def __init__(self, db_path):
        self.db_path = Path(db_path)

    def initialize(self):
        with sqlite3.connect(self.db_path) as conn:
            conn.executescript(SCHEMA)

    def snapshot(self, *, now=None):
        now = now or datetime.now(timezone.utc)
        cutoff = now - timedelta(days=7)
        base = ProjectActivity(self.db_path)
        with base._db() as conn:
            # The registry may exist before event capture has been connected.
            if conn is None:
                with sqlite3.connect(self.db_path) as registry_conn:
                    registry_conn.row_factory = sqlite3.Row
                    machines = [m for m in profiles(registry_conn) if m['kind'] in {'hpc', 'server'}]
                return {**self._result(machines, {}, now), 'locations': StorageLocations(self.db_path).snapshot()}
            machines = [m for m in profiles(conn) if m['kind'] in {'hpc', 'server'}]
            projects = {}
            predicates = ' OR '.join("instr(capture,?)>0" for _ in machines) or '0'
            rows = conn.execute(base._base(conn) + f'SELECT * FROM current_events WHERE {predicates} ORDER BY julianday(occurred_at) DESC,id DESC',
                                [m['user_root'] for m in machines])
            for row in rows:
                capture = json.loads(row['capture'] or '{}')
                where = locate(capture.get('cwd'), machines)
                if not where:
                    continue
                machine, root, name = where
                workspace = row['principal_workspace']
                key = project_key(machine['machine_id'], workspace, root)
                project = projects.setdefault(key, self._project(key, machine, workspace, root, name))
                project['event_count'] += 1
                project['paths'].add(capture['cwd'])
                session = capture.get('session_id')
                if session:
                    project['sessions'].add((capture.get('host_hash', ''), session))
                occurred = row['occurred_at']
                if _date(occurred) > _date(project['last_seen']):
                    project['last_seen'] = occurred
                if capture.get('kind') in {'request', 'summary'} and len(project['recent']) < 30 and _date(occurred) >= cutoff:
                    event = describe_event(dict(row))
                    event['cwd'] = capture['cwd']
                    project['recent'].append(event)
            # A path mentioned in a proposal is a historical clue, never proof of capture.
            exists = conn.execute("SELECT 1 FROM sqlite_master WHERE name='proposals'").fetchone()
            if exists:
                for row in conn.execute('SELECT proposal_id,summary,suggested_memory,observation,evidence,created_at FROM proposals ORDER BY created_at DESC'):
                    text = '\n'.join(str(row[k] or '') for k in ('summary','suggested_memory','observation'))
                    mentioned = set()
                    for machine in machines:
                        prefix = machine['user_root'] + '/project/work/'
                        pattern = r'(?<![A-Za-z0-9_./-])' + re.escape(prefix) + r'([A-Za-z0-9_-]+)(?=/|[^A-Za-z0-9_.-]|$)'
                        for match in re.finditer(pattern, text):
                            root = prefix + match[1]
                            matching = [p for p in projects.values() if p['machine_id'] == machine['machine_id'] and p['root'] == root and p['workspace'] != '__historical__']
                            for project in matching:
                                if project['key'] in mentioned:
                                    continue
                                mentioned.add(project['key'])
                                project['historical_count'] += 1
                                if len(project['historical']) < 12:
                                    project['historical'].append(dict(id=row['proposal_id'],title=row['summary'],created_at=row['created_at']))
            has_steps = conn.execute("SELECT 1 FROM sqlite_master WHERE name='academic_steps'").fetchone()
            if has_steps:
                for row in conn.execute('SELECT * FROM academic_steps s WHERE NOT EXISTS (SELECT 1 FROM academic_steps n WHERE n.replaces=s.id) ORDER BY recorded_at DESC,id DESC'):
                    if row['project_key'] not in projects:
                        saved = json.loads(row['project_context'])
                        machine = next((m for m in machines if m['machine_id'] == saved['machine_id']), None)
                        if machine and saved['workspace'] != '__historical__' and under(saved['root'], machine['user_root']) and project_key(saved['machine_id'],saved['workspace'],saved['root']) == row['project_key']:
                            projects[row['project_key']] = self._project(row['project_key'],machine,saved['workspace'],saved['root'],saved['name'])
                    if row['project_key'] in projects:
                        step = dict(row)
                        step.pop('project_context')
                        step['source_refs'] = json.loads(step['source_refs'])
                        projects[row['project_key']]['steps'].append(step)
            return {**self._result(machines, projects, now), 'locations': StorageLocations(self.db_path).snapshot()}

    @staticmethod
    def _project(key, machine, workspace, root, name):
        return dict(key=key, machine_id=machine['machine_id'], workspace=workspace, root=root, name=name,
                    event_count=0, sessions=set(), paths=set(), last_seen='', recent=[], historical=[],historical_count=0,steps=[])

    @staticmethod
    def _result(machines, projects, now):
        for p in projects.values():
            p['session_count'] = len(p.pop('sessions'))
            p['paths'] = sorted(p['paths'])
            p['step_count'] = sum(s['state'] == 'recorded' for s in p['steps'])
            p['draft_count'] = sum(s['state'] == 'draft' for s in p['steps'])
        ordered = sorted(projects.values(), key=lambda p: (-bool(p['event_count']), -_date(p['last_seen']).timestamp() if p['last_seen'] else 0,p['name']))
        for machine in machines:
            group = [p for p in ordered if p['machine_id'] == machine['machine_id']]
            machine['projects'] = group
            machine['captured_projects'] = sum(bool(p['event_count']) for p in group)
            machine['historical_projects'] = sum(not p['event_count'] for p in group)
        return dict(machines=machines, projects=ordered, generated_at=now.isoformat(), recent_days=7)

    def project(self, key):
        return next((p for p in self.snapshot()['projects'] if p['key'] == key), None)

    def evidence(self, key, identity, version):
        project = self.project(key)
        if project is None or project['workspace'] == '__historical__':
            return None
        with ProjectActivity(self.db_path)._db() as conn:
            row = conn.execute('SELECT * FROM source_events WHERE id=? AND version=? AND classification=?', (identity, version, 'production')).fetchone()
            if not row:
                return None
            capture = json.loads(row['capture'] or '{}')
            where = locate(capture.get('cwd'), self.snapshot()['machines'])
            if not where or row['principal_workspace'] != project['workspace'] or where[0]['machine_id'] != project['machine_id'] or where[1] != project['root']:
                return None
            data = describe_event(dict(row))
            data['cwd'] = capture['cwd']
            return data

    def save_step(self, key, *, title, input_text, operation_text, output_text, version_note='', note='', state='draft', source_refs=None, replaces=None):
        project = self.project(key)
        if not project:
            raise ValueError('项目不存在')
        values = [title, input_text, operation_text, output_text, version_note, note]
        if any(not isinstance(v, str) or len(v) > 4000 for v in values) or not title.strip() or len(title) > 160:
            raise ValueError('步骤标题必填，正文每项至多 4000 字')
        if state not in {'draft', 'recorded'}:
            raise ValueError('步骤状态有误')
        if state == 'recorded' and not all(v.strip() for v in (input_text,operation_text,output_text,version_note)):
            raise ValueError('长期步骤需要完整的输入、处理、输出和版本定位；缺项可先保存草稿')
        refs = source_refs or []
        if not isinstance(refs, list) or len(refs) > 20:
            raise ValueError('来源数量有误')
        for ref in refs:
            if not isinstance(ref, dict) or set(ref) != {'id','version'} or type(ref['version']) is not int or not self.evidence(key, ref['id'], ref['version']):
                raise ValueError('来源必须是本项目可回溯的会话记录')
        identity = str(uuid4())
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute('BEGIN IMMEDIATE')
            if replaces:
                prior = conn.execute('SELECT * FROM academic_steps WHERE id=? AND project_key=?', (replaces,key)).fetchone()
                if prior is None or conn.execute('SELECT 1 FROM academic_steps WHERE replaces=?',(replaces,)).fetchone():
                    raise ValueError('这条步骤已更新，请刷新后再保存')
                refs = json.loads(prior['source_refs'])  # edits preserve original evidence
            conn.execute('INSERT INTO academic_steps VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
                         (identity,key,replaces,title.strip(),input_text.strip(),operation_text.strip(),output_text.strip(),version_note.strip(),note.strip(),state,json.dumps(refs),datetime.now(timezone.utc).isoformat(),json.dumps({k:project[k] for k in ('machine_id','workspace','root','name')},ensure_ascii=False)))
        return identity


class StorageLocations:
    """Owner location index over retained memory; mentions never establish projects or execution scope.

    Read-only projection: no copied proposal, inferred SSH alias, or claim that a file exists.
    Unlike environment eligibility for executable advice, lookup is independent of current host.
    """
    def __init__(self, db_path):
        self.db_path = Path(db_path)

    def snapshot(self):
        with sqlite3.connect(f'file:{self.db_path}?mode=ro', uri=True) as conn:
            conn.row_factory = sqlite3.Row
            machines = [m for m in profiles(conn) if m['kind'] in {'hpc', 'server'}]
            locations = {}
            for machine in machines:
                path = machine['user_root']
                locations[(machine['machine_id'], path)] = dict(
                    host=machine['machine_id'], path=path, purpose='用户数据与脚本目录',
                    status='owner_reported', checked_at=None,
                    sources=[dict(kind='owner', id=machine['evidence'], title='用户确认的存储位置')])

            def collect(text, source):
                for machine in machines:
                    pattern = r'(?<![A-Za-z0-9_./-])' + re.escape(machine['user_root']) + r'(?=/|[^A-Za-z0-9_.-]|$)[^\s`\'"<>，。；、（）]*'
                    for match in re.finditer(pattern, text):
                        path = match[0].rstrip('.,;:)]}!?')
                        path = re.sub(r':\d+(?::\d+)?$', '', path)
                        if len(path) > 2048 or any(c in path for c in '*?$\\{}[]') or '..' in path.split('/') or any(part in {'.codex','.agents','.cache','.git','.claude'} for part in path.split('/')):
                            continue
                        path = posixpath.normpath(path)
                        if not under(path, machine['user_root']):
                            continue
                        # Keep the literal source context instead of inventing a dataset description.
                        start = max(text.rfind('\n', 0, match.start()), 0)
                        end = text.find('\n', match.end())
                        excerpt = ' '.join(text[start:end if end >= 0 else len(text)].split())
                        if len(excerpt) > 240:
                            excerpt = '…' + ' '.join(text[max(start, match.start()-60):min(len(text), match.end()+100)].split())[:235]
                        key = (machine['machine_id'], path)
                        item = locations.setdefault(key, dict(host=machine['machine_id'], path=path,
                            purpose=excerpt, status='historical_mention', checked_at=None, sources=[]))
                        if source not in item['sources'] and len(item['sources']) < 5:
                            item['sources'].append(source)

            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            retired = {r[0] for r in conn.execute('SELECT proposal_id FROM proposal_knowledge_retirements')} if 'proposal_knowledge_retirements' in tables else set()
            inactive = set(retired)
            if 'proposals' in tables:
                inactive.update(r[0] for r in conn.execute("SELECT proposal_id FROM proposals WHERE state IN ('rejected','superseded')"))
            links = {}
            if 'proposal_knowledge_links' in tables:
                for row in conn.execute('SELECT knowledge_id,proposal_id FROM proposal_knowledge_links'):
                    links.setdefault(row['knowledge_id'], set()).add(row['proposal_id'])
            if 'proposals' in tables:
                # Rejected/superseded memory is not a storage-location source.
                for row in conn.execute("SELECT proposal_id,summary,suggested_memory,observation,evidence FROM proposals WHERE state NOT IN ('rejected','superseded') ORDER BY created_at DESC,proposal_id LIMIT 10000"):
                    if row['proposal_id'] in inactive:
                        continue
                    collect('\n'.join(str(row[k] or '') for k in ('summary','suggested_memory','observation')),
                            dict(kind='proposal', id=row['proposal_id'], title=row['summary'][:160]))
            if 'knowledge_nodes' in tables:
                for row in conn.execute("SELECT id,summary,content FROM knowledge_nodes WHERE stage<>'deprecated' ORDER BY created_at DESC,id LIMIT 10000"):
                    if links.get(row['id']) and links[row['id']].issubset(inactive):
                        continue
                    collect(row['content'], dict(kind='knowledge', id=row['id'], title=row['summary'][:160]))
            if 'academic_steps' in tables:
                for row in conn.execute('SELECT * FROM academic_steps s WHERE NOT EXISTS (SELECT 1 FROM academic_steps n WHERE n.replaces=s.id) ORDER BY recorded_at DESC,id DESC'):
                    refs = json.loads(row['source_refs'])
                    source = dict(kind='step', id=row['id'], project_key=row['project_key'], title=row['title'], source_refs=refs)
                    collect('\n'.join(row[k] for k in ('input_text','operation_text','output_text')), source)
            return sorted(locations.values(), key=lambda item: (item['status'] != 'owner_reported', item['host'], item['path']))

    @staticmethod
    def is_lookup(query):
        return bool(re.search(r'(?:数据|脚本|文件|目录|存储|路径).{0,12}(?:在哪|哪里|何处|位置)|(?:在哪|哪里|何处).{0,12}(?:数据|脚本|文件|目录)|\b(?:locate|location|path)\b|\bwhere\b.*\b(?:data|files?|scripts?|stored|saved)\b', query, re.IGNORECASE))

    def search(self, query, *, limit=3):
        terms = re.findall(r'[a-z0-9_./-]{2,}|[\u4e00-\u9fff]{2,}', query.casefold())
        ignored = {'数据','脚本','目录','位置','哪里','在哪','在哪儿','data','script','scripts','path','where','the','is','on','find','storage'}
        terms = {t for t in terms if t not in ignored}
        if not terms:
            return []
        ranked = []
        for item in self.snapshot():
            address = (item['host'] + ' ' + item['path']).casefold()
            purpose = (item['purpose']+' '+' '.join(source['title'] for source in item['sources'])).casefold()
            score = sum(4 if t in address else 1 if t in purpose else 0 for t in terms)
            if score:
                ranked.append((score, item))
        ranked.sort(key=lambda pair: (-pair[0], pair[1]['path'].count('/'), pair[1]['host'], pair[1]['path']))
        return [{**item, 'sources': item['sources'][:1]} for _, item in ranked[:max(0, min(limit, 20))]]
