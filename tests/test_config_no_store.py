"""Control answers Cache-Control: no-store for a persistent agent's connector token: every call asks
Control again, so a revoked agent's next call fails instead of running on a cached config. Mirrors
agentruntime-mcp-go's config_cache_test.go."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from agentruntime.mcp import config_cache
from agentruntime.mcp.config_cache import (
    config_cache_key,
    control_no_store,
    fetch_control_config_cached,
    put_config_cache_entry,
    reset_config_cache_for_test,
)
from agentruntime.mcp.control import fetch_control_payload
from agentruntime.mcp.errors import ControlError
from agentruntime.mcp.middleware import _fetch_control_config

SCHEMA = {"api_key": {"type": "string"}}
CTX = {"instance_id": "inst-1", "tool_name": "send"}


class FakeControl:
    def __init__(self):
        self.calls = 0
        self.cache_control = []
        self.revoked = False
        self.received = threading.Event()
        self.release = threading.Event()
        self.release.set()


@pytest.fixture
def control(monkeypatch):
    state = FakeControl()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            state.calls += 1
            state.received.set()
            state.release.wait(10)
            status, body = 200, {"config": {"api_key": "secret"}}
            if state.revoked:
                status, body = 403, {"error": "agent_suspended"}
            raw = json.dumps(body).encode("utf-8")
            self.send_response(status)
            for value in state.cache_control:
                self.send_header("Cache-Control", value)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    state.url = f"http://127.0.0.1:{server.server_address[1]}"
    monkeypatch.setenv("MCP_CONTROL_SERVER_URL", state.url)
    monkeypatch.setenv("MCP_CONFIG_CACHE_TTL_SEC", "120")
    monkeypatch.setenv("MCP_CONFIG_RETRY_BUDGET_SEC", "1")
    reset_config_cache_for_test()
    yield state
    reset_config_cache_for_test()
    server.shutdown()
    server.server_close()


def fetch(state, token="agent-tok"):
    return fetch_control_config_cached(state.url, token, SCHEMA, CTX, 5.0, _fetch_control_config)


def test_no_store_is_never_cached_and_a_revocation_is_seen_on_the_next_call(control):
    control.cache_control = ["no-store"]
    for _ in range(3):
        cfg = fetch(control)
        assert cfg == {"api_key": "secret"}
        assert type(cfg) is dict
    assert control.calls == 3, "nothing may be cached"

    control.revoked = True
    with pytest.raises(ControlError) as refused:
        fetch(control)
    assert refused.value.status == 403
    assert config_cache._cache == {}
    assert config_cache._inflight == {}


@pytest.mark.parametrize("cache_control", [[], ["max-age=60"]])
def test_caching_is_unchanged_without_no_store(control, cache_control):
    control.cache_control = cache_control
    for _ in range(3):
        assert fetch(control) == {"api_key": "secret"}
    assert control.calls == 1
    control.revoked = True
    assert fetch(control) == {"api_key": "secret"}


def test_callers_that_join_one_fetch_share_it_and_nothing_is_kept(control):
    control.cache_control = ["no-store"]
    control.release.clear()
    results = []

    def call():
        results.append(fetch(control))

    leader = threading.Thread(target=call)
    leader.start()
    assert control.received.wait(5)

    slot = config_cache._inflight[config_cache_key("agent-tok", SCHEMA, CTX)]
    joined = threading.Semaphore(0)
    wait, wake = slot.event.wait, slot.event.set
    still_in_flight_at_wake = []

    def counting_wait(*args):
        joined.release()
        return wait(*args)

    def checking_wake():
        still_in_flight_at_wake.append(bool(config_cache._inflight))
        wake()

    slot.event.wait = counting_wait
    slot.event.set = checking_wake

    followers = [threading.Thread(target=call) for _ in range(3)]
    for t in followers:
        t.start()
    for _ in followers:
        assert joined.acquire(timeout=5)
    control.release.set()
    for t in [leader, *followers]:
        t.join(5)

    assert results == [{"api_key": "secret"}] * 4
    assert control.calls == 1
    assert still_in_flight_at_wake == [False], "a caller arriving after the answer must not be able to join it"
    assert config_cache._cache == {}

    control.revoked = True
    with pytest.raises(ControlError):
        fetch(control)
    assert control.calls == 2


def test_a_no_store_answer_drops_an_older_entry(control):
    control.cache_control = ["no-store"]
    key = config_cache_key("agent-tok", SCHEMA, CTX)

    def fetch_while_another_answer_is_stored(*args):
        put_config_cache_entry(key, {"api_key": "older"})
        return _fetch_control_config(*args)

    cfg = fetch_control_config_cached(control.url, "agent-tok", SCHEMA, CTX, 5.0, fetch_while_another_answer_is_stored)
    assert cfg == {"api_key": "secret"}
    assert config_cache._cache == {}


def test_payload_reports_no_store(control):
    assert fetch_control_payload("agent-tok", SCHEMA, CTX).no_store is False
    control.cache_control = ["private", "No-Store"]
    assert fetch_control_payload("agent-tok", SCHEMA, CTX).no_store is True


@pytest.mark.parametrize(
    "value,want",
    [("", False), ("no-store", True), ("private, no-store", True), ("No-Cache", True), ("max-age=60", False)],
)
def test_control_no_store(value, want):
    headers = {"Cache-Control": value} if value else {}
    assert control_no_store(headers) is want
