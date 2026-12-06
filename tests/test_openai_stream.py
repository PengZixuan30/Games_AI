"""Tests for the L1 streaming adapter in :mod:`games_ai.ai.openai_api`.

Every test uses a real ``OpenAI`` client (so the isinstance check and the SDK's own model
validation are exercised) but replaces ``client.chat.completions.create`` with a fake that
returns a context-manager stream. Nothing opens a socket.
"""
import httpx2
import pytest
from openai import BadRequestError, OpenAI
from openai.types.chat.chat_completion import ChatCompletion
from openai.types.chat.chat_completion_chunk import ChatCompletionChunk

from games_ai.ai.openai_api import (ChatStreamDelta, response_chat,
                                   response_chat_stream)

BASE_URL = "http://127.0.0.1:9/v1"


@pytest.fixture
def client():
    # Port 9 (discard) on localhost is guaranteed unreachable; create() is always faked, so no
    # request is ever made. max_retries=0 keeps that true even if a test forgets.
    return OpenAI(api_key="test", base_url=BASE_URL, max_retries=0)


class FakeStream:
    """The subset of ``openai.Stream`` this adapter may use: context manager + iteration."""

    def __init__(self, chunks):
        self.chunks = list(chunks)
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.closed = True
        return False

    def __iter__(self):
        return iter(self.chunks)


class RaisingStream(FakeStream):
    """A stream whose iteration fails before producing any chunk."""

    def __init__(self, error):
        super().__init__([])
        self.error = error

    def __iter__(self):
        raise self.error


class PartialFailureStream(FakeStream):
    """A stream that produces some chunks and then fails mid-answer."""

    def __init__(self, chunks, error):
        super().__init__(chunks)
        self.error = error

    def __iter__(self):
        yield from self.chunks
        raise self.error


def choice(delta, finish_reason=None, index=0):
    return {"delta": delta, "finish_reason": finish_reason, "index": index}


def chunk(choices, usage=None):
    payload = {
        "id": "chatcmpl-test",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "test-model",
        "choices": choices,
    }
    if usage is not None:
        payload["usage"] = usage
    return ChatCompletionChunk.model_validate(payload)


def bad_request():
    request = httpx2.Request("POST", BASE_URL + "/chat/completions")
    response = httpx2.Response(400, request=request,
                               json={"error": {"message": "stream_options unsupported"}})
    body = {"error": {"message": "stream_options unsupported"}}
    return BadRequestError("stream_options unsupported", response=response, body=body)


def install_create(monkeypatch, client, results):
    """Replace create(); each call pops one result (a stream, or an exception to raise)."""
    calls = []
    queue = list(results)

    def create(**kwargs):
        calls.append(kwargs)
        assert queue, "create() was called more times than the test provided results"
        result = queue.pop(0)
        if isinstance(result, BaseException):
            raise result
        return result

    monkeypatch.setattr(client.chat.completions, "create", create)
    return calls


def test_content_is_aggregated_and_emitted_as_deltas(client, monkeypatch):
    messages = [{"role": "user", "content": "hi"}]
    tools = [{"type": "function",
              "function": {"name": "lookup", "parameters": {"type": "object"}}}]
    stream = FakeStream([
        chunk([choice({"role": "assistant", "content": "Hel"})]),
        chunk([choice({"content": "lo"})]),
        chunk([choice({}, finish_reason="stop")]),
    ])
    calls = install_create(monkeypatch, client, [stream])
    deltas = []

    message, usage = response_chat_stream(
        client, "test-model", messages,
        tools=tools, extra_body={"foo": "bar"}, timeout=12.5, on_delta=deltas.append,
    )

    assert message.role == "assistant"
    assert message.content == "Hello"
    assert usage is None
    content_deltas = [d for d in deltas if d.kind == "content"]
    assert [d.text for d in content_deltas] == ["Hel", "lo"]
    assert [d.index for d in content_deltas] == [0, 0]
    assert [d.finish_reason for d in deltas if d.kind == "finish"] == ["stop"]

    assert len(calls) == 1
    assert calls[0]["model"] == "test-model"
    assert calls[0]["messages"] == messages
    assert calls[0]["tools"] == tools
    assert calls[0]["extra_body"] == {"foo": "bar"}
    assert calls[0]["timeout"] == 12.5
    assert calls[0]["stream"] is True
    assert calls[0]["stream_options"] == {"include_usage": True}


def test_fragmented_tool_calls_are_aggregated_by_index(client, monkeypatch):
    fragments = [
        chunk([choice({"tool_calls": [
            {"index": 0, "id": "call_a", "type": "function",
             "function": {"name": "lookup", "arguments": '{"a"'}},
        ]})]),
        chunk([choice({"tool_calls": [
            {"index": 0, "function": {"arguments": ":1}"}},
        ]})]),
        chunk([choice({"tool_calls": [
            {"index": 1, "id": "call_b", "type": "function",
             "function": {"name": "search", "arguments": '{"q":"x"}'}},
        ]})]),
        chunk([choice({}, finish_reason="tool_calls")]),
    ]
    install_create(monkeypatch, client, [FakeStream(fragments)])
    deltas = []

    message, usage = response_chat_stream(
        client, "test-model", [{"role": "user", "content": "go"}],
        on_delta=deltas.append,
    )

    assert usage is None
    assert message.content == ""
    assert message.tool_calls is not None
    assert [tc.id for tc in message.tool_calls] == ["call_a", "call_b"]
    assert [tc.type for tc in message.tool_calls] == ["function", "function"]
    assert [tc.function.name for tc in message.tool_calls] == ["lookup", "search"]
    assert [tc.function.arguments for tc in message.tool_calls] == ['{"a":1}', '{"q":"x"}']

    tool_deltas = [d for d in deltas if d.kind == "tool_call"]
    assert [d.index for d in tool_deltas] == [0, 0, 1]
    assert [d.arguments_delta for d in tool_deltas] == ['{"a"', ":1}", '{"q":"x"}']
    assert [d.tool_call_id for d in tool_deltas] == ["call_a", None, "call_b"]
    assert [d.tool_name for d in tool_deltas] == ["lookup", None, "search"]


def test_usage_on_empty_choices_chunk_is_returned_and_emitted(client, monkeypatch):
    first_usage = {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}
    last_usage = {"prompt_tokens": 4, "completion_tokens": 3, "total_tokens": 7}
    stream = FakeStream([
        chunk([choice({"content": "ok"})]),
        chunk([], usage=first_usage),
        chunk([], usage=last_usage),
    ])
    install_create(monkeypatch, client, [stream])
    deltas = []

    message, usage = response_chat_stream(
        client, "test-model", [{"role": "user", "content": "hi"}],
        on_delta=deltas.append,
    )

    assert message.content == "ok"
    assert usage is not None
    assert usage["prompt_tokens"] == 4 and usage["completion_tokens"] == 3
    assert usage["total_tokens"] == 7, "the last usage dict wins"
    usage_deltas = [d for d in deltas if d.kind == "usage"]
    assert [d.usage["total_tokens"] for d in usage_deltas] == [5, 7]
    assert usage_deltas[-1].usage == usage, "the callback sees the same parsed dict"


def test_reasoning_content_is_preserved_and_emitted(client, monkeypatch):
    stream = FakeStream([
        chunk([choice({"reasoning_content": "Let me "})]),
        chunk([choice({"reasoning_content": "think."})]),
        chunk([choice({"content": "42"})]),
        chunk([choice({}, finish_reason="stop")]),
    ])
    install_create(monkeypatch, client, [stream])
    deltas = []

    message, usage = response_chat_stream(
        client, "test-model", [{"role": "user", "content": "what?"}],
        on_delta=deltas.append,
    )

    assert getattr(message, "reasoning_content", None) == "Let me think."
    assert message.model_dump().get("reasoning_content") == "Let me think."
    assert message.content == "42"
    assert usage is None
    reasoning_deltas = [d for d in deltas if d.kind == "reasoning"]
    assert [d.text for d in reasoning_deltas] == ["Let me ", "think."]


def test_auto_usage_retries_without_stream_options_after_400(client, monkeypatch):
    stream = FakeStream([chunk([choice({"content": "ok"})])])
    calls = install_create(monkeypatch, client, [bad_request(), stream])

    message, usage = response_chat_stream(
        client, "test-model", [{"role": "user", "content": "hi"}],
        include_usage="auto",
    )

    assert message.content == "ok"
    assert usage is None
    assert len(calls) == 2, "exactly one retry"
    assert calls[0]["stream_options"] == {"include_usage": True}
    assert "stream_options" not in calls[1], "the retry does not ask for usage again"
    assert calls[1]["stream"] is True


def test_auto_usage_retries_when_400_arrives_while_opening_the_stream(client, monkeypatch):
    first = RaisingStream(bad_request())
    second = FakeStream([chunk([choice({"content": "ok"})])])
    calls = install_create(monkeypatch, client, [first, second])

    message, _usage = response_chat_stream(
        client, "test-model", [{"role": "user", "content": "hi"}],
        include_usage="auto",
    )

    assert message.content == "ok"
    assert len(calls) == 2
    assert first.closed is True, "the failed attempt's stream is closed"
    assert "stream_options" not in calls[1]


def test_include_usage_true_does_not_retry_on_400(client, monkeypatch):
    calls = install_create(monkeypatch, client, [bad_request()])

    with pytest.raises(BadRequestError):
        response_chat_stream(
            client, "test-model", [{"role": "user", "content": "hi"}],
            include_usage=True,
        )

    assert len(calls) == 1, "True is an explicit demand, not a capability probe"
    assert calls[0]["stream_options"] == {"include_usage": True}


def test_include_usage_false_never_sends_stream_options(client, monkeypatch):
    stream = FakeStream([chunk([choice({"content": "ok"})])])
    calls = install_create(monkeypatch, client, [stream])

    message, usage = response_chat_stream(
        client, "test-model", [{"role": "user", "content": "hi"}],
        include_usage=False,
    )

    assert message.content == "ok"
    assert usage is None
    assert "stream_options" not in calls[0]


def test_empty_stream_returns_an_empty_message(client, monkeypatch):
    stream = FakeStream([])
    install_create(monkeypatch, client, [stream])
    deltas = []

    message, usage = response_chat_stream(
        client, "test-model", [{"role": "user", "content": "hi"}],
        on_delta=deltas.append,
    )

    assert message.role == "assistant"
    assert message.content == ""
    assert message.tool_calls is None
    assert usage is None
    assert deltas == []
    assert stream.closed is True


def test_do_not_retry_after_the_first_chunk(client, monkeypatch):
    stream = PartialFailureStream([chunk([choice({"content": "partial"})])], bad_request())
    calls = install_create(monkeypatch, client, [stream])

    with pytest.raises(BadRequestError):
        response_chat_stream(
            client, "test-model", [{"role": "user", "content": "hi"}],
            include_usage="auto",
        )

    assert len(calls) == 1, "a retry here would duplicate the answer"
    assert stream.closed is True


def test_on_delta_errors_close_the_stream_and_propagate(client, monkeypatch):
    stream = FakeStream([chunk([choice({"content": "a"})])])
    calls = install_create(monkeypatch, client, [stream])

    def exploding_sink(_delta: ChatStreamDelta):
        raise RuntimeError("sink boom")

    with pytest.raises(RuntimeError, match="sink boom"):
        response_chat_stream(
            client, "test-model", [{"role": "user", "content": "hi"}],
            on_delta=exploding_sink,
        )

    assert stream.closed is True, "the context manager closes the provider stream"
    assert len(calls) == 1


def test_response_chat_still_works_unchanged(client, monkeypatch):
    completion = ChatCompletion.model_validate({
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "created": 1,
        "model": "test-model",
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": "still works"},
            "finish_reason": "stop",
        }],
        "usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3},
    })
    calls = install_create(monkeypatch, client, [completion])

    message, usage = response_chat(client, "test-model", [{"role": "user", "content": "hi"}])

    assert message.content == "still works"
    assert usage is not None and usage["total_tokens"] == 3
    assert calls[0]["stream"] is False
    assert "stream_options" not in calls[0]

def test_tools_without_reasoning_keep_an_empty_reasoning_content(client, monkeypatch):
    tools = [{"type": "function",
              "function": {"name": "lookup", "parameters": {"type": "object"}}}]
    stream = FakeStream([
        chunk([choice({"tool_calls": [
            {"index": 0, "id": "call_a", "type": "function",
             "function": {"name": "lookup", "arguments": "{}"}},
        ]})]),
        chunk([choice({}, finish_reason="tool_calls")]),
    ])
    install_create(monkeypatch, client, [stream])

    message, _usage = response_chat_stream(
        client, "test-model", [{"role": "user", "content": "go"}], tools=tools)

    assert message.tool_calls is not None
    assert getattr(message, "reasoning_content", None) == "", message.model_dump()
    assert message.model_dump().get("reasoning_content") == ""
