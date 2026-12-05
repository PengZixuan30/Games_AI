"""The stored-conversation read model: metadata listing, views, permissions and chunking."""
import json
import os
from types import SimpleNamespace

import pytest

from games_ai.ai.session_service import (HISTORY_FORMAT, Principal, SessionService,
                                          MAX_SESSION_BYTES)
from games_ai.core.database import ChatHistoryStore


class Config:
    all_ai = {"main": {"ai_name": "[AI]"}, "other": {"ai_name": "[Other]"}}
    default_ai = "main"
    allow_permission = 3
    websocket_peer_access = {}


def payload(user="Steve", extra_messages=None):
    messages = [
        {"role": "system", "content": "you are a test"},
        {"role": "user", "content": "hello " + user},
        {"role": "assistant", "content": "hi " + user},
    ]
    if extra_messages:
        messages.extend(extra_messages)
    return json.dumps({"messages": messages, "queue": [],
                       "totals": {"prompt": 10}, "usage": {},
                       "last_compress": None, "rounds_since_time": 2})


@pytest.fixture
def store(tmp_path):
    item = ChatHistoryStore(os.path.join(str(tmp_path), "sessions.db"))
    item.save("Steve", HISTORY_FORMAT, "main", 100, 2, payload("Steve"))
    item.save("Bob", HISTORY_FORMAT, "other", 200, 0, payload("Bob"))
    yield item
    item.close()


@pytest.fixture
def service(store):
    return SessionService(store_of=lambda: store, conversations=lambda: {},
                          frozen=lambda: False, config=Config())


def names(result):
    return [item["user"] for item in result["sessions"]]


def test_list_metadata_and_order(service):
    result = service.list(Principal("plugin", "test"))

    assert result["ok"] and names(result) == ["Bob", "Steve"], result
    assert all("payload" not in item for item in result["sessions"]), result
    assert result["sessions"][1]["messages"] == 3, result
    assert result["sessions"][1]["format"] == HISTORY_FORMAT


def test_get_raw_and_transcript(service):
    plugin = Principal("plugin", "test")
    raw = service.get(plugin, "Steve", view="raw")
    transcript = service.get(plugin, "Steve", view="transcript")

    assert raw["ok"] and raw["session"]["messages"][1]["content"] == "hello Steve", raw
    assert "totals" in raw["session"], raw
    assert transcript["ok"] and "totals" not in transcript["session"], transcript
    assert [m["role"] for m in transcript["session"]["messages"]] == \
        ["system", "user", "assistant"], transcript


def test_not_found_and_invalid_view(service):
    assert service.get(Principal("plugin", "test"), "Nobody")["error"] == "not_found"
    assert service.get(Principal("plugin", "test"), "Steve", view="bogus")["error"] == \
        "invalid_view"


def test_player_can_read_own_and_permitted_other_transcript(service):
    steve = Principal("player", "Steve", permission=3)

    assert service.get(steve, "Steve")["ok"]
    assert service.get(steve, "Steve", view="raw")["ok"]
    assert service.get(steve, "Bob")["ok"]
    assert service.get(steve, "Bob", view="raw")["error"] == "permission_denied"


def test_player_without_permission_cannot_read_other(service):
    bob = Principal("player", "Bob", permission=1)

    assert service.get(bob, "Steve")["error"] == "permission_denied"


def test_external_defaults_to_all_only(service):
    app = Principal("external", "panel", external_app="panel")

    assert service.list(app)["ok"] and names(service.list(app)) == ["Bob", "Steve"]
    assert service.get(app, "Steve")["ok"]
    assert service.get(app, "Steve", view="raw")["error"] == "permission_denied"


def test_external_raw_and_none_are_configurable(store):
    config = Config()
    config.websocket_peer_access = {
        "reader": {"sessions": "all", "raw": True},
        "blocked": {"sessions": "none"},
    }
    service = SessionService(store_of=lambda: store, conversations=lambda: {},
                             frozen=lambda: False, config=config)

    assert service.get(Principal("external", "reader", external_app="reader"),
                       "Steve", view="raw")["ok"]
    blocked = Principal("external", "blocked", external_app="blocked")
    assert service.list(blocked)["error"] == "permission_denied"
    assert service.get(blocked, "Steve")["error"] == "permission_denied"


def test_chunked_stream_round_trip(service, store):
    store.save("Big", HISTORY_FORMAT, "main", 300, 0,
               json.dumps({"messages": [{"role": "user", "content": "x" * 5000}],
                           "queue": [], "rounds_since_time": 0}))
    stream = service.open_stream(Principal("plugin", "test"), "Big", view="raw",
                                 chunk_chars=1024)

    assert stream.chunks > 1
    text = "".join(chunk for _, chunk in stream.iter_chunks())
    import hashlib
    assert hashlib.sha256(text.encode()).hexdigest() == stream.sha256
    parsed = json.loads(text)
    assert parsed["session"]["messages"][0]["content"] == "x" * 5000


def test_live_snapshot_is_used_when_asked(store):
    class Live:
        def session_snapshot(self):
            return {"record": {"messages": [{"role": "user", "content": "live"}],
                               "queue": [], "rounds_since_time": 1},
                    "live": True, "in_round": True, "model_id": "main"}

    service = SessionService(store_of=lambda: store, conversations=lambda: {"Steve": Live()},
                             frozen=lambda: False, config=Config())
    result = service.get(Principal("plugin", "test"), "Steve")

    assert result["ok"] and result["summary"]["live"], result
    assert result["session"]["messages"][0]["content"] == "live", result
