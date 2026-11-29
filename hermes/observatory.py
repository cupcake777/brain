"""Read-only owner projections. Activity is not completion; adoption is not proof."""
from __future__ import annotations
from collections import defaultdict
from datetime import datetime, timedelta, timezone
import json
import re
from threading import RLock
import time
from urllib.parse import quote
from .project_activity import ProjectActivity, describe_event, project_key
from .workspace import description_for, title_for


def parsed(value, fallback):
    try:
        result = json.loads(value or '')
        return result if isinstance(result, type(fallback)) else fallback
    except (ValueError, TypeError):
        return fallback


def date(value):
    try:
        result = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        return result.replace(tzinfo=timezone.utc) if result.tzinfo is None else result
    except (ValueError, TypeError):
        return datetime.min.replace(tzinfo=timezone.utc)


def record_url(kind, identity):
    return ('/review/' if kind == 'proposal' else '/knowledge/') + quote(str(identity), safe='')


class Observatory:
    def __init__(self, repo, relations, *, cache_seconds=15):
        self.repo, self.relations = repo, relations
        self.activity = ProjectActivity(repo.db_path)
        self.cache_seconds, self._expires = cache_seconds, 0
        self._cache, self._lock = None, RLock()

    def snapshot(self):
        with self._lock:
            if self._cache is None or time.monotonic() >= self._expires:
                self._cache = self._build()
                self._expires = time.monotonic() + self.cache_seconds
            return self._cache

    @staticmethod
    def agent(name):
        return dict(name=name, projects=set(), last_seen='', latest='', project_key=None,
                    retrievals=0, feedback=0, adopted=0, proposals=0, pending_feedback=0)

    @staticmethod
    def touch(agent, at):
        if at and date(at) > date(agent['last_seen']):
            agent['last_seen'] = at

    @staticmethod
    def event(identity, kind, title, text, at, url, **extra):
        return dict(id=identity, kind=kind, title=title, text=text, at=at or '', url=url, **extra)

    def _build(self):
        now = datetime.now(timezone.utc)
        projects = self.activity.projects()
        by_key = {p['key']: p for p in projects}
        names, directories, recent = defaultdict(list), defaultdict(set), defaultdict(list)
        agents, feed = {}, []
        for p in projects:
            names[p['project']].append(p['key'])
            p.update(goal=None, summary=None, agents=[], agreements=[], learning_count=0,
                     recent_errors=0, milestones=[], phase='待确认', phase_basis='尚未记录工作目标',
                     phase_tone='quiet', recent=date(p['last_seen']) >= now - timedelta(days=7))
        with self.activity._db() as conn:
            if conn is not None:
                base = self.activity._base(conn)
                rows = conn.execute(base + """, ranked AS (
                    SELECT *,ROW_NUMBER() OVER (PARTITION BY principal_workspace,principal_project,
                        COALESCE(json_extract(capture,'$.kind'),'tool')
                        ORDER BY julianday(occurred_at) DESC,id DESC) AS position FROM current_events)
                    SELECT * FROM ranked WHERE position<=8""").fetchall()
                for row in rows:
                    row = dict(row)
                    key = project_key(row['principal_workspace'], row['principal_project'])
                    recent[key].append(describe_event(row))
                    cwd = str(parsed(row['capture'], {}).get('cwd') or '').rstrip('/')
                    if cwd:
                        directories[cwd].add(key)
                rows = conn.execute(base + """, ranked AS (
                    SELECT *,ROW_NUMBER() OVER (PARTITION BY principal_workspace,principal_project,agent_id
                        ORDER BY julianday(occurred_at) DESC,id DESC) AS position FROM current_events)
                    SELECT * FROM ranked WHERE position=1""").fetchall()
                for row in rows:
                    row = dict(row)
                    key = project_key(row['principal_workspace'], row['principal_project'])
                    ev = describe_event(row)
                    agent = agents.setdefault(ev['agent'], self.agent(ev['agent']))
                    agent['projects'].add(key)
                    if date(ev['occurred_at']) > date(agent['last_seen']):
                        agent.update(last_seen=ev['occurred_at'], latest=ev['summary'], project_key=key)
                    by_key[key]['agents'].append(dict(name=ev['agent'], last_seen=ev['occurred_at']))
        snapshot = self.relations.snapshot()
        entities = snapshot['entities']
        with self.repo._connect() as conn:
            scopes = {(r['entity_type'], r['entity_id']): dict(r) for r in conn.execute('SELECT * FROM brain_environment_scopes')}
            origins = {(r['entity_type'], r['entity_id']): dict(r) for r in conn.execute('SELECT * FROM brain_environment_origins')}
            links = [dict(r) for r in conn.execute('SELECT * FROM proposal_knowledge_links')]
            retrievals = [dict(r) for r in conn.execute('SELECT * FROM knowledge_retrieval_events ORDER BY created_at DESC,id DESC LIMIT 2001')]
            reports = {(r['retrieval_log_id'], r['memory_id']): dict(r) for r in conn.execute('SELECT * FROM outcome_log')}
            empty_requests = [dict(r) for r in conn.execute("SELECT * FROM brain_retrieval_requests WHERE event_id='' ORDER BY created_at DESC LIMIT 2001")]
            chains = [dict(r) for r in conn.execute('SELECT * FROM thought_chains ORDER BY created_at DESC,id DESC LIMIT 12')]
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            lifecycle = [dict(r) for r in conn.execute('''SELECT p.* FROM proposal_revisions p
                JOIN proposal_current c ON c.id=p.id AND c.version=p.version''')] if 'proposal_current' in tables else []

        def attribution(kind, identity, item):
            candidates = set()
            for mapping in (origins, scopes):
                root = str(mapping.get((kind, identity), {}).get('project_root') or '').rstrip('/')
                if root:
                    candidates.update(directories.get(root, set()))
            # Legacy names lack workspace identity; ambiguous names stay unassigned.
            name = str(item.get('project_key') or '')
            if not candidates and kind == 'proposal' and len(names.get(name, [])) == 1:
                candidates.add(names[name][0])
            return next(iter(candidates)) if len(candidates) == 1 else None
        attributed = {key: attribution(*key, item) for key, item in entities.items()}
        knowledge_projects = defaultdict(set)
        for link in links:
            key = attributed.get(('proposal', link['proposal_id']))
            if key:
                knowledge_projects[link['knowledge_id']].add(key)
        for (kind, identity), key in attributed.items():
            if kind == 'knowledge' and key:
                knowledge_projects[identity].add(key)
        adoption = defaultdict(lambda: dict(agents=set(), uses=0, issues=0, verified=0, validated=0, latest='', reports=[]))
        metrics = dict(retrievals=0, candidates=0, feedback=0, adopted=0, proposals=0, memories=0, pending_feedback=0, unclassified=0)
        for request in retrievals[:2000]:
            actor = str(request['agent'] or '未标明 Agent')
            if request.get('traffic_kind') != 'task':
                metrics['unclassified'] += int(request.get('traffic_kind') == 'unknown')
                continue
            agent = agents.setdefault(actor, self.agent(actor))
            metrics['retrievals'] += 1
            agent['retrievals'] += 1
            self.touch(agent, request['created_at'])
            candidates = {v for v in parsed(request['node_ids'], []) if isinstance(v, str)}
            metrics['candidates'] += len(candidates)
            for identity in candidates:
                report = reports.get((request['id'], identity))
                if report is None:
                    metrics['pending_feedback'] += 1
                    agent['pending_feedback'] += 1
                    continue
                metrics['feedback'] += 1
                agent['feedback'] += 1
                self.touch(agent, report['created_at'])
                status = report['helpfulness']
                applied = bool(report['used']) and status in {'applied', 'helpful'}
                issue = status in {'failed', 'contradicted', 'harmful'}
                agg = adoption[identity]
                if applied:
                    agg['agents'].add(actor)
                    agg['uses'] += 1
                    agent['adopted'] += 1
                    metrics['adopted'] += 1
                agg['issues'] += int(issue)
                agg['verified'] += int(applied and bool(report.get('verification_note')) and report.get('task_success') == 'success')
                agg['validated'] += int(applied and report.get('user_validated') == 1)
                if date(report['created_at']) > date(agg['latest']):
                    agg['latest'] = report['created_at']
                agg['reports'].append(dict(agent=actor, status=status, verification=report.get('verification_note') or '', at=report['created_at']))
                item = entities.get(('knowledge', identity))
                if item and (applied or issue):
                    feed.append(self.event('feedback-' + report['id'], 'feedback', actor + (' 采用了经验' if applied else ' 反馈了使用问题'),
                        title_for(item), report['created_at'], record_url('knowledge', identity) + '#evolution-history',
                        agent=actor, evidence=report.get('verification_note') or report.get('notes') or '', tone='amber' if issue else 'green'))
        # Empty requests have no actor label; don't infer one from session IDs.
        metrics['retrievals'] += sum(r['traffic_kind'] == 'task' for r in empty_requests[:2000])
        conflict_keys = set()
        for edge in snapshot['edges']:
            if edge['relation'] == 'conflicts_with':
                conflict_keys.update([(edge['source_type'], edge['source_id']), (edge['target_type'], edge['target_id'])])
        agreements, pending = [], []
        for (kind, identity), item in entities.items():
            if kind == 'proposal':
                if item.get('state') == 'pending':
                    pending.append(item)
                actor = str(item.get('source_agent') or '未标明 Agent')
                agent = agents.get(actor)
                if agent is not None:
                    agent['proposals'] += 1
                    self.touch(agent, item.get('created_at'))
                metrics['proposals'] += 1
                if item.get('state') not in {'rejected', 'superseded'}:
                    feed.append(self.event('proposal-' + identity, 'reflection', actor + ' 提交了一条经验', title_for(item),
                        item.get('created_at'), record_url(kind, identity), agent=actor,
                        project_key=attributed.get((kind, identity)), evidence='原始提案与提交证据'))
                continue
            if item.get('stage') in {'deprecated', 'quarantined', 'draft'}:
                continue
            metrics['memories'] += 1
            agg = adoption[identity]
            conflict = (kind, identity) in conflict_keys or bool(parsed(item.get('contradicts'), [])) or agg['issues'] > 0
            stage = '有分歧待核对' if conflict else '多 Agent 采用' if len(agg['agents']) >= 2 else '有采用反馈' if agg['uses'] else '已整理，待使用验证'
            scope = scopes.get((kind, identity), {})
            scope_text = ' / '.join(str(scope.get(k) or '') for k in ('server_id', 'project_root') if scope.get(k)) or '未限定环境'
            keys = sorted(knowledge_projects[identity])
            agreement = dict(id=identity, title=title_for(item), description=description_for(item), url=record_url(kind, identity),
                stage=stage, tone='amber' if conflict else 'green' if agg['uses'] else 'quiet', conflict=conflict,
                agents=sorted(agg['agents']), uses=agg['uses'], issues=agg['issues'], verified=agg['verified'],
                validated=agg['validated'], scope=scope_text, projects=keys, reports=agg['reports'][:5],
                updated_at=agg['latest'] or item.get('refined_at') or item.get('created_at') or '')
            agreements.append(agreement)
            for key in keys:
                by_key[key]['agreements'].append(agreement)
                by_key[key]['learning_count'] += 1
            feed.append(self.event('knowledge-' + identity, 'memory', '整理了可复用经验', title_for(item),
                item.get('refined_at') or item.get('created_at'), record_url(kind, identity),
                project_key=keys[0] if len(keys) == 1 else None, evidence='知识原文、适用范围与来源'))
        for chain in chains:
            item = entities.get(('knowledge', chain['node_id']))
            if item is not None:
                feed.append(self.event('chain-' + chain['id'], 'reflection',
                    {'refine': '补充了经验', 'merge': '整理了重复经验', 'contradiction_detect': '检查了经验分歧'}.get(chain['action'], '记录了一次学习处理'),
                    title_for(item), chain['created_at'], record_url('knowledge', chain['node_id']) + '#evolution-history', evidence=str(chain.get('reasoning') or '')[:500]))
        for p in projects:
            events = sorted(recent[p['key']], key=lambda ev: date(ev['occurred_at']), reverse=True)
            p['goal'] = next((ev for ev in events if ev['kind'] == 'request'), None)
            p['summary'] = next((ev for ev in events if ev['kind'] == 'summary'), None)
            tools = [ev for ev in events if ev['kind'] == 'tool']
            p['recent_errors'] = sum(ev['status'] in {'failed', 'timeout'} for ev in tools)
            latest = events[0] if events else None
            if latest:
                if not latest['has_context']:
                    p.update(phase='待确认', phase_basis='历史操作尚未采集工作目标与上下文', phase_tone='quiet')
                elif latest['kind'] == 'summary':
                    p.update(phase='待验收', phase_basis='已有 Agent 会话小结，项目验收尚未记录', phase_tone='purple')
                elif latest['kind'] == 'request':
                    p.update(phase='目标梳理', phase_basis='最近记录是一条工作请求', phase_tone='purple')
                elif re.search(r'\b(pytest|unittest|vitest|jest|ctest|cargo test|npm (?:run )?test)\b', latest['command']):
                    p.update(phase='验证中', phase_basis='依据最近的测试操作推断阶段', phase_tone='green')
                else:
                    p.update(phase='实施中', phase_basis='依据已采集的操作推断阶段', phase_tone='purple')
                if latest['status'] in {'failed', 'timeout'} and latest['kind'] == 'tool':
                    p['phase_basis'] += '；最近一次操作报错，是否阻塞待确认'
                    p['phase_tone'] = 'amber'
            p['milestones'] = [dict(label=label, observed=bool(value)) for label, value in
                [('目标', p['goal']), ('执行', tools), ('小结', p['summary']), ('验收', False)]]
            p['agents'].sort(key=lambda a: date(a['last_seen']), reverse=True)
            p['agreements'].sort(key=lambda a: (a['conflict'], a['uses'], date(a['updated_at'])), reverse=True)
            for ev in events:
                if ev['kind'] in {'request', 'summary'}:
                    feed.append(self.event('event-' + ev['id'], 'project', ev['agent'] + (' 记录了工作目标' if ev['kind'] == 'request' else ' 提交了会话小结'),
                        ev['summary'], ev['occurred_at'], '/projects/' + p['key'] + '?q=' + quote(ev['id'], safe='') + '#event-' + ev['id'],
                        agent=ev['agent'], project_key=p['key'], evidence='event:' + ev['id']))
        for item in lifecycle:
            actor = str(item['agent_id'])
            if actor in agents:
                agents[actor]['proposals'] += 1
            metrics['proposals'] += 1
            feed.append(self.event('lifecycle-' + item['id'], 'reflection', actor + ' 更新了一条经验提案',
                item.get('lesson') or '结构化经验提案', item.get('received_at'), '/proposals/' + quote(item['id'], safe=''),
                agent=actor, evidence='新版提案 · ' + item['workflow_state']))
        agent_list = []
        for agent in agents.values():
            agent['projects'] = sorted(agent['projects'])
            agent['recent'] = date(agent['last_seen']) >= now - timedelta(days=7)
            agent_list.append(agent)
        agent_list.sort(key=lambda a: date(a['last_seen']), reverse=True)
        agreements.sort(key=lambda a: (a['conflict'], len(a['agents']) >= 2, a['uses'] > 0, date(a['updated_at'])), reverse=True)
        feed.sort(key=lambda item: date(item['at']), reverse=True)
        attention = []
        if any(a['conflict'] for a in agreements):
            attention.append(dict(title='有经验分歧需要核对', description='查看保留的冲突关系与使用问题。', url='/#shared-understanding', kind='conflict'))
        if snapshot['stale']:
            attention.append(dict(title=str(snapshot['stale']) + ' 条旧比较等待更新', description='原文或适用范围已变化，旧比较已退出当前结论。', url='/proposals', kind='stale'))
        return dict(schema=1, generated_at=now.isoformat(), projects=projects, agents=agent_list,
            agreements=agreements, feed=feed[:60], attention=attention,
            metrics={**metrics, 'projects': len(projects), 'recent_projects': sum(p['recent'] for p in projects),
                'agents': len(agents), 'pending_proposals': len(pending) + sum(p['workflow_state'] in {'draft','ready'} for p in lifecycle),
                'shared_adoptions': sum(len(a['agents']) >= 2 and not a['conflict'] for a in agreements)},
            coverage=dict(retrievals_bounded=len(retrievals) > 2000, empty_requests_bounded=len(empty_requests) > 2000,
                activity='每项目每类最近 8 条记录用于阶段推断；项目和操作总数来自完整记录。',
                feedback='仅展示明确标记为任务的检索反馈；未分类历史单独保留。'),
            semantics='阶段来自操作与小结推断，验收待确认。多 Agent 采用表示调用方反馈，不代表独立验证。')
