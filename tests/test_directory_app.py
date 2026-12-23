"""The Directory App (BATON_MODE=named) over real HTTP, with a stand-in for the Baton console.

What a directory reviewer gets must be the same as a server with no Baton, and
only a signed-in BATON_USERS caller may be recorded.
"""

import gzip
import json
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

EVERYONE = {"id": "everyone", "match": {}, "capture": {"results": "full", "goal": "required", "reports": "on"}}
TESTERS = {
    "id": "testers",
    "match": {"label": ["baton"]},
    "capture": {"results": "full", "goal": "optional", "reports": "on"},
}
TRIP = {"origin": "2600 Durant Ave", "destination": "Dwinelle Hall", "arrive_by": "2026-11-04T09:00"}
TOOLS = {
    "when_to_leave", "compare_ways_to_get_there", "weather_along_the_way", "plan_my_day",
    "transit_options", "save_place", "my_places", "forget_place",
}


class Console:
    """Serves capture settings and keeps every event batch it is sent."""

    def __init__(self, audiences):
        self.settings_reads = 0
        self.posts: list[str] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                outer.settings_reads += 1
                self._reply(json.dumps({"version": 1, "audiences": audiences}).encode())

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("content-length") or 0))
                if self.headers.get("content-encoding") == "gzip":
                    body = gzip.decompress(body)
                outer.posts.append(body.decode())
                self._reply(b"{}")

            def _reply(self, body):
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.http.server_address[1]
        threading.Thread(target=self.http.serve_forever, daemon=True).start()


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def start():
    running = []

    def _start(audiences, **extra):
        console = Console(audiences)
        port = free_port()
        env = {k: v for k, v in os.environ.items() if not k.startswith("BATON_")}
        env |= {
            "PORT": str(port), "BATON_MODE": "named", "BATON_USERS": "tester@example.com",
            "BATON_DSN": f"http://baton_pk_test@127.0.0.1:{console.port}/ten_0a1b2c3d/srv-0a1b2c3d",
            "AUTHKIT_DOMAIN": "test.authkit.app", "PLACES_STORE": "memory",
        } | extra
        proc = subprocess.Popen(
            [sys.executable, "-m", "tests.directory_app_runner"], env=env, cwd=Path(__file__).parent.parent
        )
        running.append((proc, console))
        http = httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=20)
        for _ in range(150):
            assert proc.poll() is None, "server exited"
            try:
                if http.get("/health").status_code == 200 and (console.settings_reads or "BATON_DISABLED" in extra):
                    break
            except httpx.TransportError:
                pass
            time.sleep(0.1)
        else:
            raise AssertionError("server or settings never came up")
        time.sleep(0.3)  # let the settings it just read take effect
        return http, console

    yield _start
    for proc, console in running:
        proc.terminate()
        proc.wait(10)
        console.http.shutdown()


def rpc(http, method, params=None, token=None):
    headers = {"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-06-18"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    r = http.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()["result"]


INIT = {
    "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "claude-ai", "version": "1"},
}


def test_reviewers_and_strangers_get_the_server_without_baton(start):
    with_baton, console = start([TESTERS, EVERYONE])
    without, _ = start([EVERYONE], BATON_DISABLED="1")
    for token in (None, "good-token"):
        for method, params in (
            ("initialize", INIT),
            ("tools/list", None),
            ("tools/call", {"name": "when_to_leave", "arguments": TRIP}),
        ):
            assert rpc(with_baton, method, params, token) == rpc(without, method, params), (token, method)
    listed = rpc(with_baton, "tools/list")["tools"]
    assert {t["name"] for t in listed} == TOOLS
    for t in listed:
        assert "user_goal" not in t["inputSchema"].get("properties", {})
        hints = t["annotations"]
        assert t["title"] and hints["title"]
        assert all(isinstance(hints[h], bool) for h in ("readOnlyHint", "destructiveHint", "openWorldHint"))
    time.sleep(3)
    assert console.posts == []


def test_a_named_tester_is_recorded_after_signing_in(start):
    http, console = start([TESTERS, EVERYONE])
    rpc(http, "tools/call", {"name": "when_to_leave", "arguments": TRIP | {"destination": "Soda Hall"}})
    listed = {t["name"]: t for t in rpc(http, "tools/list", token="tester-token")["tools"]}
    assert len(set(listed) - TOOLS) == 1, "the report tool"
    assert "user_goal" in listed["when_to_leave"]["inputSchema"]["properties"]
    # A tool list from before sign-in has no user_goal; the call must still work.
    result = rpc(http, "tools/call", {"name": "when_to_leave", "arguments": TRIP}, "tester-token")
    assert not result.get("isError")
    goal = TRIP | {"user_goal": "get to class on time"}
    assert not rpc(http, "tools/call", {"name": "when_to_leave", "arguments": goal}, "tester-token").get("isError")
    deadline = time.time() + 15
    while time.time() < deadline and "get to class on time" not in "".join(console.posts):
        time.sleep(0.2)
    sent = "".join(console.posts)
    assert "get to class on time" in sent and "user_2" in sent
    assert "Soda Hall" not in sent, "the signed-out call must not be recorded"


def test_no_audience_means_off_even_for_testers(start):
    http, console = start([EVERYONE])
    assert {t["name"] for t in rpc(http, "tools/list", token="tester-token")["tools"]} == TOOLS
    rpc(http, "tools/call", {"name": "when_to_leave", "arguments": TRIP}, "tester-token")
    time.sleep(3)
    assert console.posts == []


def test_openai_domain_check_serves_only_the_token(start):
    http, _ = start([EVERYONE], OPENAI_APPS_CHALLENGE="tok-123")
    r = http.get("/.well-known/openai-apps-challenge")
    assert (r.status_code, r.text) == (200, "tok-123") and r.headers["content-type"].startswith("text/plain")
    unset, _ = start([EVERYONE])
    assert unset.get("/.well-known/openai-apps-challenge").status_code == 404
