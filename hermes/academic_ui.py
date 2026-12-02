"""Session projects and compact, independent data/script location memory."""
from urllib.parse import urlencode
from .workspace import e, shell

STYLE = '''<style>
.academic{max-width:1180px;margin:auto}.academic h1{font-size:30px;letter-spacing:-.8px}.academic .intro{max-width:740px;line-height:1.8;color:var(--muted)}.academic .route{display:flex;gap:12px;flex-wrap:wrap;margin:24px 0;color:var(--muted);font-size:13px}.academic .route strong{color:var(--ink)}.academic .machines{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:16px}.academic .machine,.academic .project,.academic .step,.academic .evidence,.academic .guide{border:1px solid var(--line);border-radius:14px;padding:22px;background:var(--panel);min-width:0}.academic .machine{display:flex;flex-direction:column;gap:12px}.academic .machine h2{margin:0;font-size:22px}.academic code{overflow-wrap:anywhere;white-space:pre-wrap;word-break:break-word;font-size:12px}.academic .machine p{margin:0;color:var(--muted);font-size:13px}.academic .machine>a{margin-top:auto}.academic .section-title{display:flex;justify-content:space-between;gap:15px;align-items:baseline;margin:32px 0 16px}.academic .section-title h2{font-size:19px;margin:0}.academic .projects{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px}.academic .project h3{font-size:18px;margin:0 0 8px}.academic .project .counts{display:flex;flex-wrap:wrap;gap:10px;margin:14px 0;color:var(--muted);font-size:12px}.academic .project p{font-size:13px;color:var(--muted);line-height:1.7}.academic .dim{color:var(--muted);font-size:13px;line-height:1.8}.academic .label{display:inline-block;border:1px solid var(--line);border-radius:20px;padding:3px 10px;font-size:12px;color:var(--muted);margin:0 0 12px}.academic .chain{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:0;margin:18px 0}.academic .chain>div{min-width:0;padding:0 18px;border-left:1px solid var(--line)}.academic .chain>div:first-child{padding-left:0;border-left:0}.academic .chain b{display:block;font-size:12px;color:var(--muted);margin-bottom:8px}.academic .chain p,.academic .preserve{white-space:pre-wrap;overflow-wrap:anywhere;line-height:1.8;font-size:13px;margin:0}.academic .step{margin-bottom:16px}.academic .step h3{margin:0 0 6px;font-size:18px}.academic details{margin:16px 0}.academic summary{cursor:pointer;font-size:13px;line-height:1.8;overflow-wrap:anywhere;word-break:break-word;white-space:normal}.academic .step details>p{margin:12px 0}.academic .edit{display:grid;gap:12px;margin-top:16px}.academic .edit label{display:grid;gap:6px;font-size:13px;min-width:0}.academic textarea,.academic input{box-sizing:border-box;width:100%;border:1px solid var(--line);border-radius:7px;padding:10px;background:var(--panel);color:var(--ink);font:inherit;resize:vertical}.academic .edit button{justify-self:start}.academic .actions{display:flex;gap:14px;flex-wrap:wrap;align-items:center;margin:20px 0}.academic .evidence{margin-top:12px}.academic .evidence summary{font-weight:600}.academic .guide{margin:20px 0;line-height:1.8}.academic .empty{padding:18px;border:1px dashed var(--line);border-radius:10px;color:var(--muted);line-height:1.8;font-size:13px}.academic pre{overflow-wrap:anywhere;white-space:pre-wrap;word-break:break-word}.academic .project> a,.academic .machine>a,.academic .actions a{color:var(--accent)}.academic .machine>a,.academic .project>a{font-weight:600}.academic a:focus-visible,.academic summary:focus-visible{outline:2px solid #627cce;outline-offset:4px}.academic .historical{margin-top:28px}.academic .historical li{margin:10px 0}.academic .notice{padding:12px 16px;border:1px solid var(--line);border-radius:8px;margin:18px 0}
@media(max-width:1000px){.academic .machines{grid-template-columns:1fr}.academic .projects{grid-template-columns:1fr}}
@media(max-width:640px){.academic h1{font-size:25px}.academic .chain{grid-template-columns:1fr;gap:18px}.academic .chain>div{padding:0;border:0}.academic .machine,.academic .project,.academic .step,.academic .evidence{padding:16px}.academic .section-title{align-items:start;flex-direction:column;gap:8px}}
.academic .locations{display:grid;gap:12px}.academic .location{border:1px solid var(--line);border-radius:12px;padding:18px;min-width:0}.academic .location-head{display:flex;justify-content:space-between;gap:10px;flex-wrap:wrap;margin-bottom:8px}.academic .location details{margin-bottom:0}.academic .location li{font-size:13px;overflow-wrap:anywhere;line-height:1.8}.academic .storage-roots{list-style:none;padding:0;display:grid;gap:12px}.academic .storage-roots li{display:grid;gap:4px}.academic .storage-roots strong{font-size:13px}
</style>'''


def _link(key):
    return '/academic/projects/' + key


def _project_card(p):
    status = p['machine_id'] + (' · 会话目录' if p['event_count'] else ' · 已保留链路')
    description = (f'{p["step_count"]} 条长期步骤 · {p["draft_count"]} 条链路草稿' if p['steps'] else '尚未提炼出可长期保留的因果链')
    return f'''<article class="project"><span class="label">{e(status)}</span><h3><a href="{_link(p['key'])}">{e(p['name'])}</a></h3><code>{e(p['root'])}</code><p>{e(description)}</p><div class="counts"><span>{p['session_count']} 个会话</span><span>{p['historical_count']} 条历史提案线索</span><span>{e(p["last_seen"][:10])}</span></div><a href="{_link(p['key'])}">查看链路与依据 →</a></article>'''


def _location_card(item):
    sources = []
    for source in item['sources']:
        if source['kind'] == 'owner':
            sources.append('<li>用户确认的目录</li>')
        else:
            target = ('/proposals/' if source['kind']=='proposal' else '/knowledge/') + source['id']
            if source['kind'] == 'step':
                target = _link(source['project_key']) + '#step-' + source['id']
            sources.append(f'<li><a href="{e(target)}">{e(source["title"])}</a></li>')
    status = '用户提供 · 远端未检查' if item['status']=='owner_reported' else '历史提及 · 远端待检查'
    return f'''<article class="location"><div class="location-head"><strong>{e(item['host'])}</strong><span class="dim">{status}</span></div><code>{e(item['path'])}</code><details><summary>用途与来源</summary><p class="dim preserve">{e(item['purpose'])}</p><ul>{''.join(sources)}</ul></details></article>'''


def locations_page(items, *, query=''):
    terms = query.casefold().split()
    selected = [item for item in items if all(t in (item['host']+' '+item['path']+' '+item['purpose']).casefold() for t in terms)]
    form = f'''<form class="actions" action="/locations" role="search"><label for="location-search">查找位置</label><input id="location-search" type="search" name="q" value="{e(query)}" placeholder="数据、脚本、主机或路径" style="max-width:380px"><button class="btn">查找</button></form>'''
    body = f'''{STYLE}<div class="academic"><a href="/">← 学术工作台</a><h1>数据与脚本位置</h1><p class="intro">记住数据在哪里，需要时到对应主机检查。位置可以跨项目使用；原始提及和已知目录在此保留，文件状态以远端检查为准。</p>{form}<p class="dim">{len(selected)} 个位置 · 展开查看用途和原始来源</p><div class="locations">{''.join(_location_card(item) for item in selected) or '<p class="empty">没有匹配的位置。</p>'}</div></div>'''
    return shell('数据与脚本位置',body,active='projects')


def index_page(data, *, machine='', mode='home', query=''):
    selected = [p for p in data['projects'] if (not machine or p['machine_id'] == machine) and (not query or query.casefold() in (p['name']+' '+p['root']).casefold())]
    heading = '学术项目，从这里开始。' if mode == 'home' else (machine + ' · 会话项目' if machine else '学术项目')
    projects = ''.join(_project_card(p) for p in selected) or '<p class="empty">这里还没有匹配的会话项目。数据或脚本在远端的位置可在下方查看。</p>'
    filter_form = f'''<form action="/projects" class="actions" role="search"><input type="hidden" name="machine" value="{e(machine)}"><label for="academic-search">查找项目</label><input id="academic-search" type="search" name="q" value="{e(query)}" placeholder="项目名称或会话目录" style="max-width:340px"><button class="btn">查找</button>{'<a href="/projects">全部项目</a>' if machine else ''}</form>'''
    roots = ''.join(f'<li><strong>{e(item["host"])}</strong><code>{e(item["path"])}</code></li>' for item in data.get('locations',[]) if item['status']=='owner_reported')
    body = f'''{STYLE}<div class="academic" id="academic-workbench"><h1>{e(heading)}</h1><p class="intro">从项目输出回看输入和处理步骤，长期只保留 In → Op → Out。数据和脚本可以存放在其他服务器，位置单独记住。</p>{filter_form}<section><div class="section-title"><h2>会话项目</h2><span class="dim">按实际会话目录归集，保留已整理的分析链路</span></div><div class="projects">{projects}</div></section><section class="guide" id="storage-memory"><div class="section-title" style="margin:0 0 12px"><h2>数据与脚本位置</h2><a href="/locations">查找全部 {len(data.get('locations',[]))} 个位置 →</a></div><p class="dim">这些主机保存数据或脚本。有无 Codex 会话不影响位置记忆。</p><ul class="storage-roots">{roots or '<li>尚未登记位置。</li>'}</ul></section><details class="guide"><summary>项目记录如何保留</summary><p class="dim">最近七天的会话作为整理依据。长期步骤只记输入、处理、输出和版本定位；缺少关键路径或版本的记录先留作草稿。</p></details><div class="actions"><a href="/projects?view=all">查看全部历史活动</a><a href="/proposals">历史提案</a><a href="/environments">经验的适用范围</a></div></div>'''
    return shell('学术工作台' if mode == 'home' else '学术项目',body,active='home' if mode == 'home' else 'projects')


def _editor(key, step=None):
    s = step or {}
    fields = [('title','步骤名称','例如：从原始计数生成校正矩阵'),('input_text','In · 输入','输入文件或数据集、对应批次'),('operation_text','Op · 处理','脚本或命令，以及影响结果的参数'),('output_text','Out · 输出','下游实际使用的结果文件'),('version_note','版本定位','输入校验和或固定批次；脚本 commit、版本或不可变运行目录'),('note','影响解读的事项','仍会影响结果解释的问题；已解决的排错过程无需搬入')]
    controls = []
    for field,label,placeholder in fields:
        control = f'<input name="{field}" value="{e(s.get(field,""))}" maxlength="160" required>' if field == 'title' else f'<textarea name="{field}" rows="3" maxlength="4000" placeholder="{e(placeholder)}">{e(s.get(field,""))}</textarea>'
        controls.append(f'<label>{label}{control}</label>')
    return f'''<form method="post" action="{_link(key)}/steps" class="edit"><input type="hidden" name="replaces" value="{e(s.get('id',''))}">{''.join(controls)}<div class="actions"><button class="btn" name="state" value="draft">保存草稿</button><button class="btn" name="state" value="recorded">保存为长期步骤</button></div><p class="dim">草稿允许缺项。长期步骤需要填写版本定位；修改会留下旧版和原始来源。</p></form>'''


def project_page(p, *, message='', unsaved=None):
    steps = []
    for s in p['steps']:
        chain = ''.join(f'<div><b>{label}</b><p>{e(s[field]) or "待补充"}</p></div>' for label,field in [('In · 输入','input_text'),('Op · 处理','operation_text'),('Out · 输出','output_text')])
        refs = ''.join(f'<li><a href="{_link(p["key"])}/evidence/{e(r["id"])}/{r["version"]}">原始会话依据 · 版本 {r["version"]}</a></li>' for r in s['source_refs'])
        sources = '<ul>'+refs+'</ul>' if refs else '<p class="dim">人工补记，未关联采集记录。</p>'
        steps.append(f'''<article class="step" id="step-{e(s['id'])}"><span class="label">{'长期步骤' if s['state']=='recorded' else '草稿 · 尚缺版本或输入定位'}</span><h3>{e(s['title'])}</h3><div class="chain">{chain}</div><p class="dim preserve">版本定位：{e(s['version_note']) or '尚未补齐'}</p>{('<p class="dim preserve">'+e(s['note'])+'</p>') if s['note'] else ''}<details><summary>查看原始依据与补充记录</summary>{sources}<p class="dim">整理于 {e(s['recorded_at'][:10])} · 记录内容依据会话整理，结果状态以原始依据为准。</p></details><details><summary>修改这条步骤</summary>{_editor(p['key'],unsaved if unsaved and unsaved.get('id')==s['id'] else s)}</details></article>''')
    recent=[]
    sessions=set()
    for event in p['recent']:
        identity = (event['host_hash'],event['session_id'] or event['id'],event['kind'])
        if identity in sessions:
            continue
        sessions.add(identity)
        recent.append(f'''<details class="evidence"><summary>{e(event['occurred_at'][:10])} · {'会话总结' if event['kind']=='summary' else '任务目标'} · {e(event['summary'][:100])}</summary><p class="preserve">{e(event['text'])}</p><p class="dim">会话目录：<code>{e(event['cwd'])}</code></p><a href="{_link(p['key'])}/evidence/{e(event['id'])}/{event['version']}">查看精确来源 →</a></details>''')
    history = ''.join(f'<li><a href="/proposals/{e(h["id"])}">{e(h["title"])}</a></li>' for h in p['historical'])
    historical = f'<details class="historical"><summary>历史提案线索 · {p["historical_count"]} 条</summary><p class="dim">这里只表示旧记录提到了本项目路径，内容和当前数据是否适用仍需核对。最多展示最近 12 条。</p><ul>{history}</ul></details>' if history else ''
    body = f'''{STYLE}<div class="academic"><div class="actions"><a href="/projects?machine={e(p['machine_id'])}">← 会话项目</a></div><h1>{e(p['name'])}</h1><p><code>{e(p['root'])}</code></p><p class="dim">{e(p['machine_id'])} · {p['session_count']} 个会话 · 最近动态展示七天</p>{('<div class="notice" role="status">'+e(message)+'</div>') if message else ''}<div class="section-title"><h2>In → Op → Out</h2><span class="dim">{p['step_count']} 条长期步骤 · {p['draft_count']} 条草稿</span></div>{''.join(steps) or '<p class="empty">尚未整理出因果链。下方保留会话依据；明确输入、处理和输出后，再提炼为长期步骤。</p>'}<details {'open' if unsaved and not unsaved.get('id') else ''}><summary>补记一条分析步骤</summary>{_editor(p['key'], unsaved if unsaved and not unsaved.get('id') else None)}</details><div class="section-title"><h2>最近七天 · 整理依据</h2><span class="dim">会话总结按需展开；保存步骤后仍可追溯来源</span></div>{''.join(recent) or '<p class="empty">最近七天没有采集到本项目的目标或总结。历史路径线索可在下面查看。</p>'}<details><summary>查看采集到的会话目录</summary>{''.join('<p><code>'+e(path)+'</code></p>' for path in p['paths']) or '<p class="dim">当前采集目录已变更，已整理链路的原始依据仍保留。</p>'}</details>{historical}<p class="dim">七天是页面的动态窗口，原始记录仍保留供排障回溯。</p></div>'''
    return shell(p['name'],body,active='projects')


def evidence_page(project, event):
    body = f'''{STYLE}<div class="academic"><a href="{_link(project['key'])}">← 返回项目链路</a><h1>原始会话依据</h1><p class="dim">{e(event['occurred_at'])} · {e(event['agent'])}</p><p><code>{e(event['cwd'])}</code></p><div class="guide"><p class="preserve">{e(event['text'] or event['summary'])}</p></div>{('<pre>'+e(event['command'])+'</pre>') if event['command'] else ''}<p class="dim">事件 {e(event['id'])} · 固定版本 {event['version']} · 会话 {e(event['session_id'])}</p><p class="dim">这是采集到的原文，部分记录在采集端有长度限制。工具运行状态不代表分析结果已通过验收。</p></div>'''
    return shell('会话依据',body,active='projects')
