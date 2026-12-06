"""ChatParam streaming: event order, tool loop, error propagation and non-stream regression."""
import json
import logging
from types import SimpleNamespace

import pytest
from openai.types.chat.chat_completion_message import ChatCompletionMessage

import games_ai.ai.chat_param as chat_param_module
from games_ai.ai.chat_param import ChatParam, message_to_json
from games_ai.ai.openai_api import ChatStreamDelta
from games_ai.core.config import plugin_config


class FakeServer:
    def __init__(self):
        self.logger = logging.getLogger("gamesai_stream_probe")

    def rtr(self, key, **kwargs):
        return key if not kwargs else key + "|" + json.dumps(kwargs, sort_keys=True)


class FakeSource:
    def __init__(self):
        self.shown = []

    def get_permission_level(self):
        return 3

    def reply(self, message, **kwargs):
        self.shown.append(str(message))


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(plugin_config, "all_ai", {"main": {
        "api_key": "probe-key", "base_url": "http://127.0.0.1:9/v1", "ai_model": "probe-model",
        "ai_name": "[AI]", "prompt": "probe prompt", "stream": {"include_usage": False},
    }})
    monkeypatch.setattr(plugin_config, "default_ai", "main")
    monkeypatch.setattr(plugin_config, "skills_description", {})
    monkeypatch.setattr(plugin_config, "debug_mode", False)
    monkeypatch.setattr(plugin_config, "allow_permission", 3)
    monkeypatch.setattr(plugin_config, "prefix", "[GamesAI]")
    server = FakeServer()
    server.logger.addHandler(logging.NullHandler())
    yield SimpleNamespace(server=server)


def make_param(env, monkeypatch):
    param = ChatParam(env.server, model_id="main")
    # no network is ever needed in these tests
    monkeypatch.setattr(param, "openai_client", object(), raising=False)
    return param


def test_stream_events_and_history(env, monkeypatch):
    param = make_param(env, monkeypatch)
    param.add_to_response_list("user", "hello")
    source = FakeSource()
    events = []

    def fake_stream(client, model, response_list, *, tools=None, extra_body=None, timeout=None,
                    include_usage="auto", on_delta=None):
        if on_delta:
            on_delta(ChatStreamDelta(kind="content", text="你"))
            on_delta(ChatStreamDelta(kind="content", text="好"))
            on_delta(ChatStreamDelta(kind="finish", finish_reason="stop"))
        return ChatCompletionMessage.model_validate({"role": "assistant", "content": "你好"}), \
            {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}

    monkeypatch.setattr(chat_param_module, "response_chat_stream", fake_stream)
    param.stream_response_ai(source, None, sink=events.append)

    kinds = [event.kind for event in events]
    assert kinds[0] == "round_start" and kinds[-2:] == ["round_end", "done"], kinds
    assert "".join(e.text for e in events if e.kind == "content_delta") == "你好"
    assert any(e.kind == "request_end" and e.usage for e in events), events
    assert source.shown == [], "streaming must not send the final text through source.reply"
    assert isinstance(param.response_list[-1], ChatCompletionMessage), param.response_list[-1]


def test_stream_tool_loop_and_tool_result_event(env, monkeypatch):
    param = make_param(env, monkeypatch)
    param.add_to_response_list("user", "use a tool")
    source = FakeSource()
    events = []
    calls = []

    class Handler:
        execute_in_hub = True

        def resolve_perm(self):
            return 0

    def fake_stream(client, model, response_list, *, tools=None, **kwargs):
        callback = kwargs.get("on_delta")
        calls.append(list(response_list))
        if len(calls) == 1:
            if callback:
                callback(ChatStreamDelta(kind="finish", finish_reason="tool_calls"))
            return ChatCompletionMessage.model_validate({
                "role": "assistant", "content": None,
                "tool_calls": [{"id": "call-1", "type": "function",
                                "function": {"name": "read_skills", "arguments": "{}"}}],
            }), None
        if callback:
            callback(ChatStreamDelta(kind="content", text="done"))
            callback(ChatStreamDelta(kind="finish", finish_reason="stop"))
        return ChatCompletionMessage.model_validate({"role": "assistant", "content": "done"}), None

    monkeypatch.setattr(chat_param_module, "response_chat_stream", fake_stream)
    monkeypatch.setattr(chat_param_module, "get_tool_handler", lambda name: Handler())
    monkeypatch.setattr(chat_param_module, "dispatch_tool_call",
                        lambda handler, source, prefix, name, args: ("tool-ok", True))
    param.stream_response_ai(source, None, sink=events.append)

    kinds = [event.kind for event in events]
    assert "tool_call" in kinds and "tool_result" in kinds, kinds
    result = [e for e in events if e.kind == "tool_result"][0]
    assert result.tool_name == "read_skills" and result.ok and result.result_chars == 7, result
    assert len(calls) == 2, "the tool round continued with a second request"


def test_stream_error_is_emitted_and_reraised(env, monkeypatch):
    param = make_param(env, monkeypatch)
    param.add_to_response_list("user", "hello")
    plugin_config.all_ai["main"]["stream"]["fallback_nonstream"] = False
    events = []

    def broken(*args, **kwargs):
        raise RuntimeError("provider down")

    monkeypatch.setattr(chat_param_module, "response_chat_stream", broken)
    with pytest.raises(RuntimeError):
        param.stream_response_ai(FakeSource(), None, sink=events.append)
    assert any(event.kind == "error" and "provider down" in event.error for event in events)


def test_non_stream_path_is_unchanged(env, monkeypatch):
    param = make_param(env, monkeypatch)
    param.add_to_response_list("user", "hello")
    source = FakeSource()

    def fake_chat(*args, **kwargs):
        return ChatCompletionMessage.model_validate({"role": "assistant", "content": "hi"}), \
            {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3}

    monkeypatch.setattr(chat_param_module, "response_chat", fake_chat)
    param.response_ai(source, None)

    assert source.shown == ["[AI]hi"], source.shown
    assert getattr(param.response_list[-1], "content", None) == "hi"

def test_stream_failure_before_first_chunk_falls_back_non_stream(env, monkeypatch):
    param = make_param(env, monkeypatch)
    param.add_to_response_list("user", "hello")
    events = []

    def broken_stream(*args, **kwargs):
        raise RuntimeError("stream not supported")

    def fake_chat(*args, **kwargs):
        return ChatCompletionMessage.model_validate({"role": "assistant", "content": "fallback"}), None

    monkeypatch.setattr(chat_param_module, "response_chat_stream", broken_stream)
    monkeypatch.setattr(chat_param_module, "response_chat", fake_chat)
    param.stream_response_ai(FakeSource(), None, sink=events.append)

    text = "".join(e.text for e in events if e.kind == "content_delta")
    assert text == "fallback", events
    assert not any(e.kind == "error" for e in events), events
    assert param.response_list[-1].content == "fallback"


def test_stream_failure_after_a_chunk_is_not_retried(env, monkeypatch):
    param = make_param(env, monkeypatch)
    param.add_to_response_list("user", "hello")
    events = []

    def broken_stream(*args, **kwargs):
        callback = kwargs.get("on_delta")
        if callback:
            callback(ChatStreamDelta(kind="content", text="partial"))
        raise RuntimeError("stream broke")

    monkeypatch.setattr(chat_param_module, "response_chat_stream", broken_stream)
    with pytest.raises(RuntimeError):
        param.stream_response_ai(FakeSource(), None, sink=events.append)
    assert any(e.kind == "error" for e in events), events

def test_old_history_without_reasoning_is_normalized_when_tools_are_sent(env, monkeypatch):
    param = make_param(env, monkeypatch)
    param.response_list.extend([
        {"role": "user", "content": "old question"},
        {"role": "assistant", "content": "old answer"},
        {"role": "user", "content": "new question"},
    ])
    captured = []

    def fake_stream(client, model, response_list, *, tools=None, **kwargs):
        captured.extend(response_list)
        callback = kwargs.get("on_delta")
        if callback:
            callback(ChatStreamDelta(kind="finish", finish_reason="stop"))
        return ChatCompletionMessage.model_validate({"role": "assistant", "content": "new"}), None

    monkeypatch.setattr(chat_param_module, "response_chat_stream", fake_stream)
    param.stream_response_ai(FakeSource(), None, sink=[])

    assistants = [m for m in captured if (m.get("role") if isinstance(m, dict) else None) == "assistant"]
    assert assistants, captured
    assert all(m.get("reasoning_content") == "" for m in assistants), assistants


def test_message_to_json_keeps_an_explicitly_empty_reasoning_content():
    data = message_to_json({"role": "assistant", "content": "x", "reasoning_content": ""})
    assert data["reasoning_content"] == ""
