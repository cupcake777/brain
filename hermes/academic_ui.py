"""Owner pages for projects, session history and stored locations."""
from collections import Counter
from urllib.parse import quote, urlencode

from .workspace import e, shell


WORKBENCH_CSS = '<link rel="stylesheet" href="/workspace-assets/academic.css">'
STEP_FIELDS = (
    ('input_text', '用了什么'),
    ('operation_text', '怎么做的'),
    ('output_text', '得到什么'),
)


def _link(key):
    return '/academic/projects/' + quote(key, safe='')


def _source_link(key, identity, version):
    return f'{_link(key)}/evidence/{quote(identity, safe="")}/{version}'


def _project_card(project, *, shared_name=False):
    key = e(project['key'])
    counts = (
        (project['session_count'], '会话'),
        (project['draft_count'], '草稿'),
        (project['step_count'], '已整理'),
    )
    metrics = ''.join(
        f'<div class="{"has-items" if count else ""}"><dt>{label}</dt><dd>{count}</dd></div>'
        for count, label in counts
    )
    href = _link(project['key'])
    if project['draft_count']:
        action = '继续整理'
        draft = next(step for step in project['steps'] if step['state'] == 'draft')
        draft_id = quote(draft['id'], safe='')
        href += f'?edit={draft_id}#step-{draft_id}'
    elif project['step_count']:
        action = '打开项目'
    else:
        action = '开始整理'
        href += '?write=1'
    context = f'<p class="dim">{e(project["machine_id"])} · {e(project["workspace"])}</p>' if shared_name else ''
    return f'''<article class="project">
      <h2 id="project-name-{key}">{e(project['name'])}</h2>{context}
      <dl class="project-counts">{metrics}</dl>
      <a class="project-action" href="{href}" aria-labelledby="project-action-{key} project-name-{key}">
        <span id="project-action-{key}">{action}</span><span aria-hidden="true">→</span>
      </a>
    </article>'''


def index_page(data, *, machine='', query=''):
    search = query.strip().casefold()
    selected = [
        project for project in data['projects']
        if (not machine or project['machine_id'] == machine)
        and search in f"{project['name']} {project['root']}".casefold()
    ]
    names = Counter(project['name'] for project in selected)
    projects = ''.join(_project_card(project, shared_name=names[project['name']] > 1) for project in selected)
    filtered = bool(machine or search)
    reset = '<a class="text-link" href="/projects">清除筛选</a>' if filtered else ''
    empty = '没有找到这个项目。' if filtered else '你的项目会显示在这里。'
    show_guide = not filtered and not any(project['steps'] for project in data['projects'])
    guide = ''
    if show_guide:
        skip = '<a class="text-link" href="#my-projects">选项目</a>' if selected else ''
        guide = f'''<section class="quick-start" aria-labelledby="quick-start-title">
          <div><h2 id="quick-start-title">从记一件小事开始</h2><p>想一件你刚做过的事，给它起个名字。</p></div>
          <div class="quick-start-actions"><a class="academic-primary" href="/start">试着记一步</a>{skip}</div>
        </section>'''
    search_form = ''
    if data['projects'] or filtered:
        search_form = f'''<form action="/projects" class="academic-search" role="search">
          <input type="hidden" name="machine" value="{e(machine)}">
          <input type="search" name="q" value="{e(query)}" aria-label="搜索项目" placeholder="搜索项目">
          <button class="btn" type="submit">搜索</button>{reset}
        </form>'''
    practice_link = '' if show_guide else '<a href="/start">试着记一步</a>'
    body = f'''{WORKBENCH_CSS}<div class="academic" id="academic-workbench">
      <header class="academic-index-header">
        <div><h1>项目</h1>{f'<p class="dim">{e(machine)}</p>' if machine else ''}</div>
        <nav class="academic-resources" aria-label="资源">
          {practice_link}<a href="/locations">数据与脚本</a><a href="/gallery">图表模板</a><a href="/literature">查文献</a>
        </nav>
      </header>
      {guide}{search_form}
      <div class="projects" id="my-projects" tabindex="-1">{projects or f'<p class="empty">{empty}</p>'}</div>
      <div class="academic-footer-link">
        <a class="text-link" href="/projects?view=all">全部活动 <span aria-hidden="true">→</span></a>
      </div>
    </div>'''
    return shell('项目', body, active='projects')


def _location_card(item):
    sources = []
    for source in item['sources']:
        if source['kind'] == 'owner':
            continue
        if source['kind'] == 'step':
            target = f'{_link(source["project_key"])}#step-{quote(source["id"], safe="")}'
        else:
            section = 'proposals' if source['kind'] == 'proposal' else 'knowledge'
            target = f'/{section}/{quote(source["id"], safe="")}'
        sources.append(f'<li><a class="text-link" href="{e(target)}">{e(source["title"])}</a></li>')
    source_list = f'<ul>{"".join(sources)}</ul>' if sources else ''
    status = '已登记' if item['status'] == 'owner_reported' else '曾提及'
    return f'''<article class="location">
      <div class="location-head"><strong>{e(item['host'])}</strong><span class="dim">{status} · 未核对</span></div>
      <code>{e(item['path'])}</code>
      <details><summary>用途与来源</summary><p class="preserve">{e(item['purpose'])}</p>{source_list}</details>
    </article>'''


def locations_page(items, *, query=''):
    terms = query.casefold().split()
    selected = [
        item for item in items
        if all(term in f"{item['host']} {item['path']} {item['purpose']}".casefold() for term in terms)
    ]
    locations = ''.join(_location_card(item) for item in selected)
    empty = '没有匹配的位置。' if terms else '尚未登记位置。'
    body = f'''{WORKBENCH_CSS}<div class="academic">
      <a class="text-link" href="/projects">← 项目</a>
      <h1>数据与脚本位置</h1>
      <form class="academic-search" action="/locations" role="search">
        <input type="search" name="q" value="{e(query)}" aria-label="搜索数据与脚本" placeholder="文件名、机器或路径">
        <button class="btn" type="submit">搜索</button>
      </form>
      <div class="locations">{locations or f'<p class="empty">{empty}</p>'}</div>
    </div>'''
    return shell('数据与脚本位置', body, active='projects')


def _editor(key, step=None, *, focus_title=False):
    step = step or {}
    fields = ''.join(
        f'<label>{label}<textarea name="{field}" rows="2" maxlength="4000">{e(step.get(field))}</textarea></label>'
        for field, label in STEP_FIELDS
    )
    details_fields = [field for field, _ in STEP_FIELDS] + ['version_note', 'note']
    extras_open = 'open' if any(step.get(field) for field in details_fields) else ''
    return f'''<form method="post" action="{_link(key)}/steps" class="edit">
      <input type="hidden" name="replaces" value="{e(step.get('id'))}">
      <label>标题<input name="title" value="{e(step.get('title'))}" placeholder="例如整理实验数据" maxlength="160" required {'autofocus' if focus_title else ''}></label>
      <details class="editor-extras" {extras_open}>
        <summary>补充细节（选填）</summary>
        {fields}
        <label>文件或脚本版本<textarea name="version_note" rows="2" maxlength="4000">{e(step.get('version_note'))}</textarea></label>
        <label>备注<textarea name="note" rows="2" maxlength="4000">{e(step.get('note'))}</textarea></label>
      </details>
      <div class="editor-actions">
        <button class="academic-primary" type="submit" name="state" value="auto">保存</button>
        <span class="dim">只写标题也能保存。</span>
      </div>
    </form>'''


def _step_card(key, step, *, unsaved=None, editing=False):
    flow = ''.join(
        f'<div><dt>{label}</dt><dd class="preserve">{e(step[field]) or "—"}</dd></div>'
        for field, label in STEP_FIELDS
    )
    links = ''.join(
        f'<li><a class="text-link" href="{_source_link(key, ref["id"], ref["version"])}">会话原文 · 版本 {ref["version"]}</a></li>'
        for ref in step['source_refs']
    )
    source_list = f'<ul>{links}</ul>' if links else ''
    version = f'<p class="preserve">文件版本：{e(step["version_note"])}</p>' if step['version_note'] else ''
    note = f'<p class="preserve">{e(step["note"])}</p>' if step['note'] else ''
    metadata = ''
    if version or note or source_list:
        metadata = f'<details><summary>来源与备注</summary>{version}{note}{source_list}</details>'
    badge = '<span class="draft-label">草稿</span>' if step['state'] == 'draft' else ''
    return f'''<article class="step" id="step-{e(step['id'])}">
      <header class="step-header"><h3>{e(step['title'])}</h3>{badge}</header>
      <dl class="step-flow">{flow}</dl>
      {metadata}
      <details {'open' if unsaved or editing else ''}><summary>编辑步骤</summary>{_editor(key, unsaved or step)}</details>
    </article>'''


def _timeline(project):
    groups = {}
    sessions = set()
    for event in project['recent']:
        identity = (event['host_hash'], event['session_id'] or event['id'], event['kind'])
        if identity in sessions:
            continue
        sessions.add(identity)
        day = event['occurred_at'][:10]
        kind = '会话总结' if event['kind'] == 'summary' else '任务目标'
        title = e(event['summary'][:100]) or kind
        text = e(event['text'])
        source = _source_link(project['key'], event['id'], event['version'])
        groups.setdefault(day, []).append(f'''<details class="session">
          <summary>{title}</summary>
          <p class="dim">{kind}</p><p class="preserve">{text}</p>
          <a class="text-link" href="{source}">查看原文 <span aria-hidden="true">→</span></a>
        </details>''')
    if not groups:
        return '<p class="empty">最近 7 天暂无会话摘要。</p>'
    days = ''.join(
        f'<li><time datetime="{e(day)}">{e(day[5:])}</time>{"".join(records)}</li>'
        for day, records in groups.items()
    )
    return f'<ol class="academic-timeline">{days}</ol>'


def _project_history(project):
    paths = ''.join(f'<li><code>{e(path)}</code></li>' for path in project['paths'])
    history = ''.join(
        f'<li><a class="text-link" href="/proposals/{quote(item["id"], safe="")}">{e(item["title"])}</a></li>'
        for item in project['historical']
    )
    parts = [f'<p class="dim">{e(project["machine_id"])}</p><code>{e(project["root"])}</code>']
    if paths:
        parts.append(f'<h3>会话目录</h3><ul>{paths}</ul>')
    if history:
        parts.append(f'<h3>曾提及此项目的提案</h3><ul>{history}</ul>')
    return f'<details class="project-history"><summary>项目位置与历史</summary>{"".join(parts)}</details>'


def project_page(project, *, message='', unsaved=None, write=False, edit=''):
    unsaved_id = (unsaved or {}).get('id')
    steps = ''.join(
        _step_card(project['key'], step, unsaved=unsaved if unsaved_id == step['id'] else None, editing=edit == step['id'])
        for step in project['steps']
    )
    new_step = unsaved if not unsaved_id else None
    machine_url = '/projects?' + urlencode({'machine': project['machine_id']})
    notice = f'<p class="notice" role="status">{e(message)}</p>' if message else ''
    body = f'''{WORKBENCH_CSS}<div class="academic">
      <a class="text-link" href="{e(machine_url)}">← 项目</a>
      <header class="academic-project-header"><h1>{e(project['name'])}</h1></header>
      {notice}
      <div class="academic-columns">
        <section aria-labelledby="project-steps-title">
          <div class="section-title"><h2 id="project-steps-title">步骤</h2></div>
          <details class="new-step" id="new-step" {'open' if write or new_step else ''}>
            <summary class="academic-primary"><span aria-hidden="true">＋</span> 记一步</summary>{_editor(project['key'], new_step, focus_title=write)}
          </details>
          {steps or '<p class="empty">还没有记录的步骤。</p>'}
        </section>
        <aside class="recent-sessions" aria-labelledby="recent-title">
          <div class="section-title"><h2 id="recent-title">最近会话</h2><span class="dim">7 天</span></div>
          {_timeline(project)}
        </aside>
      </div>
      {_project_history(project)}
    </div>'''
    return shell(project['name'], body, active='projects')


def practice_page():
    example = ''.join(
        f'<div><dt>{label}</dt><dd>{value}</dd></div>'
        for (_, label), value in zip(STEP_FIELDS, ('一杯水', '给绿萝浇水', '土湿了'))
    )
    body = f'''{WORKBENCH_CSS}<div class="academic practice" id="practice">
      <a class="text-link" href="/projects">← 项目</a>
      <h1>试着记一步</h1>
      <p class="dim">练习内容只在这页显示。</p>
      <form id="practice-form" class="edit" hidden>
        <label for="practice-title">你刚做了什么？</label>
        <input id="practice-title" maxlength="160" required autocomplete="off" placeholder="例如给绿萝浇水">
        <div class="editor-actions">
          <button class="academic-primary" type="submit">看看记下来的样子</button>
          <button class="btn" type="button" id="practice-use-example">用这个例子</button>
        </div>
      </form>
      <div id="practice-result" hidden>
        <p class="notice" role="status">记下来了。</p>
        <article class="step"><h2 id="practice-preview-title" tabindex="-1"></h2>
          <dl class="step-flow" id="practice-example" hidden>{example}</dl>
        </article>
        <div class="editor-actions">
          <a class="academic-primary" href="/projects#my-projects">去项目列表</a>
          <button class="btn" type="button" id="practice-restart">再试一次</button>
        </div>
      </div>
      <noscript><article class="step"><h2>给绿萝浇水</h2><dl class="step-flow">{example}</dl></article>
        <a class="academic-primary" href="/projects#my-projects">去项目列表</a></noscript>
    </div><script src="/workspace-assets/practice.js" defer></script>'''
    return shell('试着记一步', body, active='projects')


def evidence_page(project, event):
    timestamp = event['occurred_at']
    command = f'<pre>{e(event["command"])}</pre>' if event['command'] else ''
    body = f'''{WORKBENCH_CSS}<div class="academic">
      <a class="text-link" href="{_link(project['key'])}">← {e(project['name'])}</a>
      <h1>会话原文</h1>
      <p class="dim"><time datetime="{e(timestamp)}">{e(timestamp[:10])}</time> · 版本 {event['version']}</p>
      <article class="source-record"><p class="preserve">{e(event['text'] or event['summary'])}</p>{command}</article>
      <details class="project-history"><summary>记录详情</summary>
        <p class="dim">来源：{e(event['agent'])} · {e(timestamp)}</p><code>{e(event['cwd'])}</code>
        <p class="dim">会话：{e(event['session_id'])} · 记录：{e(event['id'])}</p>
      </details>
    </div>'''
    return shell('会话原文', body, active='projects')


def literature_page():
    body = f'''{WORKBENCH_CSS}<div class="academic" id="literature-main">
      <a class="text-link" href="/projects">← 项目</a>
      <h1>查文献</h1>
      <form class="academic-search" id="literature-search" role="search" method="post" action="/api/v1/brain/sources/retrieve">
        <input type="search" name="query" required maxlength="1000" autocomplete="off" aria-label="文献关键词" placeholder="主题、关键词或文章标题">
        <button class="btn" type="submit">搜索</button>
      </form>
      <p class="dim">关键词会发送到 Dify 文献库。</p>
      <p id="literature-status" role="status"></p>
      <div id="literature-results" class="literature-results"></div>
    </div><script src="/workspace-assets/literature.js" defer></script>'''
    return shell('查文献', body, active='literature')
