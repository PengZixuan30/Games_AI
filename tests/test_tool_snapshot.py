"""The per-conversation tool snapshot and its change note."""
import json
import logging
from types import SimpleNamespace

import pytest

import games_ai.ai.chat_param as chat_param_module
from games_ai.ai.chat_param import ChatParam
from games_ai.core.config import plugin_config


class FakeServer:
    def __init__(self):
        self.logger = logging.getLogger("gamesai_tool_snapshot_probe")

    def rtr(self, key, **kwargs):
        return key if not kwargs else key + "|" + json.dumps(kwargs, sort_keys=True)


class FakeSource:
    def get_permission_level(self):
        return 3

    def reply(self, message, **kwargs):
        pass


def schema(name, description="desc"):
    return {"type": "function", "function": {"name": name, "description": description,
                                              "parameters": {"type": "object", "properties": {}}}}


@pytest.fixture
def param(monkeypatch, tmp_path):
    server = FakeServer()
    server.logger.addHandler(logging.NullHandler())
    monkeypatch.setattr(plugin_config, "all_ai", {"main": {
        "api_key": "k", "base_url": "http://127.0.0.1:9/v1", "ai_model": "m",
        "ai_name": "[AI]", "prompt": "p", "stream": {"include_usage": False},
    }})
    monkeypatch.setattr(plugin_config, "default_ai", "main")
    monkeypatch.setattr(plugin_config, "skills_description", {})
    monkeypatch.setattr(plugin_config, "debug_mode", False)
    monkeypatch.setattr(plugin_config, "allow_permission", 3)
    item = ChatParam(server, model_id="main")
    monkeypatch.setattr(item, "openai_client", object(), raising=False)
    return item


def notes(item):
    return [m.get("content") for m in item.response_list
            if isinstance(m, dict) and str(m.get("content") or "").startswith(
                "Tool inventory changed")]


def test_legacy_record_starts_silently_and_persists(param):
    param.add_to_response_list("user", "question")
    param._sync_tool_inventory([schema("read_skills"), schema("get_player_position")],
                               FakeSource())
    assert param._tools_snapshot is not None and len(param._tools_snapshot) == 2
    assert notes(param) == []

    record = param.to_record()
    other = ChatParam(param.server, model_id="main")
    other.restore(record)
    assert other._tools_snapshot == param._tools_snapshot

    legacy = dict(record)
    legacy.pop("tools_snapshot", None)
    fresh = ChatParam(param.server, model_id="main")
    fresh.restore(legacy)
    assert fresh._tools_snapshot is None
    fresh._sync_tool_inventory([schema("read_skills")], FakeSource())
    assert notes(fresh) == [], "an old record must not announce every tool as new"


def test_added_removed_and_changed_are_reported(param):
    source = FakeSource()
    param.add_to_response_list("user", "question")
    param._sync_tool_inventory([schema("read_skills"), schema("get_player_position")], source)

    param._sync_tool_inventory([schema("read_skills"), schema("get_player_position"),
                                schema("calculator")], source)
    text = "\n".join(notes(param))
    assert "Added: calculator" in text, notes(param)
    assert len(param._tools_snapshot) == 3

    param._sync_tool_inventory([schema("get_player_position")], source)
    text = "\n".join(notes(param))
    assert "Removed: read_skills" in text, notes(param)
    assert "calculator" not in param._tools_snapshot

    param._sync_tool_inventory([schema("get_player_position", "new description")], source)
    text = "\n".join(notes(param))
    assert "Changed: get_player_position" in text, notes(param)


def test_unfinished_tool_group_defers_the_note(param):
    source = FakeSource()
    param.add_to_response_list("user", "question")
    param._sync_tool_inventory([schema("read_skills")], source)
    before = list(param.response_list)
    param.add_to_response_list("assistant", "", args={"tool_calls": [{
        "id": "call-1", "type": "function",
        "function": {"name": "read_skills", "arguments": "{}"},
    }]})
    param._sync_tool_inventory([schema("read_skills"), schema("calculator")], source)

    assert notes(param) == [], "no user note may sit between tool_calls and tool results"
    assert param._tools_snapshot is not None and "calculator" not in param._tools_snapshot
    assert len(param.response_list) == len(before) + 1


def test_hash_is_order_independent_and_message_is_capped(param):
    from games_ai.ai.games_ai_tool import tool_inventory

    one = tool_inventory([{"function": {"name": "read_skills", "description": "d"},
                           "type": "function"}])
    two = tool_inventory([{"type": "function",
                           "function": {"description": "d", "name": "read_skills"}}])
    assert one["read_skills"]["hash"] == two["read_skills"]["hash"]

    current = {f"tool{i}": {"hash": str(i), "description": "d" * 500, "origin": "hub"}
               for i in range(30)}
    message = param._tool_change_message(current, list(current), [], [])
    assert "... and 10 more." in message
