"""A small Chinese workspace for browsing experience and understanding reviews."""
from __future__ import annotations

import html
from urllib.parse import quote, urlencode

from .branding import BRAND_MARK, FAVICON_LINKS
from .review_notes import DISPOSITIONS


def e(value: object) -> str:
    return html.escape(str(value if value is not None else ""), quote=True)


def icon(name: str, size: int = 20) -> str:
    paths = {
        "home": '<path d="m3 10 9-7 9 7v10a1 1 0 0 1-1 1h-5v-7H9v7H4a1 1 0 0 1-1-1Z"/>',
        "book": '<path d="M4 19.5A2.5 2.5 0 0 1 6.5 17H20M6.5 3H20v19H6.5A2.5 2.5 0 0 1 4 19.5v-14A2.5 2.5 0 0 1 6.5 3Z"/><path d="M8 7h8M8 11h6"/>',
        "inbox": '<path d="M4 4h16l2 11v5H2v-5L4 4Z"/><path d="M2 15h6l2 3h4l2-3h6"/>',
        "activity": '<path d="M3 3v18h18M6 13l4-5 4 8 6-11"/>',
        "search": '<circle cx="10.5" cy="10.5" r="7"/><path d="m16 16 5 5"/>',
        "arrow": '<path d="M5 12h14m-6-6 6 6-6 6"/>',
        "check": '<path d="m5 12 4 4L19 6"/>',
        "globe": '<circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3a18 18 0 0 1 0 18 18 18 0 0 1 0-18Z"/>',
        "flask": '<path d="M9 3h6M10 3v6l-6 10a1 1 0 0 0 1 2h14a1 1 0 0 0 1-2L14 9V3M8 14h8"/>',
        "code": '<path d="m8 6-6 6 6 6m8-12 6 6-6 6M14 4l-4 16"/>',
        "layers": '<path d="m12 3 10 6-10 6L2 9l10-6Zm-10 12 10 6 10-6M2 12l10 6 10-6"/>',
        "settings": '<circle cx="12" cy="12" r="8"/><circle cx="12" cy="12" r="3"/>',
        "sun": '<circle cx="12" cy="12" r="4"/><path d="M12 2v2m0 16v2M2 12h2m16 0h2M5 5l1 1m12 12 1 1M5 19l1-1M18 6l1-1"/>',
        "menu": '<path d="M4 6h16M4 12h16M4 18h16"/>',
        "clock": '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
        "file": '<path d="M14 2H5v20h14V7l-5-5Zm0 0v6h5M8 12h8M8 16h6"/>',
    }
    return f'<svg width="{size}" height="{size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">{paths.get(name, paths["book"])}</svg>'


CSS = '''
:root{--bg:#f7f8fc;--panel:#fff;--ink:#202334;--muted:#71778a;--line:#e8eaf1;--accent:#7060d9;--tint:#eeebfc;--green:#287f69;--amber:#9c701c;--shadow:0 3px 18px #20233404;color-scheme:light}
:root[data-theme=dark]{--bg:#151721;--panel:#1d202d;--ink:#e9eaf3;--muted:#a0a6bc;--line:#303548;--accent:#b1a4ff;--tint:#302b47;--green:#83ceb6;--amber:#e0bd7e;color-scheme:dark}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.65 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif}a{color:inherit;text-decoration:none}button,input,select,textarea{font:inherit}button,a,input,select{touch-action:manipulation}button,a{ -webkit-tap-highlight-color:transparent}a:focus-visible,button:focus-visible,input:focus-visible,select:focus-visible{outline:3px solid var(--accent);outline-offset:3px}button{cursor:pointer}svg{flex:none;vertical-align:middle}h1,h2,h3,p{margin:0}button{color:inherit}.muted{color:var(--muted)}.skip{position:fixed;top:-70px;left:20px;z-index:50;background:var(--panel);padding:12px}.skip:focus{top:8px}.sidebar{width:230px;position:fixed;inset:0 auto 0 0;background:var(--panel);border-right:1px solid var(--line);padding:28px 16px 20px;display:flex;flex-direction:column;z-index:30}.brand{display:flex;align-items:center;gap:11px;padding:0 13px 28px;font-size:23px;font-weight:750;letter-spacing:-1px}.brand-mark{width:34px;height:34px;flex:none;object-fit:contain;image-rendering:pixelated}.workspace-picker{border:1px solid var(--line);border-radius:9px;padding:12px;display:flex;align-items:center;gap:10px;margin-bottom:26px}.workspace-picker strong{font-size:12px;display:block}.workspace-picker small{display:block;font-size:11px;color:var(--muted)}.nav-label{font-size:10px;letter-spacing:1.5px;padding:0 13px 9px;color:var(--muted)}.nav{display:grid;gap:5px}.nav a,.sidebar-bottom a,.sidebar-bottom button{display:flex;align-items:center;gap:12px;padding:11px 13px;border-radius:8px;min-height:44px}.nav a{font-weight:500}.nav a:hover,.sidebar-bottom a:hover{background:var(--bg)}.nav a.active{color:var(--accent);background:var(--tint);font-weight:650}.nav-count{margin-left:auto;font-size:11px;border-radius:5px;padding:0 6px;background:var(--tint);color:var(--accent)}.sidebar-bottom{margin-top:auto;padding-top:35px;color:var(--muted);font-size:12px}.sidebar-bottom button{width:100%;background:none;border:0;text-align:left}.sidebar-bottom small{display:block;padding:18px 13px 0;font-size:10px}.app{margin-left:230px;min-height:100vh}.topbar{height:70px;background:var(--panel);border-bottom:1px solid var(--line);padding:0 40px;display:flex;align-items:center;justify-content:space-between;font-size:12px}.breadcrumb{display:flex;gap:11px;align-items:center}.breadcrumb span:first-child{color:var(--muted)}.profile-dot img{width:100%;height:100%;object-fit:cover;border-radius:inherit}.form-field{display:grid;gap:8px}.profile-dot{border-radius:50%;width:29px;height:29px;background:var(--tint);color:var(--accent);display:grid;place-items:center;font-size:11px;font-weight:700}.topbar-right{display:flex;align-items:center;gap:13px;color:var(--muted);font-size:11px}.mobile-menu{display:none}.main{max-width:1280px;margin:auto;padding:40px 44px 70px}.eyebrow{font-size:11px;letter-spacing:1px;color:var(--accent);font-weight:650;margin-bottom:9px}.page-head{display:flex;align-items:flex-start;justify-content:space-between;gap:20px;margin-bottom:25px}.page-head h1{font-size:27px;letter-spacing:-.7px;line-height:1.4;font-weight:700}.page-head p{color:var(--muted);margin-top:8px;font-size:13px}.btn{display:inline-flex;align-items:center;justify-content:center;gap:8px;min-height:40px;border:1px solid var(--line);background:var(--panel);border-radius:7px;padding:8px 14px;font-size:12px;white-space:nowrap}.btn.primary{background:var(--accent);color:white;border-color:var(--accent)}.btn:hover{filter:brightness(.97)}.hero{background:var(--panel);border:1px solid var(--line);border-radius:12px;overflow:hidden;padding:30px 32px;margin-bottom:28px;position:relative}.hero:after{content:"";position:absolute;width:220px;height:220px;right:-75px;top:-110px;border:40px solid var(--tint);border-radius:50%;opacity:.65;pointer-events:none}.hero h1{font-size:29px;letter-spacing:-.8px;font-weight:700;margin-bottom:8px}.hero>p{color:var(--muted);font-size:13px}.search{display:flex;align-items:center;border:1px solid var(--line);border-radius:8px;background:var(--panel);min-height:49px;gap:11px;padding:0 13px;color:var(--muted)}.search input{border:0;background:transparent;color:var(--ink);min-width:0;width:100%;outline:0;min-height:46px}.search button{border:0;background:var(--tint);color:var(--accent);border-radius:5px;padding:5px 12px;white-space:nowrap}.hero .search{margin-top:24px;max-width:720px;background:var(--bg);position:relative;z-index:1}.hero-links{display:flex;gap:22px;align-items:center;margin-top:19px;font-size:11px;color:var(--muted);flex-wrap:wrap}.hero-links strong{color:var(--ink);font-weight:650}.section-head{display:flex;align-items:center;justify-content:space-between;gap:16px;margin:28px 0 14px}.section-head h2{font-size:15px;font-weight:650}.text-link{font-size:12px;color:var(--accent);display:inline-flex;align-items:center;gap:5px}.collections{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:15px}.collection{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:20px;transition:border-color .15s,transform .15s;box-shadow:var(--shadow)}.collection:hover{border-color:var(--accent);transform:translateY(-2px)}.collection-icon{width:37px;height:37px;border-radius:10px;display:grid;place-items:center;background:var(--tint);color:var(--accent);margin-bottom:17px}.collection:nth-child(2) .collection-icon{background:#eaf5ef;color:#3c8a6f}.collection:nth-child(3) .collection-icon{background:#fff1df;color:#b98a40}.collection h3{font-size:14px;font-weight:650;margin-bottom:6px}.collection p{font-size:12px;color:var(--muted)}.collection-bottom{display:flex;align-items:center;justify-content:space-between;color:var(--muted);font-size:11px;margin-top:20px}.callout{display:flex;align-items:flex-start;gap:13px;padding:17px 20px;background:var(--tint);border:1px solid color-mix(in srgb,var(--accent) 17%,transparent);border-radius:9px;margin-top:25px;color:var(--accent)}.callout .copy{flex:1;min-width:0}.callout strong{display:block;font-size:13px;font-weight:600}.callout p{font-size:12px;margin-top:3px;opacity:.87}.callout>a{font-size:12px;white-space:nowrap;padding-top:3px}.list{border:1px solid var(--line);border-radius:10px;background:var(--panel);overflow:hidden}.list-head{display:grid;grid-template-columns:minmax(0,1fr) 110px 100px;padding:10px 20px;border-bottom:1px solid var(--line);background:var(--bg);color:var(--muted);font-size:11px}.record{display:grid;grid-template-columns:minmax(0,1fr) 110px 100px;align-items:center;gap:20px;padding:18px 20px;border-bottom:1px solid var(--line)}.record:last-child{border-bottom:0}.record:hover{background:var(--bg)}.record-copy{min-width:0}.record-title{font-size:13px;font-weight:600;display:block;line-height:1.65;overflow-wrap:anywhere}.record-desc{display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;font-size:12px;color:var(--muted);margin-top:4px;line-height:1.7;overflow-wrap:anywhere}.record-meta{display:flex;align-items:center;gap:9px;font-size:11px;color:var(--muted);margin-top:8px;flex-wrap:wrap}.tag{display:inline-flex;align-items:center;gap:5px;padding:3px 7px;font-size:10px;border-radius:5px;background:var(--bg);color:var(--muted);max-width:100%;overflow-wrap:anywhere}.tag.green{background:#eaf5ef;color:#287f69}.tag.purple{background:var(--tint);color:var(--accent)}.tag.amber{background:#fff3de;color:#97701f}.tag.red{background:#fcebee;color:#ae525d}.record-date{font-size:11px;color:var(--muted)}.filters{display:flex;gap:12px;align-items:center;margin-bottom:18px;flex-wrap:wrap}.filters .search{flex:1;min-width:210px}.filters select{background:var(--panel);border:1px solid var(--line);border-radius:7px;min-height:42px;color:var(--ink);padding:7px 11px;max-width:100%;font-size:12px}.pills{display:flex;gap:7px;flex-wrap:wrap;margin-bottom:21px}.pill{padding:6px 13px;border-radius:6px;font-size:12px;color:var(--muted);border:1px solid transparent;min-height:35px}.pill.active{color:var(--accent);background:var(--tint);border-color:color-mix(in srgb,var(--accent) 15%,transparent)}.pill:hover{background:var(--panel)}.empty{padding:50px 25px;text-align:center;color:var(--muted)}.empty strong{display:block;color:var(--ink);font-size:15px;margin-bottom:7px}.queue-summary{display:flex;gap:28px;padding:18px 22px;background:var(--panel);border:1px solid var(--line);border-radius:9px;margin-bottom:23px;flex-wrap:wrap}.queue-summary>div{display:flex;gap:8px;align-items:baseline}.queue-summary strong{font-size:21px;font-weight:650;letter-spacing:-.5px}.queue-summary span{font-size:12px;color:var(--muted)}.queue-row{display:grid;grid-template-columns:minmax(0,1fr) 145px 120px;gap:20px;padding:20px;border-bottom:1px solid var(--line);align-items:center}.queue-row:last-child{border:0}.queue-row:hover{background:var(--bg)}.queue-reviewer{font-size:11px;color:var(--muted)}.queue-reviewer strong{display:block;font-size:12px;color:var(--ink);font-weight:500}.subtle-note{font-size:11px;color:var(--muted);margin:14px 0 22px;line-height:1.8}.detail-grid{display:grid;grid-template-columns:minmax(0,1fr) 260px;gap:24px}.panel{padding:24px;background:var(--panel);border:1px solid var(--line);border-radius:10px;margin-bottom:18px}.panel h2{font-size:14px;margin-bottom:13px}.panel p{font-size:13px;line-height:1.9;overflow-wrap:anywhere}.panel p+p{margin-top:12px}.detail-title{font-size:25px;max-width:850px;line-height:1.55;overflow-wrap:anywhere}.detail-meta{font-size:12px;color:var(--muted);margin:12px 0 25px;display:flex;gap:13px;flex-wrap:wrap}.review-by{display:flex;gap:11px;align-items:center;padding-bottom:16px;border-bottom:1px solid var(--line);margin-bottom:17px}.review-by strong{font-size:12px;display:block}.review-by small{font-size:11px;color:var(--muted)}.review-step{padding:13px 15px;background:var(--bg);border-radius:7px;margin-top:15px}.review-step span{display:block;font-size:11px;color:var(--accent);margin-bottom:5px}.detail-aside h3{font-size:12px;font-weight:600;margin-bottom:9px}.detail-aside dl{font-size:11px;margin:0}.detail-aside dt{color:var(--muted);margin-top:12px}.detail-aside dd{margin:3px 0 0;overflow-wrap:anywhere}.detail-actions{display:grid;gap:9px}.detail-actions p{font-size:11px}.raw{font:12px/1.9 ui-monospace,monospace;white-space:pre-wrap;overflow-wrap:anywhere;margin:15px 0 0;color:var(--muted)}details{background:var(--panel);border:1px solid var(--line);border-radius:9px;margin-bottom:14px;padding:16px 20px}summary{cursor:pointer;font-size:12px;font-weight:550;min-height:24px}summary small{font-weight:400;color:var(--muted);margin-left:7px}.pagination{display:flex;justify-content:space-between;align-items:center;margin-top:18px;font-size:12px;color:var(--muted)}.footer-note{font-size:11px;color:var(--muted);margin-top:28px}.dot{width:6px;height:6px;background:var(--green);border-radius:50%;display:inline-block;margin-right:5px}.mobile-overlay{display:none}.status-message{font-size:12px;color:var(--accent);min-height:24px}.panel-title{display:flex;align-items:center;justify-content:space-between;gap:15px;margin-bottom:15px}.panel-title h2{margin:0}.help-copy{max-width:650px}.help-copy p{color:var(--muted);margin:10px 0;font-size:13px}
@media(min-width:1500px){.main{padding-top:48px}.hero{padding:38px}}
@media(max-width:1000px){.main{padding:30px 25px}.sidebar{width:205px}.app{margin-left:205px}.topbar{padding:0 25px}.detail-grid{grid-template-columns:minmax(0,1fr)}.detail-aside{display:grid;grid-template-columns:1fr 1fr;gap:18px}.record{grid-template-columns:minmax(0,1fr) 95px 76px;gap:12px}.list-head{grid-template-columns:minmax(0,1fr) 95px 76px;gap:12px}.queue-row{grid-template-columns:minmax(0,1fr) 130px}.queue-reviewer{display:none}}
@media(max-width:760px){.sidebar{transform:translateX(-100%);transition:transform .18s;width:230px}.app{margin-left:0}.topbar{height:60px;padding:0 18px}.mobile-menu{display:inline-flex;align-items:center;justify-content:center;background:none;border:0;min-width:40px;min-height:42px;margin-left:-8px}.breadcrumb{gap:7px}.topbar-right>span{display:none}.main{padding:26px 18px 55px}.hero{padding:25px 22px}.hero h1{font-size:25px}.hero:after{display:none}.collections{gap:10px}.collection{padding:15px}.collection p{display:none}.collection h3{font-size:13px}.collection-bottom{margin-top:13px}.page-head h1{font-size:24px}.queue-summary{gap:17px}.queue-summary strong{font-size:18px}.record,.queue-row{padding:16px;gap:10px;grid-template-columns:minmax(0,1fr) 105px}.record-date,.list-head>span:last-child{display:none}.list-head{grid-template-columns:minmax(0,1fr) 105px;padding-inline:16px}.detail-aside{grid-template-columns:1fr}.hero-links{gap:11px}.callout{padding:16px}.callout>a{align-self:center}.callout>svg{display:none}.detail-title{font-size:22px}.panel{padding:20px}.mobile-overlay{position:fixed;inset:0;background:#14152b66;z-index:29}.nav-open .mobile-overlay{display:block}.nav-open .sidebar{transform:translateX(0)}.filters{gap:8px}.filters select{flex:1}.topbar-right{gap:8px}}
@media(prefers-reduced-motion:reduce){*{transition:none!important;scroll-behavior:auto!important}}
'''

CSS += """
.sidebar-bottom a.active{background:var(--tint);color:var(--accent);font-weight:650}.surface-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:20px}.surface-grid>*{min-width:0}.form-stack{display:grid;gap:17px}.form-stack label{display:grid;gap:7px;font-weight:550;font-size:13px}.form-stack input,.form-stack select{width:100%;min-width:0;border:1px solid var(--line);border-radius:8px;padding:11px 12px;background:var(--bg);color:var(--ink)}.form-stack small{color:var(--muted);font-weight:400}.panel h2{margin-bottom:15px}.form-status{font-size:13px;min-height:22px;overflow-wrap:anywhere}.error-text{color:#ba4b55}.topic-group{padding:0;background:var(--panel);border:1px solid var(--line);border-radius:12px;overflow:hidden;margin:0 0 16px}.topic-group>summary{padding:20px;list-style:none;display:flex;align-items:center;gap:14px;cursor:pointer}.topic-group>summary::-webkit-details-marker{display:none}.topic-group>summary:before{content:'›';color:var(--accent);font-size:24px}.topic-group[open]>summary:before{transform:rotate(90deg)}.topic-copy{flex:1;min-width:0}.topic-copy strong{display:block;font-size:15px}.topic-copy p{font-size:12px;color:var(--muted);font-weight:400;margin-top:4px}.topic-counts{display:flex;flex-wrap:wrap;gap:7px}.topic-group .queue-row:last-child{border-bottom:0}.topic-group .queue-row{padding:18px 22px}.topic-group .topic-desc{padding:0 22px 18px;color:var(--muted);font-size:12px}.relationship-list{display:grid;gap:12px}.relationship-card{min-width:0;overflow-wrap:anywhere;border:1px solid var(--line);border-radius:9px;padding:15px;background:var(--bg)}.relationship-card>a{display:block;font-weight:650;margin:9px 0 7px}.relationship-card p{font-size:13px}.relationship-card small{display:block;font-size:11px;color:var(--muted);margin-top:9px}.relationship-card details{padding:0;background:none;border:0;margin:10px 0 0}.relationship-card summary{font-size:12px}.row-relations{display:flex;gap:7px;flex-wrap:wrap;font-size:11px;margin-top:9px;color:var(--accent)}.mini-stats{display:flex;gap:24px;flex-wrap:wrap;padding:19px 22px;background:var(--panel);border:1px solid var(--line);border-radius:10px;margin-bottom:22px}.mini-stats strong{font-size:22px;margin-right:6px}.mini-stats span{font-size:12px;color:var(--muted)}.environment-card{padding:22px}.environment-card .env-id{font-size:11px;color:var(--muted);overflow-wrap:anywhere;margin:6px 0}.environment-card details{margin:14px 0 0;padding:12px;background:var(--bg)}.environment-card ul{list-style:none;padding:0;margin:8px 0}.environment-card li{padding:10px 0;border-bottom:1px solid var(--line)}.environment-card li:last-child{border:0}.environment-card li>a{font-size:13px;font-weight:550}.environment-card li small{display:block;font-size:11px;color:var(--muted);overflow-wrap:anywhere}.environment-search{margin-bottom:24px}.env-origin{margin-top:30px}.settings-note{font-size:12px;color:var(--muted);margin:14px 0}.relation-head{display:flex;align-items:center;gap:10px;flex-wrap:wrap}.filter-select{max-width:280px;border:1px solid var(--line);background:var(--panel);color:var(--ink);padding:10px;border-radius:9px}.pipeline-stats{display:grid;grid-template-columns:repeat(3,1fr);gap:15px;margin-top:16px}.pipeline-stats div{background:var(--bg);border-radius:8px;padding:13px}.pipeline-stats strong{display:block;font-size:22px}.pipeline-stats small{font-size:11px;color:var(--muted)}
@media(max-width:760px){.surface-grid{grid-template-columns:1fr}.topic-group>summary{align-items:flex-start;padding:16px;flex-wrap:wrap;gap:10px}.topic-counts{margin-left:22px;flex-basis:100%}.topic-group .queue-row{padding:16px}.pipeline-stats{grid-template-columns:1fr}.filter-select{max-width:100%;width:100%}.mini-stats{gap:12px}}
"""

CSS += """
.entry-heading{margin-top:20px}.detail-text{white-space:pre-wrap;overflow-wrap:anywhere}
.entry-original{color:var(--ink);margin-top:0}.detail-grid>*{min-width:0}
.detail-aside dd,.history-list a{overflow-wrap:anywhere}
.decision-tools{display:flex;align-items:center;flex-wrap:wrap;gap:8px 14px}
.detail-actions .status-message:empty{display:none}.detail-actions details{margin:0;padding:0;border:0}
.detail-actions summary{width:fit-content;min-height:32px;display:list-item}
#proposal-review,#knowledge-content{scroll-margin-top:16px}
.entry-exploration>.kx-explorer{margin-top:14px}
.history-list .queue-row{grid-template-columns:minmax(0,1fr) auto;align-items:start}
.history-pages{margin-top:18px;flex-wrap:wrap;gap:10px}
@media(max-width:600px){.history-list .queue-row{grid-template-columns:minmax(0,1fr);gap:8px}.history-list .tag{justify-self:start}.entry-exploration{padding:12px}}
"""


JS = '''
(()=>{const badge=document.getElementById('workspace-profile-badge');function apply(profile){if(!badge)return;const name=String(profile.display_name||'Brain');badge.textContent=Array.from(name)[0].toUpperCase();badge.title=name;badge.setAttribute('aria-label','设置：'+name);const avatar=String(profile.avatar_url||'');if(avatar&&(avatar.startsWith('https://')||avatar.startsWith('http://')||avatar.startsWith('/')&&!avatar.startsWith('//'))){const image=document.createElement('img');image.src=avatar;image.alt='';image.referrerPolicy='no-referrer';image.addEventListener('error',()=>{badge.textContent=Array.from(name)[0].toUpperCase()},{once:true});badge.replaceChildren(image)}let saved;try{saved=localStorage.getItem('hermes_theme')}catch(_){}if(!saved&&profile.theme==='modern-dark'){document.documentElement.dataset.theme='dark';document.dispatchEvent(new Event('brain-theme-change'))}}document.addEventListener('brain-profile-change',event=>apply(event.detail));fetch('/api/settings/profile',{credentials:'same-origin'}).then(response=>response.ok?response.json():null).then(profile=>{if(profile)apply(profile)}).catch(()=>{})})();
(()=>{const root=document.documentElement;let saved;try{saved=localStorage.getItem('hermes_theme')}catch(_){}if(saved==='dark'||saved==='modern-dark')root.dataset.theme='dark';document.getElementById('theme-toggle')?.addEventListener('click',()=>{const next=root.dataset.theme==='dark'?'light':'dark';root.dataset.theme=next;try{localStorage.setItem('hermes_theme',next)}catch(_){}document.dispatchEvent(new Event('brain-theme-change'));});const menu=document.getElementById('mobile-menu');const close=()=>{document.body.classList.remove('nav-open');menu?.setAttribute('aria-expanded','false')};menu?.addEventListener('click',()=>{const open=document.body.classList.toggle('nav-open');menu.setAttribute('aria-expanded',String(open))});document.getElementById('nav-overlay')?.addEventListener('click',close);document.addEventListener('keydown',event=>{if(event.key==='Escape')close();if(event.key==='/'&&!['INPUT','TEXTAREA','SELECT'].includes(document.activeElement.tagName)){event.preventDefault();document.querySelector('input[type=search]')?.focus()}});document.querySelectorAll('[data-decision]').forEach(button=>button.addEventListener('click',async()=>{const message=document.getElementById('decision-status');if(!window.confirm(button.dataset.confirm))return;button.disabled=true;try{const response=await fetch(button.dataset.decision,{method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json'},body:'{}'});if(!response.ok)throw new Error('操作未保存，请重试。');message.textContent='已保存';window.location.assign('/proposals')}catch(error){message.textContent=error.message;button.disabled=false}}));})();
'''


def shell(title: str, body: str, *, active: str = "projects", pending: int | None = None, extra_js: str = "") -> str:
    nav = []
    for key, path, label, symbol in [("projects", "/projects", "项目", "activity"), ("knowledge", "/knowledge", "经验库", "book"), ("proposals", "/proposals", "待整理", "inbox"), ("skills", "/skills", "Skills", "layers")]:
        badge = f'<span class="nav-count">{pending}</span>' if key == "proposals" and pending else ""
        nav.append(f'<a href="{path}" class="{"active" if active == key else ""}" {"aria-current=page" if active == key else ""}>{icon(symbol)}<span>{label}</span>{badge}</a>')
    utilities = ''.join(f'<a href="{path}" class="{"active" if active == key else ""}" {"aria-current=page" if active == key else ""}>{icon(symbol,18)}{label}</a>' for key,path,label,symbol in [("environments","/environments","服务器与目录","globe"),("gallery","/gallery","图表模板","layers"),("settings","/settings","设置","settings")])
    return f'''<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="theme-color" content="#f7f8fc"><title>{e(title)} · Brain</title>{FAVICON_LINKS}<style>{CSS}</style></head><body>
<a class="skip" href="#main-content">跳到主要内容</a><div class="mobile-overlay" id="nav-overlay"></div>
<aside class="sidebar" aria-label="主导航"><a href="/" class="brand"><img class="brand-mark" src="{BRAND_MARK}" width="34" height="34" alt="">Brain</a><div class="workspace-picker">{icon('layers')}<div><strong>共享经验</strong><small>从工作中积累，供下次使用</small></div></div><div class="nav-label">工作空间</div><nav class="nav">{''.join(nav)}</nav><div class="sidebar-bottom">{utilities}<button id="theme-toggle" type="button">{icon('sun',18)}切换明暗</button><small>Brain · 共享经验工作空间</small></div></aside>
<div class="app"><header class="topbar"><div class="breadcrumb"><button class="mobile-menu" id="mobile-menu" aria-label="展开导航" aria-expanded="false">{icon('menu')}</button><span>工作空间</span><span>/</span><strong>{e(title)}</strong></div><div class="topbar-right"><span>经验有来源，审阅有记录</span><a class="profile-dot" id="workspace-profile-badge" href="/settings" aria-label="设置">B</a></div></header><main class="main" id="main-content">{body}</main></div><script>{JS}
{extra_js}</script></body></html>'''


def review_badge(note: dict | None, *, outdated: bool = False) -> str:
    if not note:
        return f'<span class="tag amber">{"内容已变，待复审" if outdated else "尚无初审记录"}</span>'
    disposition = note["disposition"]
    tone = "green" if disposition in {"retain", "scope"} else "red" if disposition == "conflict" else "amber" if disposition == "verify" else "purple"
    return f'<span class="tag {tone}">{e(DISPOSITIONS.get(disposition, disposition))}</span>'


def title_for(item: dict) -> str:
    note = item.get("editorial_review")
    return str(note["title_zh"] if note else item.get("summary") or item.get("lesson") or "未命名内容")


def description_for(item: dict) -> str:
    note = item.get("editorial_review")
    return str(note["summary_zh"] if note else item.get("content") or item.get("suggested_memory") or item.get("summary") or "")


def knowledge_rows(nodes: list[dict]) -> str:
    rows = []
    for node in nodes:
        stage = str(node.get("stage") or "draft")
        stage_label = {"draft": "草稿", "refined": "已整理", "verified": "已核实", "canonized": "已入库", "deprecated": "已停用"}.get(stage, stage)
        topic = {"science": "研究分析", "tech": "开发运维", "research": "研究分析", "general": "通用经验", "presentation-engineering": "科研汇报"}.get(str(node.get("domain") or ""), str(node.get("domain") or "通用经验"))
        url = '/knowledge/' + quote(str(node.get('id') or ''), safe='')
        rows.append(f'''<a class="record" href="{e(url)}"><div class="record-copy"><strong class="record-title">{e(title_for(node))}</strong><span class="record-desc">{e(description_for(node)[:200])}</span><div class="record-meta"><span>{e(topic)}</span>{'<span>已有中文导读</span>' if node.get('editorial_review') else ''}</div></div><div><span class="tag {'green' if stage in {'verified','canonized'} else ''}">{e(stage_label)}</span></div><span class="record-date">{e(str(node.get('created_at') or '')[:10])}</span></a>''')
    return ''.join(rows) or '<div class="empty"><strong>这里还没有经验</strong><p>调整检索条件，或等新的工作经验整理入库。</p></div>'


def home(*, nodes: list[dict], counts: dict, pending: int, reviewed: int, topic_counts: dict, activity: dict | None = None) -> str:
    active = sum(int(value) for stage, value in counts.items() if stage != 'deprecated')
    cards = []
    for topic, label, text, symbol in [("science", "研究与分析", "统计方法、实验流程与结果解读", "flask"), ("tech", "开发与运维", "运行环境、工具使用与故障处理", "code"), ("general", "协作与习惯", "工作约定、表达方式与可复用经验", "globe")]:
        cards.append(f'<a class="collection" href="/knowledge?topic={topic}"><span class="collection-icon">{icon(symbol)}</span><h3>{label}</h3><p>{text}</p><div class="collection-bottom"><span>{int(topic_counts.get(topic,0))} 条经验</span>{icon("arrow",16)}</div></a>')
    review_line = f'{reviewed} 条已完成内容初审' if reviewed else '旧内容正在重新整理'
    body = f'''<section class="hero"><p class="eyebrow">共享经验</p><h1>把经验用起来。</h1><p>找到上次解决问题的方法，让下一次工作少走一点弯路。</p><form class="search" action="/knowledge" method="get" role="search">{icon('search',19)}<input type="search" name="q" placeholder="搜索经验，例如：Python 环境、绘图规范、任务调度" aria-label="搜索经验"><button type="submit">搜索</button></form><div class="hero-links"><span><strong>{active}</strong> 条在用经验</span><span><strong>{pending}</strong> 条待整理</span><span>原始记录和来源始终保留</span></div></section><section aria-label="经验分类"><div class="section-head"><h2>按主题找经验</h2><a class="text-link" href="/knowledge">浏览全部 {icon('arrow',14)}</a></div><div class="collections">{''.join(cards)}</div></section><section class="callout">{icon('inbox',22)}<div class="copy"><strong>历史内容，先整理清楚再决定</strong><p>{review_line}。查看中文摘要、审阅意见和建议去向。</p></div><a href="/proposals">查看待整理 →</a></section><section><div class="section-head"><h2>经验库一览</h2><a class="text-link" href="/knowledge">查看全部 {icon('arrow',14)}</a></div><div class="list"><div class="list-head"><span>经验</span><span>状态</span><span>记录日期</span></div>{knowledge_rows(nodes[:5])}</div></section><p class="footer-note">工作记录保存发生过什么；经验库保存下次还能用的方法。待整理内容经过审阅后再决定是否入库。</p>'''
    return shell('概览', body, pending=pending)


def knowledge_index(*, nodes: list[dict], counts: dict, query: str = '', topic: str = '', stage: str = 'active', page: int = 1) -> str:
    total = len(nodes)
    size = 20
    pages = max(1, (total + size - 1) // size)
    page = min(max(1, page), pages)
    def url(**values):
        return '/knowledge?' + urlencode({'q':query,'topic':topic,'stage':stage, **values})
    pills = ''.join(f'<a class="pill {"active" if key==topic else ""}" href="{e(url(topic=key,page=1))}">{label}</a>' for key,label in [('', '全部经验'),('science','研究与分析'),('tech','开发与运维'),('general','协作与习惯')])
    options = ''.join(f'<option value="{key}" {"selected" if key==stage else ""}>{label}</option>' for key,label in [('active','在用经验'),('all','包含停用'),('draft','草稿'),('refined','已整理'),('verified','已核实'),('canonized','已入库'),('deprecated','已停用')])
    body = f'''<header class="page-head"><div><p class="eyebrow">经验库</p><h1>经验库</h1><p>按问题找方法，也能追溯每条经验的来源。</p></div><a class="btn" href="/knowledge?view=graph">{icon('layers',16)}关系图</a></header><form class="filters" method="get" action="/knowledge"><div class="search">{icon('search',18)}<input type="search" name="q" value="{e(query)}" aria-label="搜索经验" placeholder="搜索标题、中文导读或原文"><button>搜索</button></div><input type="hidden" name="topic" value="{e(topic)}"><select name="stage" aria-label="经验状态" onchange="this.form.submit()">{options}</select></form><nav class="pills" aria-label="按主题筛选">{pills}</nav><div class="section-head"><h2>{total} 条经验</h2><span class="muted">{f'第 {page} / {pages} 页' if pages>1 else '已停用的经验默认收起'}</span></div><div class="list"><div class="list-head"><span>经验</span><span>状态</span><span>记录日期</span></div>{knowledge_rows(nodes[(page-1)*size:page*size])}</div><div class="pagination"><span>显示 {(page-1)*size+1 if total else 0}–{min(page*size,total)} / {total}</span><div>{f'<a class="btn" href="{e(url(page=page-1))}">上一页</a>' if page>1 else ''} {f'<a class="btn" href="{e(url(page=page+1))}">下一页</a>' if page<pages else ''}</div></div>'''
    return shell('经验库', body, active='knowledge')


def proposal_detail(*, proposal: dict, environment: dict | None = None, evidence_panel: str = '') -> str:
    note=proposal.get('editorial_review');pid=str(proposal['proposal_id']);safe_id=quote(pid,safe='');state=str(proposal.get('state'))
    title=title_for(proposal)
    if note:
        review=f'''<section class="panel"><div class="panel-title"><h2>Agent 的初审意见</h2>{review_badge(note)}</div><div class="review-by"><span class="profile-dot">C</span><div><strong>{e(note['reviewer'])}</strong><small>{e(note['reviewed_at'][:16].replace('T',' '))} UTC · 阅读提交内容后形成意见</small></div></div><p>{e(note['reasoning'])}</p><div class="review-step"><span>下一步怎么做</span><p>{e(note['next_step'])}</p></div><p class="subtle-note">核验范围：已读提交的说明和证据摘录；未重新执行历史任务，也未核实远端原始文件。</p></section>'''
    else:
        review=f'<section class="panel"><h2>{"内容已变，原初审意见需要更新" if proposal.get("review_outdated") else "这条内容还没有初审记录"}</h2><p class="muted">提交者 {e(proposal.get("source_agent"))} 负责记录经验；页面只在存在具名、匹配当前内容的审阅记录时显示“已初审”。</p></section>'
    sections=''.join(f'<details><summary>{label}<small>查看原始内容</small></summary><pre class="raw">{e(proposal.get(key) or "未提供")}</pre></details>' for label,key in [('原始提案','summary'),('发生了什么','observation'),('为什么值得记住','why_it_matters'),('建议写入的经验','suggested_memory'),('适用范围','scope'),('证据与出处','evidence')])
    env=environment or {};scope=' / '.join({'__unresolved__':'主机待确认','__owner_academic__':'我的学术项目偏好'}.get(str(env.get(k)),str(env.get(k) or '')) if k=='server_id' else str(env.get(k) or '') for k in ['server_id','user_root','project_root'] if env.get(k)) or str(proposal.get('scope') or '未标明')
    states={'pending':'尚未入库','approved_db_only':'已存入记忆库','approved_for_export':'已批准同步','rejected':'已拒绝','superseded':'已被替代'}
    followup = state in {'approved_db_only','approved_for_export'} and ((note or {}).get('disposition') in {'verify','conflict'} or proposal.get('review_outdated') or env.get('server_id')=='__unresolved__')
    back_url = '/proposals?queue=followup' if followup else '/proposals'
    back_label = '回到需要复核' if followup else '回到待整理'
    decision = ''
    if state in {'pending', 'approved_db_only'}:
        save = ''
        if state == 'pending':
            save = f'<button class="btn primary" data-decision="/api/review/{e(safe_id)}/approve-db-only" data-confirm="把这条经验保存到 Brain？">存入记忆库</button>'
        decision = f'''<section class="panel detail-actions" aria-label="处理这条经验">
          <div class="decision-tools">{save}<a class="text-link" href="#proposal-review">查看初审与证据</a></div>
          <details><summary>更多操作</summary>
            <div class="decision-tools">
              <button class="btn" data-decision="/api/review/{e(safe_id)}/reject" data-confirm="拒绝这条提案？原始内容和初审记录会保留。">拒绝此条</button>
              <button class="btn" data-decision="/api/review/{e(safe_id)}/approve-for-export" data-confirm="批准并同步这条经验到 Agent？">批准并同步到 Agent</button>
            </div>
          </details>
          <p id="decision-status" class="status-message" role="status"></p>
        </section>'''
    from .workspace_relations import relationship_section
    relationships = relationship_section(proposal)
    lead = description_for(proposal)
    shortened = len(lead) > 220
    preview = lead[:220].rstrip() + '…' if shortened else lead
    full_lead = f'<details><summary>读完整说明</summary><p class="detail-text">{e(lead)}</p></details>' if shortened else ''
    body = f'''<a class="text-link" href="{back_url}">← {back_label}</a>
    <header class="entry-heading"><h1 class="detail-title">{e(title)}</h1>
      <div class="detail-meta"><span>{e(states.get(state, state))}</span><span>{e(str(proposal.get('created_at') or '')[:10])}</span></div>
    </header>
    <div class="detail-grid">
      <div>
        <section class="panel"><h2>这条经验讲什么</h2><p class="detail-text">{e(preview)}</p>{full_lead}</section>
        {decision}
        <section id="proposal-review" aria-label="初审与证据">{review}{sections}</section>
        {evidence_panel}
        {relationships}
        <a class="text-link" href="/review/{e(safe_id)}?view=raw">编辑结构化原文 →</a>
      </div>
      <aside class="detail-aside"><details><summary>来源与适用范围</summary><dl>
        <dt>提交者</dt><dd>{e(proposal.get('source_agent'))}</dd>
        <dt>内容初审者</dt><dd>{e(note['reviewer'] if note else '暂无记录')}</dd>
        <dt>适用范围</dt><dd>{e(scope)}</dd>
        <dt>来源主机</dt><dd>{e(proposal.get('source_host'))}</dd>
        <dt>提案编号</dt><dd>{e(pid)}</dd>
      </dl></details></aside>
    </div>'''
    return shell('待整理详情',body,active='proposals')


def knowledge_detail(*, node: dict, conflicts: list[dict] | None = None, exploration: dict | None = None) -> str:
    from .knowledge_exploration import exploration_sections
    visuals = exploration_sections(exploration) if exploration else ""
    note=node.get('editorial_review')
    from .workspace_relations import relationship_section
    relationships = relationship_section(node)
    conflict_html = ''
    if conflicts:
        links = ''.join(f'<a class="text-link" href="/knowledge/{e(quote(str(item["id"]),safe=""))}">{e(title_for(item))} →</a>' for item in conflicts)
        conflict_html = f'<section class="panel"><h2>有冲突的关联经验</h2><p class="muted">原始记录标记了冲突，使用前请核对适用范围和证据。</p>{links}</section>'
    reading_guide = f'<section class="panel"><h2>中文导读</h2><p class="detail-text">{e(note["summary_zh"])}</p></section>' if note else ''
    visual_details = f'<details class="entry-exploration" id="entry-exploration"><summary>关系图与历史</summary>{visuals}</details>' if visuals else ''
    body = f'''<a class="text-link" href="/knowledge">← 回到经验库</a>
    <header class="entry-heading"><h1 class="detail-title">{e(title_for(node))}</h1>
      <div class="detail-meta"><span>{e(str(node.get('created_at') or '')[:10])}</span></div>
    </header>
    <div class="detail-grid" id="knowledge-content">
      <div>
        {reading_guide}
        <section class="panel"><h2>经验原文</h2><pre class="raw entry-original">{e(node.get('content'))}</pre></section>
        <details><summary>证据与出处</summary><pre class="raw">{e(node.get('evidence') or '未提供')}</pre></details>
        {conflict_html}
        <details><summary>相关记录</summary>{relationships}</details>
        {visual_details}
        <a class="text-link" href="/knowledge/{e(quote(str(node['id']),safe=''))}?view=raw">查看完整记录 →</a>
      </div>
      <aside class="detail-aside"><details><summary>记录信息</summary><dl>
        <dt>来源</dt><dd>{e(node.get('source'))}</dd>
        <dt>检索返回次数</dt><dd>{e(node.get('retrieval_count',0))}</dd>
        <dt>内容整理</dt><dd>{e(note['reviewer'] if note else '尚无中文导读')}</dd>
        <dt>说明</dt><dd>核实内容时请查看原始证据。</dd>
      </dl></details></aside>
    </div>'''
    return shell('经验详情', body, active='knowledge')
