"""CrossServer session RPC: hub replies, chunked get and the client-node proxy."""
import hashlib
import json
import threading
import time

import pytest

import games_ai.cluster.session_rpc as session_rpc
from games_ai.ai.session_service import Principal


class FakeHub:
    name = "hub"
    peer_apps = {"node": "games_ai_mcdr", "panel": "web_panel"}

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
    is_client = False
    connected = False

    def __init__(self, hub):
        self.hub = hub

    def send_to_hub(self, action, message="", data=None, *, wait=False, timeout=5.0):
        raise AssertionError("the node proxy must not be used by this test")


def text_of(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class FakeStream:
    def __init__(self, text):
        self.text = text
        self.sha256 = hashlib.sha256(text.encode()).hexdigest()
        self.size = len(text.encode())
        self.chunks = 2
        self.user = "Steve"
        self.view = "raw"

    def iter_chunks(self):
        half = max(1, len(self.text) // 2)
        yield 0, self.text[:half]
        yield half, self.text[half:]

    def cancel(self):
        pass


class FakeService:
    def __init__(self):
        self.get_result = None
        self.stream_text = ""

    def list(self, principal, **kwargs):
        return {"ok": True, "sessions": [{"user": "Steve"}], "total": 1, "next_offset": None}

    def get(self, principal, user, *, view="transcript"):
        return self.get_result

    def open_stream(self, principal, user, *, view="raw", chunk_chars=32768):
        return FakeStream(self.stream_text)


def wait_for(predicate, timeout=3.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


@pytest.fixture
def hub_env():
    hub = FakeHub()
    manager = FakeManager(hub)
    service = FakeService()
    session_rpc.attach(service_of=lambda: service, manager_of=lambda: manager,
                       server=object(), resolve_permission=lambda data: 3)
    yield hub, manager, service
    session_rpc.stop_all()


def test_list_and_inline_get(hub_env):
    hub, manager, service = hub_env
    listed = session_rpc.handle("session_list", "node", {"player": "Steve", "permission": 3})
    assert listed["ok"] and listed["data"]["total"] == 1, listed

    service.get_result = {"ok": True, "user": "Steve", "view": "transcript",
                          "size": 10, "session": {"messages": []}}
    inline = session_rpc.handle("session_get", "node",
                                {"player": "Steve", "permission": 3, "user": "Steve",
                                 "inline": True, "max_bytes": 100})
    assert inline["ok"] and inline["data"]["session"] == {"messages": []}, inline


def test_large_get_streams_chunks_and_end(hub_env):
    hub, manager, service = hub_env
    service.stream_text = json.dumps({"summary": {"user": "Steve"}, "session": {"x": "y" * 1000}})
    reply = session_rpc.handle("session_get", "node",
                               {"player": "Steve", "permission": 3, "user": "Steve",
                                "inline": False, "view": "raw"})

    assert reply["ok"] and reply["data"]["stream_id"], reply
    assert wait_for(lambda: any(e["action"] == "session_end" for e in hub.events), 3), hub.events
    chunks = [e for e in hub.events if e["data"].get("kind") == "chunk"]
    joined = "".join(e["data"]["text"] for e in sorted(chunks, key=lambda e: e["data"]["seq"]))
    assert joined == service.stream_text, joined
    end = [e for e in hub.events if e["action"] == "session_end"][0]["data"]
    assert end["ok"] and end["sha256"] == hashlib.sha256(joined.encode()).hexdigest(), end


class ProxyManager:
    is_server = False
    is_client = True
    connected = True

    def __init__(self):
        self.hub = None
        self.text = json.dumps({"summary": {"user": "Steve"}, "session": {"m": "x"}})

    def send_to_hub(self, action, message="", data=None, *, wait=False, timeout=5.0):
        data = data or {}
        if action == "session_list":
            return {"ok": True, "data": {"ok": True, "sessions": [], "total": 0,
                                          "next_offset": None}}
        if action == "session_get" and data.get("inline"):
            return {"ok": False, "error": "too_large", "data": {"size": 999999}}
        if action == "session_get":
            stream_id = "hub#proxy"
            text = self.text
            sha = hashlib.sha256(text.encode()).hexdigest()

            def emit():
                session_rpc.handle_event({"action": "session_chunk", "data": {
                    "stream_id": stream_id, "kind": "start", "sha256": sha}})
                session_rpc.handle_event({"action": "session_chunk", "data": {
                    "stream_id": stream_id, "kind": "chunk", "seq": 1, "text": text}})
                session_rpc.handle_event({"action": "session_end", "data": {
                    "stream_id": stream_id, "ok": True, "sha256": sha}})

            threading.Thread(target=emit, daemon=True).start()
            return {"ok": True, "data": {"stream_id": stream_id}}
        raise AssertionError(action)


def test_client_proxy_reassembles_a_streamed_get():
    manager = ProxyManager()
    session_rpc.attach(service_of=lambda: None, manager_of=lambda: manager, server=object())
    proxy = session_rpc.proxy()
    result = proxy.get(Principal("plugin", "test"), "Steve", view="raw")

    assert result["ok"] and result["session"] == {"m": "x"}, result
