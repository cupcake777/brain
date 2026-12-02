from html.parser import HTMLParser
from pathlib import Path
from typing import Any
import inspect

from fastapi.testclient import TestClient

from hermes.app import create_app
from hermes.homebase import home_page
from hermes.cassette import _agent_rows, _project_rows, _safe_review_href, cassette_page
from hermes.config import HermesConfig
from hermes.ingest import IngestionService
from hermes.proposals import ProposalWriter
from hermes.repository import HermesRepository
from hermes.observatory import Observatory
from hermes.editorial_relations import EditorialRelations


def _client(tmp_path: Path, *, auth: bool = False) -> tuple[HermesRepository, TestClient, Any]:
    sync_root = tmp_path / "sync"
    repo = HermesRepository(tmp_path / "hermes.sqlite3")
    config = HermesConfig(
        sync_root=sync_root,
        db_path=tmp_path / "hermes.sqlite3",
        auth_token="test-token" if auth else None,
        auth_username="owner" if auth else None,
        auth_password="test-password" if auth else None,
    )
    app = create_app(repo=repo, sync_root=sync_root, config=config)
    return repo, TestClient(app), app


def _add_pending_proposal(repo: HermesRepository, sync_root: Path) -> str:
    writer = ProposalWriter(sync_root / "inbox" / "proposals")
    proposal_path = writer.write(
        source_agent="homebase-test",
        source_host="test-host",
        project_key="brain",
        category="warning",
        risk_level="high",
        summary="Homebase live proposal requires a decision.",
        observation="A real pending proposal must appear on the home page.",
        why_it_matters="Static prototype data would hide the actual Brain queue.",
        suggested_memory="Render live Brain proposal counts and summaries on Homebase.",
        scope="project",
        evidence='[{"source_type":"test","source_uri":"test://homebase","quoted_excerpt":"Homebase must render real repository data."}]',
    )
    return IngestionService(repo=repo, sync_root=sync_root).ingest_path(proposal_path).proposal_id


def test_root_renders_experience_workspace_with_real_counts(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    board_path = tmp_path / "self/knowledge/daily-learnings/linuxdo-board.json"
    board_path.parent.mkdir(parents=True)
    board_path.write_text(
        '{"updated_at":"2026-07-19T07:30:00Z","items":[{"title":"Infrastructure signal that must not leak into Home","url":"https://example.test/live"}]}',
        encoding="utf-8",
    )

    repo, client, _ = _client(tmp_path)
    proposal_id = _add_pending_proposal(repo, tmp_path / "sync")

    response = client.get("/")

    assert response.status_code == 200
    assert response.url.path == "/projects"
    html = response.text
    assert "<title>项目 · Brain</title>" in html
    assert 'id="main-content"' in html
    for href in ("/knowledge", "/proposals", "/projects", "/gallery"):
        assert f'href="{href}"' in html
    assert "<h1>项目</h1>" in html
    nav = html.split('<nav class="nav">', 1)[1].split('</nav>', 1)[0]
    assert nav.count('<span>项目</span>') == 1
    assert 'href="/projects" class="active" aria-current=page' in nav
    assert '学术工作台' not in nav and '学术项目' not in nav
    assert 'href="/locations">数据与脚本' in html
    assert 'href="/literature">查文献' in html
    assert "你的项目会显示在这里。" in html
    assert 'href="/start">试着记一步' in html
    queue = client.get("/proposals")
    assert proposal_id in queue.text
    assert "Homebase live proposal requires a decision." in queue.text

    forbidden = (
        "homebase-sidebar",
        "home-system-pulse",
        "home-servers",
        "home-agents",
        "home-projects",
        "home-signals",
        "System Pulse",
        "Infrastructure signal that must not leak into Home",
        'href="/fleet"',
        'href="/hub"',
        'href="/linuxdo"',
        'href="/control"',
        "/api/vps/fleet",
        "/api/dashboard/health",
        "/api/render",
    )
    assert not [marker for marker in forbidden if marker in html]
    assert "INDEPENDENT PROTOTYPE" not in html
    assert "MOCK DATA" not in html


def test_root_does_not_collect_infrastructure_or_linuxdo_data(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    board_path = tmp_path / "self/knowledge/daily-learnings/linuxdo-board.json"
    board_path.parent.mkdir(parents=True)
    board_path.write_text("not valid json", encoding="utf-8")

    import hermes.app as app_module

    def _forbidden_collection(*args, **kwargs):
        raise AssertionError("Home must not collect infrastructure data")

    for name in (
        "_collect_dashboard_data",
        "_collect_do_security",
        "_collect_proxy_ssh",
        "_collect_sub2api_stats",
    ):
        if hasattr(app_module, name):
            monkeypatch.setattr(app_module, name, _forbidden_collection)

    _, client, _ = _client(tmp_path)
    response = client.get("/")

    assert response.status_code == 200
    assert 'id="main-content"' in response.text


def test_home_api_excludes_retired_infrastructure_inputs() -> None:
    parameters = inspect.signature(home_page).parameters
    assert not {
        "do_status",
        "proxy_status",
        "proxy_traffic",
        "sub2api",
        "linuxdo_board",
    } & parameters.keys()


def test_home_exposes_search_counts_and_accessible_navigation() -> None:
    rendered = home_page(
        node_counts={"refined": 1, "canonized": 3, "deprecated": 9},
        chart_count=2, health_summary={}, proposal_counts={"pending": 2},
        reviewed_count=1, topic_counts={"science": 3, "tech": 1},
    )
    assert 'href="#main-content"' in rendered
    assert '<main class="main" id="main-content"' in rendered
    assert 'aria-current=page' in rendered
    assert 'role="search"' in rendered
    assert 'aria-label="搜索经验"' in rendered
    assert '<strong>4</strong> 条在用经验' in rendered
    assert '1 条已完成内容初审' in rendered
    assert 'aria-label="展开导航" aria-expanded="false"' in rendered
    assert 'a:focus-visible' in rendered
    assert 'prefers-reduced-motion' in rendered


def test_home_renders_empty_unicode_and_malicious_inputs_safely() -> None:
    empty = home_page(node_counts={}, chart_count=0, health_summary={})
    assert "这里还没有经验" in empty
    assert "<strong>0</strong> 条在用经验" in empty
    assert empty.count("<script>") == 1
    script = empty.split("<script>", 1)[1].split("</script>", 1)[0]
    assert "localStorage.getItem('hermes_theme')" in script

    malicious = '</style><script>alert(1)</script><img src=x onerror=alert(2)>'
    rendered = home_page(
        node_counts={"verified": 1}, chart_count=1, health_summary={},
        recent_nodes=[{
            "id": '../../节点/α" onclick="alert(3)',
            "summary": "人脑 APA 🧠 " + malicious,
            "content": malicious,
            "stage": 'verified" onmouseover="alert(4)',
            "domain": '<svg onload=alert(5)>',
            "created_at": "2026-09-29",
        }],
    )
    assert "人脑 APA 🧠" in rendered
    assert malicious not in rendered
    assert '<img src=x' not in rendered
    assert '<svg onload' not in rendered
    assert "/knowledge/..%2F..%2F%E8%8A%82%E7%82%B9%2F%CE%B1%22%20onclick%3D%22alert%283%29" in rendered
    assert rendered.count("<script>") == 1
    assert rendered.split("<script>", 1)[1].split("</script>", 1)[0] == script

    class EventAttributeParser(HTMLParser):
        def handle_starttag(self, tag, attrs):
            assert not any(name.lower().startswith("on") for name, _ in attrs)
    EventAttributeParser().feed(rendered)


def test_cassette_design_route_is_isolated_and_uses_live_data(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    board_path = tmp_path / "self/knowledge/daily-learnings/linuxdo-board.json"
    board_path.parent.mkdir(parents=True)
    board_path.write_text(
        '{"updated_at":"2026-07-20T12:40:00Z","items":[{"title":"Signal received by the cassette deck","url":"https://example.test/cassette"}]}',
        encoding="utf-8",
    )
    repo, client, _ = _client(tmp_path)
    proposal_id = _add_pending_proposal(repo, tmp_path / "sync")

    home = client.get("/")
    candidate = client.get("/design/cassette")

    assert home.status_code == 200
    assert 'id="main-content"' in home.text
    assert 'href="/knowledge"' in home.text
    assert 'href="/gallery"' in home.text
    assert "cassette-workbench" not in home.text
    assert candidate.status_code == 200
    html = candidate.text
    assert "<title>Command Deck · Brain</title>" in html
    assert 'class="cassette-workbench"' in html
    assert 'id="deck-brief"' in html
    assert 'id="deck-next"' in html
    assert 'id="deck-fleet"' in html
    assert 'id="deck-agents"' in html
    assert 'id="deck-projects"' in html
    assert 'id="deck-signals"' in html
    assert html.index('id="deck-brief"') < html.index('id="deck-fleet"')
    assert html.index('id="deck-fleet"') < html.index('id="deck-projects"')
    assert "Homebase live proposal requires a decision." in html
    assert proposal_id in html
    assert "Signal received by the cassette deck" in html
    assert "/api/vps/fleet" in html
    assert "/api/dashboard/health" in html
    assert "System Pulse" not in html
    assert "pulse-score" not in html
    assert "metric-ring" not in html
    assert "overview-grid" not in html
    assert "homebase-sidebar" not in html
    assert "MOCK DATA" not in html


def test_cassette_review_href_encodes_untrusted_path_segments() -> None:
    assert _safe_review_href('abc/../../x\" onmouseover=\"alert(1)') == (
        "/review/abc%2F..%2F..%2Fx%22%20onmouseover%3D%22alert%281%29"
    )
    assert _safe_review_href("") == "/proposals"


def test_cassette_activity_rows_use_latest_timestamp() -> None:
    proposals = [
        {
            "project_key": "brain",
            "source_agent": "hermes",
            "state": "approved",
            "created_at": "2026-07-01T00:00:00Z",
        },
        {
            "project_key": "brain",
            "source_agent": "hermes",
            "state": "pending",
            "created_at": "2026-07-20T00:00:00Z",
        },
    ]

    projects = _project_rows(proposals)
    agents = _agent_rows(proposals)

    assert "latest 2026-07-20" in projects
    assert "Last Brain submission 2026-07-20" in agents
    assert "latest 2026-07-01" not in projects
    assert "Last Brain submission 2026-07-01" not in agents


def test_cassette_brief_tracks_pending_list_when_count_lags() -> None:
    html = cassette_page(
        node_counts={},
        proposal_counts={"pending": 0},
        knowledge_health={},
        lifecycle_overview={},
        pending_proposals=[
            {
                "proposal_id": "pending-one",
                "summary": "A queued decision",
                "risk_level": "low",
            }
        ],
        all_proposals=[],
        linuxdo_board={},
    )

    assert "1 item need a look." in html
    assert "Review decision" in html
    assert "Nothing asks for you right now." not in html


def test_cassette_maintenance_meta_includes_quarantine() -> None:
    html = cassette_page(
        node_counts={},
        proposal_counts={"pending": 0},
        knowledge_health={"quarantined": 2},
        lifecycle_overview={},
        pending_proposals=[],
        all_proposals=[],
        linuxdo_board={},
    )

    assert "2 items need a look." in html
    assert "2 quarantined" in html


def test_homebase_preserves_auth_and_existing_business_routes(tmp_path: Path) -> None:
    _, client, app = _client(tmp_path, auth=True)

    unauthenticated = client.get("/", follow_redirects=False)
    assert unauthenticated.status_code == 303
    assert unauthenticated.headers["location"] == "/login"

    candidate_unauthenticated = client.get("/design/cassette", follow_redirects=False)
    assert candidate_unauthenticated.status_code == 303
    assert candidate_unauthenticated.headers["location"] == "/login"

    login = client.post(
        "/login",
        data={"username": "owner", "password": "test-password"},
        headers={"Origin": "http://testserver"},
        follow_redirects=False,
    )
    assert login.status_code == 303
    assert login.headers["location"] == "/"
    assert client.get("/").status_code == 200
    for url in ("/", "/overview"):
        alias = client.get(url + "?q=example&machine=host", follow_redirects=False)
        assert alias.status_code == 303
        assert alias.headers["location"] == "/projects?q=example&machine=host"
        assert 'id="brain-observatory"' in client.get(url + "?view=all").text
    assert client.get("/design/cassette").status_code == 200

    route_paths = {route.path for route in app.routes}
    assert {
        "/overview",
        "/design/cassette",
        "/proposals",
        "/knowledge",
        "/control",
        "/fleet",
        "/hub",
        "/linuxdo",
        "/gallery",
        "/settings",
        "/profile",
        "/api/review/pending",
        "/api/knowledge/list",
        "/api/dashboard/health",
        "/api/dashboard/resources",
        "/api/vps/fleet",
    } <= route_paths


def test_opening_mount_preserves_both_v30_runs_and_has_a_non_blocking_exit(tmp_path: Path) -> None:
    _, client, app = _client(tmp_path)

    page = client.get("/opening/")
    script = client.get("/opening/app.js")
    styles = client.get("/opening/styles.css")

    assert page.status_code == 200
    assert script.status_code == 200
    assert styles.status_code == 200
    assert 'data-scene="sunset"' in page.text
    assert 'data-scene="blade"' in page.text
    assert 'href="/" class="opening-exit"' in page.text
    assert "fonts.googleapis.com" not in page.text
    assert 'selectedScene === "blade" ? "spinner" : "cruiser"' in script.text
    assert "if (!reduced) startBootPreview(selectedScene);" in script.text
    assert "opening-load-error" in page.text
    assert "/opening" in {route.path for route in app.routes}
    assert "default-src 'self'" in page.headers["content-security-policy"]
    assert "frame-ancestors 'self'" in page.headers["content-security-policy"]


def test_opening_accessibility_contract_covers_motion_dialog_status_and_touch_controls(tmp_path: Path) -> None:
    _, client, _ = _client(tmp_path)

    page = client.get("/opening/")
    script = client.get("/opening/app.js")

    assert 'role="status"' in page.text
    assert 'aria-live="polite"' in page.text
    assert 'role="radiogroup"' in page.text
    assert page.text.count('role="radio"') == 2
    assert page.text.count('aria-label=') >= 5
    assert 'role="dialog"' in page.text
    assert 'aria-modal="true"' in page.text
    assert 'aria-labelledby="pauseTitle"' in page.text
    assert 'id="pauseTitle"' in page.text
    assert 'pauseOverlay?.setAttribute("aria-hidden", paused ? "false" : "true")' in script.text
    assert 'resumeBtn?.focus()' in script.text
    assert "function trapPauseFocus" in script.text
    assert 'pauseOverlay?.addEventListener("keydown", trapPauseFocus)' in script.text
    assert 'motionEnabled = true' in script.text
    assert 'ENABLE MOTION & START' in script.text
    assert 'id="openingError"' in page.text
    assert 'role="alert"' in page.text
    assert 'openingError.hidden = false' in script.text


def test_opening_csp_allows_only_the_runtime_style_attributes_it_uses(tmp_path: Path) -> None:
    _, client, _ = _client(tmp_path)

    response = client.get("/opening/")
    csp = response.headers["content-security-policy"]

    assert "style-src 'self'" in csp
    assert "style-src-attr 'unsafe-inline'" in csp
    assert "script-src 'self'" in csp
    assert "'wasm-unsafe-eval'" in csp
    assert "worker-src 'self' blob:" in csp
    assert "connect-src 'self' blob:" in csp
    assert "img-src 'self' data: blob:" in csp


def test_opening_requires_auth_when_brain_auth_is_enabled(tmp_path: Path) -> None:
    _, client, _ = _client(tmp_path, auth=True)

    response = client.get("/opening/", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/login"

    assert client.get("/opening/app.js", follow_redirects=False).status_code in (303, 401)


def test_homebase_accepts_the_project_observatory_projection(tmp_path: Path) -> None:
    repo = HermesRepository(tmp_path / "brain.sqlite3")
    data = Observatory(repo, EditorialRelations(repo), cache_seconds=0).snapshot()
    html = home_page(node_counts={}, chart_count=0, health_summary={}, observatory=data)
    assert "工作在推进，经验在积累" in html
    assert "项目会在工作开始后自动出现" in html
    assert "当前没有已记录的冲突或过期比较" in html
    assert "历史内容，先整理清楚再决定" not in html


def test_brain_brand_is_available_before_sign_in(tmp_path):
    _, client, _ = _client(tmp_path, auth=True)
    login = client.get("/login")
    assert login.status_code == 200
    assert '<html lang="zh-CN">' in login.text
    assert '<link rel="icon" href="/favicon.ico?v=pixel-1"' in login.text
    assert 'src="/brain-mark.png"' in login.text
    assert 'autocomplete="username"' in login.text
    assert 'autocomplete="current-password"' in login.text

    for url, signature in (
        ("/favicon.ico?v=pixel-1", b"\0\0\1\0"),
        ("/favicon-32.png", b"\x89PNG"),
        ("/apple-touch-icon.png", b"\x89PNG"),
        ("/brain-mark.png", b"\x89PNG"),
    ):
        asset = client.get(url)
        assert asset.status_code == 200
        assert asset.content.startswith(signature)
        assert client.head(url).status_code == 200
    assert client.get('/favicon-private.png', follow_redirects=False).status_code == 401
    assert client.get('/api/settings/profile').status_code == 401

    wrong = client.post('/login', data={'username': 'owner', 'password': 'wrong'}, headers={'Origin': 'http://testserver'})
    assert 'role="alert">用户名或密码不正确。' in wrong.text
    right = client.post('/login', data={'username': 'owner', 'password': 'test-password'}, headers={'Origin': 'http://testserver'}, follow_redirects=False)
    assert right.status_code == 303
    assert 'class="brand-mark" src="/brain-mark.png"' in client.get('/settings').text
