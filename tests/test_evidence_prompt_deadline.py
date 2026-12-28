"""Run the installed hook command against a loopback evidence inbox."""

import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def evidence_inbox():
    requests = []
    response = {"items": [{"id": "test", "prompt": "private review text"}]}
    slow = threading.Event()
    disconnected = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append((self.path, self.headers.get("Authorization"), self.headers.get("X-Brain-Project")))
            body = json.dumps(response).encode()
            trickle = slow.is_set()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body) + (32 if trickle else 0)))
            self.end_headers()
            try:
                self.wfile.write(body)
                if trickle:
                    # A byte every 200ms beats the socket inactivity timeout,
                    # but the body cannot finish before Codex's 4s deadline.
                    for _ in range(32):
                        time.sleep(0.2)
                        self.wfile.write(b" ")
            except (BrokenPipeError, ConnectionResetError):
                disconnected.set()

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", requests, response, slow, disconnected
        finally:
            server.shutdown()
            worker.join()


def run_codex_hook(url, tmp_path):
    hooks = json.loads((ROOT / "hooks" / "codex-hooks.json").read_text())["hooks"]
    handler = next(h for h in hooks["UserPromptSubmit"][0]["hooks"] if " evidence-prompt " in h["command"])
    assert handler["timeout"] == 4
    python, script, *args = shlex.split(handler["command"])
    assert python == "python3"
    script = script.replace("${CLAUDE_PLUGIN_ROOT}", str(ROOT))
    env = {k: v for k, v in os.environ.items() if not k.startswith("BRAIN_")}
    env.update(HOME=str(tmp_path), USERPROFILE=str(tmp_path), APPDATA=str(tmp_path),
               BRAIN_URL=url, BRAIN_TOKEN="fixture-token", BRAIN_REVIEW_PROJECT="fixture-project",
               no_proxy="127.0.0.1", NO_PROXY="127.0.0.1")
    payload = json.dumps({"hook_event_name": "UserPromptSubmit", "prompt": "fixture prompt"})
    start = time.monotonic()
    result = subprocess.run([sys.executable, script, *args], env=env, input=payload,
                            text=True, capture_output=True, timeout=handler["timeout"])
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    return result.stdout, time.monotonic() - start


def test_evidence_hook_injects_only_a_generic_reminder(evidence_inbox, tmp_path):
    url, requests, response, _, _ = evidence_inbox
    output, _ = run_codex_hook(url, tmp_path)
    hook = json.loads(output)["hookSpecificOutput"]
    assert hook["hookEventName"] == "UserPromptSubmit"
    assert "evidence-inbox" in hook["additionalContext"]
    assert "private review text" not in output
    assert requests == [("/api/v1/brain/evidence-requests", "Bearer fixture-token", "fixture-project")]

    response["items"] = []
    assert run_codex_hook(url, tmp_path)[0] == ""


def test_evidence_hook_cancels_slow_query_before_codex_timeout_and_retries_next_prompt(evidence_inbox, tmp_path):
    url, requests, _, slow, disconnected = evidence_inbox
    slow.set()
    output, elapsed = run_codex_hook(url, tmp_path)
    assert output == ""
    assert len(requests) == 1
    assert 1.8 < elapsed < 3.0, elapsed  # Two-second worker budget plus launch/cleanup.
    assert disconnected.wait(1), "Timed-out worker did not close the HTTP socket"
    slow.clear()
    output, _ = run_codex_hook(url, tmp_path)
    assert "evidence-inbox" in output
    assert len(requests) == 2
