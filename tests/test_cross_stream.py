"""The hub-side ai_request/ai_stream path, with a fake hub and a fake ChatParam."""
import threading
import time

import pytest

import games_ai.cluster.ai_stream as ai_stream
from games_ai.ai.streaming import StreamEvent


class FakeHub:
    name = "hub"
    peer_apps = {"peer": "games_ai_mcdr"}

    def __init__(self):
        self.events = []
        self.supports = True

    def peer_supports(self, name, feature):
        return self.supports

    def send_event(self, target, action, message="", data=None):
        self.events.append({"target": target, "action": action, "data": data or {}})
        return True


class FakeManager:
    is_server = True

    def __init__(self, hub):
        self.hub = hub


class FakeParam:
    def __init__(self):
        self.claimed = False
        self.stopped = False
        self.released = False
        self.user = None
        self.queued = []

    def forced_add_to_response_list(self, type, content):
        self.queued.append((type, content))

    def try_claim_round(self):
        if self.claimed:
            return False
        self.claimed = True
        return True

    def release_round(self):
        self.released = True
        self.claimed = False

    def get_model_id(self):
        return "probe-model"

    def request_stop(self):
        self.stopped = True

    def stream_response_ai(self, source, data, *, sink):
        sink(StreamEvent(kind="round_start", round=1, message_count=2, model="m"))
        sink(StreamEvent(kind="content_delta", round=1, text="hi"))
        source.reply("[AI] tool says hello")
        sink(StreamEvent(kind="request_end", round=1, finish_reason="stop",
                         usage={"prompt_tokens": 2, "completion_tokens": 1}))
        sink(StreamEvent(kind="done", round=1, rounds=1, ok=True))


@pytest.fixture
def env(monkeypatch):
    hub = FakeHub()
    manager = FakeManager(hub)
    saved = []
    params = {}

    def conversation_for(user):
        params.setdefault(user, FakeParam())
        return params[user]

    ai_stream.attach(
        server=object(),
        manager_of=lambda: manager,
        conversation_for=conversation_for,
        conversations_of=lambda: params,
        save_history=lambda user, param: saved.append((user, param)),
        public_data=lambda: None,
        resolve_permission=lambda data: int(data.get("permission") or 0),
        peer_access=lambda app: {"permission": 3},
    )
    yield hub, manager, saved, params
    ai_stream.stop_all()


def wait_for(predicate, timeout=3.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def test_request_is_acked_and_streamed_without_a_chunk_ack(env):
    hub, manager, saved, params = env
    data = {"user": "Steve", "content": "hello", "stream": True,
            "player": "Steve", "permission": 3}

    reply = ai_stream.handle_request("peer", data, "rid-1")

    assert reply["ok"] and reply["data"]["stream_id"].startswith("hub#"), reply
    stream_id = reply["data"]["stream_id"]
    assert wait_for(lambda: any(e["data"].get("kind") == "end" for e in hub.events)), hub.events
    kinds = [e["data"].get("kind") for e in hub.events]
    assert "round_start" in kinds and "content_delta" in kinds and "notice" in kinds, kinds
    end = [e for e in hub.events if e["data"].get("kind") == "end"][0]["data"]
    assert end["ok"] and end["stream_id"] == stream_id, end
    assert all(e["action"] == "ai_stream" for e in hub.events), hub.events
    assert saved and saved[0][0] == "Steve", saved
    assert params["Steve"].queued == [("user", "hello")], params["Steve"].queued


def test_request_content_is_queued_as_a_user_turn(env):
    hub, manager, saved, params = env

    reply = ai_stream.handle_request(
        "peer", {"user": "Steve", "content": "  hello  ", "stream": True}, "rid-2")

    assert reply["ok"], reply
    assert wait_for(lambda: params["Steve"].queued, 3), params
    assert params["Steve"].queued == [("user", "hello")], params["Steve"].queued


def test_busy_is_rejected_before_a_worker_starts(env):
    hub, manager, saved, params = env
    params["Steve"] = FakeParam()
    params["Steve"].claimed = True
    reply = ai_stream.handle_request("peer", {"user": "Steve", "content": "x", "stream": True})

    assert reply["ok"] is False and reply["error"] == "busy", reply
    assert hub.events == [], hub.events


def test_a_peer_without_the_feature_is_refused(env):
    hub, manager, saved, params = env
    hub.supports = False

    reply = ai_stream.handle_request("peer", {"user": "Steve", "content": "x", "stream": True})
    assert reply["ok"] is False and "ai_stream" in reply["error"], reply


def test_cancel_requests_the_round_to_stop(env):
    hub, manager, saved, params = env
    stop_seen = threading.Event()

    class BlockingParam(FakeParam):
        def stream_response_ai(self, source, data, *, sink):
            while not self.stopped:
                time.sleep(0.01)
            stop_seen.set()
            sink(StreamEvent(kind="done", ok=True, stopped=True))

    params["Steve"] = BlockingParam()
    reply = ai_stream.handle_request("peer", {"user": "Steve", "content": "x", "stream": True})
    stream_id = reply["data"]["stream_id"]
    cancel = ai_stream.handle_cancel("peer", {"stream_id": stream_id})

    assert cancel["ok"], cancel
    assert stop_seen.wait(3), "the worker saw request_stop"
    assert wait_for(lambda: not ai_stream._STREAMS, 3), ai_stream._STREAMS

def _attach_external(monkeypatch, access, resolve):
    hub = FakeHub()
    hub.peer_apps = {"panel": "web_panel"}
    manager = FakeManager(hub)
    params = {}

    def conversation_for(user):
        params.setdefault(user, FakeParam())
        return params[user]

    ai_stream.attach(
        server=object(),
        manager_of=lambda: manager,
        conversation_for=conversation_for,
        conversations_of=lambda: params,
        save_history=lambda user, param: None,
        public_data=lambda: None,
        resolve_permission=resolve,
        peer_access=lambda app: access,
    )
    return hub, params


def test_missing_peer_access_uses_the_players_hub_permission(monkeypatch):
    seen = []

    def resolve(data):
        seen.append((data.get("console"), data.get("player"), data.get("permission")))
        return min(int(data.get("permission") or 0), 2)

    _attach_external(monkeypatch, {}, resolve)
    try:
        # user is the identity; an external console claim does not become level 4
        value = ai_stream._effective_permission(
            "panel", {"user": "Steve", "player": "Bob", "console": True, "permission": 4})
        assert value == 2, value
        assert seen == [(False, "Steve", 4)], seen
        assert ai_stream._effective_permission(
            "panel", {"user": "Steve", "permission": 1}) == 1
    finally:
        ai_stream.stop_all()


def test_a_configured_peer_access_can_still_cap_the_level(monkeypatch):
    _attach_external(monkeypatch, {"ai": True, "permission": 1},
                     lambda data: min(int(data.get("permission") or 0), 4))
    try:
        assert ai_stream._effective_permission(
            "panel", {"user": "Steve", "permission": 4}) == 1
    finally:
        ai_stream.stop_all()

def test_an_explicit_ai_false_entry_still_refuses(monkeypatch):
    _attach_external(monkeypatch, {"ai": False, "permission": 3},
                     lambda data: int(data.get("permission") or 0))
    try:
        reply = ai_stream.handle_request(
            "panel", {"user": "Steve", "content": "hi", "stream": True}, "r1")
        assert reply["ok"] is False and "ai" in reply["error"], reply
    finally:
        ai_stream.stop_all()

def test_missing_peer_access_allows_an_external_ai_request(monkeypatch):
    hub, params = _attach_external(
        monkeypatch, {}, lambda data: min(int(data.get("permission") or 0), 2))
    try:
        reply = ai_stream.handle_request(
            "panel", {"user": "Steve", "content": "hi", "stream": True,
                      "permission": 2}, "r1")
        assert reply["ok"] and reply["data"]["stream_id"], reply
        assert wait_for(lambda: any(e["data"].get("kind") == "end" for e in hub.events)), hub.events
    finally:
        ai_stream.stop_all()
