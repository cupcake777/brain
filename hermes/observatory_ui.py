"""Project-first Chinese workspace, with server-rendered no-JS reading paths."""
from __future__ import annotations
from urllib.parse import urlencode, quote
from .workspace import e, icon, shell

ASSETS = '<link rel="stylesheet" href="/workspace-assets/observatory.css"><script src="/workspace-assets/observatory.js" defer></script>'


def when(value):
    return f'<time datetime="{e(value)}" data-ob-time>{e(str(value or "尚无时间记录").replace("T", " ")[:19])}</time>'


def empty(title, text):
    return f'<div class="ob-empty"><span>{icon("layers",25)}</span><strong>{e(title)}</strong><p>{e(text)}</p></div>'


def milestones(project):
    return '<ol class="ob-milestones" aria-label="项目记录节点">' + ''.join(
        f'<li class="{"observed" if item["observed"] else ""}"><span aria-hidden="true">{"✓" if item["observed"] else "○"}</span>{e(item["label"])}<small>{"有记录" if item["observed"] else "待确认"}</small></li>'
        for item in project['milestones']) + '</ol>'


def project_card(project):
    p = project
    goal = (p.get('goal') or {}).get('summary') or '尚未采集工作目标；已自动归集操作记录。'
    summary = (p.get('summary') or {}).get('summary') or p.get('latest', {}).get('summary') or '等待下一次工作记录。'
    actors = ''.join(f'<span class="ob-avatar" title="{e(a["name"])}">{e(a["name"][:1].upper())}</span>' for a in p['agents'][:3])
    return f'''<article class="ob-project" data-project-card data-recent="{str(p['recent']).lower()}" data-phase="{e(p['phase'])}" data-search="{e(p['project']+' '+p['workspace']+' '+goal+' '+' '.join(a['name'] for a in p['agents']))}">
      <div class="ob-project-top"><span class="ob-project-icon">{icon('file',20)}</span><span class="ob-tag {e(p['phase_tone'])}" title="{e(p['phase_basis'])}">{e(p['phase'])} · 阶段参考</span></div>
      <a class="ob-project-title" href="/projects/{e(p['key'])}">{e(p['project'])}{icon('arrow',16)}</a>
      <p class="ob-workspace">{e(p['workspace'])} 工作区 · {when(p['last_seen'])}</p>
      <p class="ob-goal">{e(goal)}</p>{milestones(p)}
      <div class="ob-latest"><span>最近进展</span><p>{e(summary)}</p></div>
      <div class="ob-project-bottom"><span class="ob-avatars">{actors}<span>{len(p['agents'])} 个 Agent</span></span><a href="/projects/{e(p['key'])}#project-learning">{p['learning_count']} 条项目经验 {icon('arrow',13)}</a></div>
      {'<p class="ob-project-error">最近采样操作有报错 · 是否阻塞待确认</p>' if p['phase_tone']=='amber' else ''}</article>'''


def agreement_card(item, *, compact=False):
    people = '、'.join(item['agents']) or '尚无明确的任务采用反馈'
    evidence = f'{item["uses"]} 次采用反馈 · {item["verified"]} 条成功任务验收说明 · {item["validated"]} 条用户确认。历史反馈未绑定正文版本。'
    conflict = '有分歧' if item['conflict'] else '共同采用' if len(item['agents']) >= 2 else '已记录'
    return f'''<article class="ob-agreement" data-agreement-card data-agreement-kind="{e(conflict)}"><div class="ob-agreement-head"><span class="ob-tag {e(item['tone'])}">{e(item['stage'])}</span><span>{when(item['updated_at'])}</span></div>
      <a href="{e(item['url'])}" class="ob-agreement-title">{e(item['title'])}{icon('arrow',15)}</a>
      <p class="ob-agreement-desc">{e(item['description'][:320])}</p><div class="ob-agreement-meta"><span>{icon('globe',13)}{e(item['scope'])}</span><span>{e(people)}</span></div>
      <details><summary>查看采用与证据</summary><p>{e(evidence)}</p>{''.join(f'<p>{e(r["agent"])} · {e(r["status"])}：{e(r["verification"] or "未附任务验收说明")}</p>' for r in item['reports'])}<a href="{e(item['url'])}#evolution-history" class="text-link">查看完整来源与反馈 →</a></details></article>'''


def project_overview(project):
    p = project
    goal = (p.get('goal') or {}).get('text') or '尚未采集工作目标正文。后续请求记录会自动出现在这里。'
    summary = (p.get('summary') or {}).get('text') or '尚未收到会话小结；操作记录已自动归集。'
    agreements = ''.join(agreement_card(a, compact=True) for a in p['agreements'][:6]) or empty('尚无可归属的项目经验', '项目产生经验并保留来源关联后，这里会自动更新。')
    actors = ''.join(f'<span class="ob-person">{e(a["name"])}<small>最近活动 {when(a["last_seen"])}</small></span>' for a in p['agents'])
    return f'''<section class="ob-project-overview"><div class="ob-section-heading"><div><p class="ob-kicker">项目进展</p><h2>先看目标、进展和留下的经验</h2></div><span class="ob-tag {e(p['phase_tone'])}">{e(p['phase'])} · 阶段参考</span></div><p class="ob-note">{e(p['phase_basis'])}</p>{milestones(p)}<div class="ob-goal-grid"><article><h3>当前记录的目标</h3><p>{e(goal)}</p>{f'<a class="text-link" href="/projects/{e(p["key"])}?q={e(quote(p["goal"]["id"],safe=""))}#event-{e(p["goal"]["id"])}">查看请求来源 →</a>' if p['goal'] else ''}</article><article><h3>最近会话成果</h3><p>{e(summary)}</p>{f'<a class="text-link" href="/projects/{e(p["key"])}?q={e(quote(p["summary"]["id"],safe=""))}#event-{e(p["summary"]["id"])}">查看小结来源 →</a>' if p['summary'] else ''}</article></div><div class="ob-people">{actors}</div><section id="project-learning"><div class="ob-section-heading"><h2>项目经验与共同认识</h2><span>{p['learning_count']} 条有来源关联的经验</span></div><p class="ob-note">这里按项目来源归集；使用时仍以每条经验记录的适用范围为准。</p><div class="ob-agreement-grid">{agreements}</div></section></section>'''


def fragments(data, *, mode='home', query=''):
    metrics = data['metrics']
    projects = data['projects']
    selected = [p for p in projects if query.casefold() in (p['project']+' '+p['workspace']).casefold()]
    visible = selected
    project_html = ''.join(project_card(p) for p in visible) or empty('项目会在工作开始后自动出现', '正常使用已接入的 Agent，工作目标、操作与会话成果会自动归集，无需手动建卡。')
    project_section = f'''<section id="project-landscape" aria-labelledby="ob-project-heading"><div class="ob-section-heading"><div><p class="ob-kicker">PROJECTS</p><h2 id="ob-project-heading">项目全景</h2></div><a class="text-link" href="/projects">全部 {len(projects)} 个项目 →</a></div><div class="ob-project-filters"><label class="ob-project-search">{icon('search',17)}<input type="search" data-project-search placeholder="搜索项目、目标或 Agent" aria-label="搜索项目"></label><div class="ob-toggle" role="group" aria-label="项目活动筛选"><button type="button" class="active" data-project-filter="all" aria-pressed="true">全部</button><button type="button" data-project-filter="recent" aria-pressed="false">近 7 天有活动</button></div><span class="ob-result-count" data-project-count>{len(visible)} 个项目</span></div><div class="ob-project-grid">{project_html}</div><button class="btn ob-more" type="button" data-ob-more="project" hidden>查看更多项目</button><p class="ob-filter-empty" data-project-empty hidden>当前条件没有匹配项目。可以清空搜索或切换到全部。</p><p class="ob-note">节点表示已采集到的记录，阶段根据最近操作推断；项目验收待确认。</p></section>'''
    if mode == 'projects':
        return project_section
    stats = ''.join(f'<a href="{url}" class="ob-stat"><span>{e(label)}</span><strong>{value}</strong><small>{e(detail)}</small></a>' for label,value,detail,url in [
        ('近期项目',metrics['recent_projects'],'近 7 天有活动 · 共 '+str(metrics['projects'])+' 个','/projects'),
        ('参与 Agent',metrics['agents'],'按活动与任务检索身份汇总','/#agent-learning'),
        ('已整理经验',metrics['memories'],'保留原文、来源和适用范围','/knowledge'),
        ('共同采用',metrics['shared_adoptions'],'至少两个 Agent 身份有任务采用反馈','/#shared-understanding')])
    agent_html = []
    for a in data['agents'][:8]:
        href = '/projects/' + a['project_key'] if a['project_key'] else '/knowledge'
        projects_text = ' · '.join(p['project'] for p in projects if p['key'] in a['projects']) or '仅有学习记录，尚未关联项目活动'
        agent_html.append(f'''<article class="ob-agent"><div class="ob-agent-head"><span class="ob-avatar">{e(a['name'][:1].upper())}</span><div><a href="{e(href)}">{e(a['name'])}</a><small>最近记录 {when(a['last_seen'])}</small></div><span class="ob-agent-dot {'recent' if a['recent'] else ''}" title="近 7 天{'有' if a['recent'] else '未见'}活动"></span></div><p class="ob-agent-projects">{e(projects_text)}</p><dl class="ob-agent-facts"><div><dt>检索</dt><dd>{a['retrievals']}</dd></div><div><dt>采用反馈</dt><dd>{a['adopted']}</dd></div><div><dt>经验提交</dt><dd>{a['proposals']}</dd></div></dl>{f'<p class="ob-note">{a["pending_feedback"]} 个候选尚无反馈</p>' if a['pending_feedback'] else ''}</article>''')
    flow = ''.join(f'<a href="{url}"><span>{e(label)}</span><strong>{value}</strong><small>{e(note)}</small></a>' for label,value,note,url in [
        ('检索经验',metrics['retrievals'],'明确标记为任务的请求','/knowledge'),('返回候选',metrics['candidates'],'候选返回不等于采用','/knowledge'),
        ('记录反馈',metrics['feedback'],'来自 Agent 的使用报告','/#learning-feed'),('采用经验',metrics['adopted'],'成功与否另看验收记录','/#shared-understanding')])
    agreements = ''.join(agreement_card(a) for a in data['agreements']) or empty('这里会逐渐形成共同认识', '整理后的约定会自动出现；使用反馈将补充哪些 Agent 采用过、是否存在分歧。')
    feed = ''.join(f'''<article class="ob-feed-item" data-feed-kind="{e(item['kind'])}"><span class="ob-feed-dot {e(item.get('tone',''))}" aria-hidden="true"></span><div><div class="ob-feed-meta"><strong>{e(item['title'])}</strong>{when(item['at'])}</div><a href="{e(item['url'])}">{e(item['text'])}</a><small>{e(item.get('evidence') or '查看来源记录')}</small></div></article>''' for item in data['feed']) or empty('等待第一条学习动态', '工作目标、会话小结、经验整理和采用反馈会自动汇集到这里。')
    attention = ''.join(f'<a class="ob-attention-item" href="{e(item["url"])}"><span>{icon("inbox",18)}</span><div><strong>{e(item["title"])}</strong><p>{e(item["description"])}</p></div>{icon("arrow",15)}</a>' for item in data['attention'])
    attention = attention or '<div class="ob-all-clear">'+icon('check',19)+'<div><strong>当前没有已记录的冲突或过期比较</strong><p>继续正常工作，新的项目与学习记录会自动出现。</p></div></div>'
    bounded = ' 检索统计采用最近 2,000 条记录。' if data['coverage']['retrievals_bounded'] else ''
    return f'''<div class="ob-stats">{stats}</div>{project_section}
      <section id="agent-learning"><div class="ob-section-heading"><div><p class="ob-kicker">AGENTS & LEARNING</p><h2>谁在积累，经验如何被用起来</h2></div><span>最近活动与学习记录</span></div><div class="ob-learning-flow" aria-label="任务经验使用流程">{flow}</div><p class="ob-note">{e(data['coverage']['feedback'])}{e(bounded)}尚无反馈 {metrics['pending_feedback']} 个候选。历史未分类检索 {metrics['unclassified']} 次。</p><div class="ob-agent-grid">{''.join(agent_html) or empty('等待 Agent 的第一条记录','接入后会自动显示参与项目、最近活动和经验使用情况。')}</div></section>
      <section id="shared-understanding"><div class="ob-section-heading"><div><p class="ob-kicker">SHARED UNDERSTANDING</p><h2>共同认识与项目约定</h2></div><a class="text-link" href="/knowledge">浏览经验库 →</a></div><p class="ob-note">共同采用来自不同 Agent 身份的任务反馈；采用历史、任务验收说明与用户确认分别保留，分歧也会继续显示。</p><div class="ob-toggle ob-agreement-filters" role="group" aria-label="共同认识筛选"><button class="active" type="button" data-agreement-filter="all" aria-pressed="true">全部记录</button><button type="button" data-agreement-filter="共同采用" aria-pressed="false">共同采用</button><button type="button" data-agreement-filter="有分歧" aria-pressed="false">有分歧</button></div><div class="ob-agreement-grid">{agreements}</div><button class="btn ob-more" type="button" data-ob-more="agreement" hidden>查看更多共同认识</button><p data-agreement-empty class="ob-filter-empty" hidden>当前展示范围没有对应记录，可在经验库继续查看。</p></section>
      <div class="ob-bottom-grid"><section id="learning-feed"><div class="ob-section-heading"><div><p class="ob-kicker">RECENT CHANGES</p><h2>最近发生了什么</h2></div><select data-feed-filter aria-label="筛选最近动态"><option value="all">全部动态</option><option value="project">项目进展</option><option value="reflection">经验与反思记录</option><option value="memory">整理入库</option><option value="feedback">使用反馈</option></select></div><div class="ob-feed">{feed}</div><button class="btn ob-more" type="button" data-ob-more="feed" hidden>查看更多动态</button><p data-feed-empty class="ob-filter-empty" hidden>当前展示范围没有对应动态。</p></section><aside><section class="ob-attention"><p class="ob-kicker">YOUR ATTENTION</p><h2>值得留意</h2>{attention}<div class="ob-review-link"><a href="/proposals">{metrics['pending_proposals']} 条提案在整理流程中 →</a><p>日常观察无需逐条审阅；决定入库或同步时可进入整理页。</p></div></section><section class="ob-about"><h3>自动记录，按需追溯</h3><p>项目与学习动态来自已接入 Agent 的工作记录。点击项目或经验，即可查看原始来源。</p><a class="text-link" href="/environments">查看服务器与适用范围 →</a></section></aside></div>'''


def observatory_page(data, *, mode='home', query=''):
    title = '概览' if mode == 'home' else '项目与动态'
    heading = '工作在推进，经验在积累。' if mode == 'home' else '每个项目，都有迹可循。'
    params = urlencode(dict(mode=mode, q=query))
    body = f'''{ASSETS}<div class="ob" id="brain-observatory" data-ob-mode="{e(mode)}" data-ob-refresh="/api/workspace/observatory/view?{e(params)}"><header class="ob-header"><div><p class="ob-kicker">BRAIN · 项目与学习总览</p><h1>{heading}</h1><p>看看项目走到哪一步，Agent 学到了什么，以及哪些认识正在共同采用。</p></div><div class="ob-live"><span class="ob-live-dot"></span><span data-ob-status role="status">自动更新 · {when(data['generated_at'])}</span><button class="btn" type="button" data-ob-refresh-button aria-label="刷新项目与学习状态">{icon('clock',15)}刷新</button></div></header><nav class="ob-jumps" aria-label="总览导航"><a href="#project-landscape">项目全景</a>{'<a href="#agent-learning">Agent 与学习</a><a href="#shared-understanding">共同认识</a><a href="#learning-feed">最近动态</a>' if mode=='home' else ''}<form action="/knowledge" role="search"><input type="search" name="q" aria-label="搜索经验" placeholder="搜索经验…"><button aria-label="提交经验搜索">{icon('search',16)}</button></form></nav><div data-ob-content>{fragments(data,mode=mode,query=query)}</div></div>'''
    return shell(title, body, active='home' if mode == 'home' else 'projects', pending=data['metrics']['pending_proposals'])
