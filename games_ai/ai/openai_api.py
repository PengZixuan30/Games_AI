import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from openai import APIStatusError, BadRequestError, OpenAI
from openai.types.chat.chat_completion_message import ChatCompletionMessage
from openai.types.chat.chat_completion import ChatCompletion
from openai.types.chat.chat_completion_chunk import ChatCompletionChunk
from openai import Stream


@dataclass(frozen=True)
class ChatStreamDelta:
    """One fragment of a streamed chat completion, as the provider sent it.

    ``kind`` says which aggregation state the fragment belongs to; the remaining fields carry
    only the data that kind uses (``text`` for content/reasoning, the tool-call fields for
    ``tool_call``, ``finish_reason`` for ``finish`` and ``usage`` for ``usage``).
    """

    kind: Literal["content", "reasoning", "tool_call", "finish", "usage"]
    text: str = ""
    index: int = 0
    tool_call_id: str | None = None
    tool_name: str | None = None
    arguments_delta: str = ""
    finish_reason: str | None = None
    usage: dict | None = None


class _MCDRBridgeHandler(logging.Handler):

    def __init__(self, mcdr_logger: logging.Logger):
        super().__init__()
        self._mcdr = mcdr_logger

    def emit(self, record: logging.LogRecord):
        msg = self.format(record)
        lvl = record.levelno
        if lvl >= logging.ERROR:
            self._mcdr.error(msg)
        elif lvl >= logging.WARNING:
            self._mcdr.warning(msg)
        elif lvl >= logging.INFO:
            self._mcdr.info(msg)
        else:
            self._mcdr.debug(msg)


_openai_bridge_setup_done = False


def http_logger_names() -> list[str]:
    """Every logger the OpenAI SDK may write its HTTP traffic to.

    The SDK's HTTP dependency gets renamed from time to time -- ``httpx`` in the 1.x SDKs,
    ``httpx2`` in the 2.x/3.x ones -- and a hardcoded list is exactly how
    ``INFO:httpx2:HTTP Request: ...`` ended up printed by the root logger instead of the
    MCDR console. The names are therefore read from the installed SDK's own metadata, with
    the known ones kept as a fallback for the import-shadowing case.
    """
    names = {"openai", "httpx", "httpx2", "httpcore", "httpcore2"}
    try:
        from importlib.metadata import requires
        for requirement in requires("openai") or []:
            dependency = requirement.split(";")[0].split()[0].strip().lower()
            if dependency.startswith(("httpx", "httpcore")):
                names.add(dependency)
    except Exception:
        pass
    return sorted(names)


def setup_openai_logging(mcdr_logger: logging.Logger, level=logging.INFO):
    global _openai_bridge_setup_done
    if _openai_bridge_setup_done:
        return
    _openai_bridge_setup_done = True

    fmt = logging.Formatter("[OpenAI] %(message)s")
    handler = _MCDRBridgeHandler(mcdr_logger)
    handler.setFormatter(fmt)
    handler.setLevel(level)

    bridged = []
    for name in http_logger_names():
        lg = logging.getLogger(name)
        lg.setLevel(level)
        lg.handlers.clear()
        # propagate=False is what keeps the record from reaching the root logger, where it
        # would be printed a second time in a plain "LEVEL:name:message" format.
        lg.propagate = False
        lg.addHandler(handler)
        bridged.append(name)

    mcdr_logger.info("[OpenAI] Logging bridge enabled (level=%s, loggers=%s)",
                     logging.getLevelName(level), ", ".join(bridged))


def response_chat(
    client: OpenAI,
    model: str,
    response_list: list,
    *,
    tools = None,
    extra_body = None,
    timeout: float | None = None,
) -> tuple[ChatCompletionMessage, dict | None]:
    """
    Send one chat completion request.

    :return: ``(message, usage)`` — ``usage`` is the raw provider usage dict
             (``prompt_tokens`` / ``completion_tokens`` / ``total_tokens`` / cache fields)
             or ``None`` when the provider did not report it. The usage is used for
             context management (calibration and window triggers).
    """
    if not isinstance(client, OpenAI):
        raise TypeError("Must pass in OpenAI object")
    if not isinstance(model, str):
        raise TypeError("Model must be string")

    kwargs = dict(
        model=model,
        messages=response_list,
        tools=tools,
        extra_body=extra_body,
        stream=False,
    )
    if timeout is not None:
        kwargs["timeout"] = timeout

    response: ChatCompletion = client.chat.completions.create(**kwargs)

    if not isinstance(response, ChatCompletion):
        raise TypeError("Response type was error")

    usage: dict | None = None
    if response.usage is not None:
        try:
            usage = response.usage.model_dump()
        except AttributeError:
            usage = dict(response.usage)
    return response.choices[0].message, usage


def _usage_dict(usage) -> dict | None:
    """The raw provider usage dict, whether the SDK gave us a model or a plain mapping."""
    if usage is None:
        return None
    try:
        return usage.model_dump()
    except AttributeError:
        return dict(usage)


def _is_status_400(exc: APIStatusError) -> bool:
    """True for the 400 the ``stream_options`` capability probe is allowed to recover from."""
    return isinstance(exc, BadRequestError) or getattr(exc, "status_code", None) == 400


def response_chat_stream(
    client: OpenAI,
    model: str,
    response_list: list,
    *,
    tools=None,
    extra_body=None,
    timeout: float | None = None,
    include_usage: bool | Literal["auto"] = "auto",
    on_delta: Callable[[ChatStreamDelta], None] | None = None,
) -> tuple[ChatCompletionMessage, dict | None]:
    """Send one streamed chat completion request and rebuild the whole answer from its chunks.

    The final message and usage match :func:`response_chat`, so callers can share their handling
    of the result; ``on_delta`` additionally receives one :class:`ChatStreamDelta` per fragment
    so a caller can render the answer while it is being generated.

    ``include_usage`` controls the provider's usage report:

    * ``True`` -- ask for it with ``stream_options={"include_usage": True}``;
    * ``"auto"`` -- try to ask for it, but if the provider rejects ``stream_options`` with a 400
      before sending any chunk, retry the request once without it (usage is then ``None``);
    * ``False`` -- never send ``stream_options``.

    A failure after the first chunk is never retried: re-requesting then would produce a second
    answer. If ``on_delta`` raises, the stream is closed by its context manager and the exception
    propagates unchanged.
    """
    if not isinstance(client, OpenAI):
        raise TypeError("Must pass in OpenAI object")
    if not isinstance(model, str):
        raise TypeError("Model must be string")
    if include_usage is not True and include_usage is not False and include_usage != "auto":
        raise ValueError("include_usage must be True, False or 'auto'")

    kwargs = dict(
        model=model,
        messages=response_list,
        tools=tools,
        extra_body=extra_body,
        stream=True,
    )
    if timeout is not None:
        kwargs["timeout"] = timeout

    # Each delta kind is accumulated independently; the final message is built from these.
    content_parts: list[str] = []
    reasoning_parts: list[str] = []
    tool_calls_by_index: dict[int, dict] = {}
    usage: dict | None = None

    want_stream_options = include_usage is True or include_usage == "auto"
    received_chunk = False

    while True:
        call_kwargs = dict(kwargs)
        if want_stream_options:
            call_kwargs["stream_options"] = {"include_usage": True}

        try:
            stream: Stream[ChatCompletionChunk] = client.chat.completions.create(**call_kwargs)
            # The context manager is what closes the underlying HTTP response on every exit path,
            # including an exception raised by the consumer callback below.
            with stream:
                for chunk in stream:
                    # From here on a retry could duplicate text, so none is allowed.
                    received_chunk = True

                    # Usage rides on its own final chunk (empty choices) with some providers.
                    if chunk.usage is not None:
                        usage = _usage_dict(chunk.usage)
                        if on_delta is not None:
                            on_delta(ChatStreamDelta(kind="usage", usage=usage))

                    for choice in chunk.choices:
                        delta = choice.delta
                        index = choice.index if choice.index is not None else 0

                        text = getattr(delta, "content", None)
                        if text:
                            content_parts.append(text)
                            if on_delta is not None:
                                on_delta(ChatStreamDelta(kind="content", text=text, index=index))

                        reasoning = getattr(delta, "reasoning_content", None)
                        if reasoning:
                            reasoning_parts.append(reasoning)
                            if on_delta is not None:
                                on_delta(ChatStreamDelta(kind="reasoning", text=reasoning, index=index))

                        for fragment in (getattr(delta, "tool_calls", None) or []):
                            fragment_index = fragment.index if fragment.index is not None else 0
                            function = getattr(fragment, "function", None)
                            name_fragment = getattr(function, "name", None) or ""
                            arguments_fragment = getattr(function, "arguments", None) or ""

                            slot = tool_calls_by_index.get(fragment_index)
                            if slot is None:
                                slot = {"id": "", "type": "function", "name": "", "arguments": ""}
                                tool_calls_by_index[fragment_index] = slot
                            # Some providers split the name/arguments over several chunks; the id
                            # and type are sent once and must not be repeated.
                            if fragment.id and not slot["id"]:
                                slot["id"] = fragment.id
                            if fragment.type and not slot["type"]:
                                slot["type"] = fragment.type
                            slot["name"] += name_fragment
                            slot["arguments"] += arguments_fragment

                            if on_delta is not None:
                                on_delta(ChatStreamDelta(
                                    kind="tool_call",
                                    index=fragment_index,
                                    tool_call_id=fragment.id,
                                    tool_name=name_fragment or None,
                                    arguments_delta=arguments_fragment,
                                ))

                        if choice.finish_reason is not None and on_delta is not None:
                            on_delta(ChatStreamDelta(
                                kind="finish",
                                index=index,
                                finish_reason=choice.finish_reason,
                            ))
            break
        except APIStatusError as exc:
            # "auto" probes stream_options support: a 400 raised before the first chunk means the
            # provider does not know the option, so the one permitted retry is made without it.
            if (include_usage == "auto" and want_stream_options
                    and not received_chunk and _is_status_400(exc)):
                want_stream_options = False
                continue
            raise

    message_data: dict = {
        "role": "assistant",
        "content": "".join(content_parts),
    }
    # DeepSeek's thinking mode requires every assistant history message to carry
    # ``reasoning_content`` when the request contains tools. Keep the field even when this
    # particular turn produced no reasoning (for example a tool-only turn), so the next request
    # does not fail with "reasoning_content ... must be passed back".
    if reasoning_parts or tools:
        message_data["reasoning_content"] = "".join(reasoning_parts)
    if tool_calls_by_index:
        message_data["tool_calls"] = [
            {
                "id": slot["id"],
                "type": slot["type"],
                "function": {"name": slot["name"], "arguments": slot["arguments"]},
            }
            for _, slot in sorted(tool_calls_by_index.items())
        ]

    return ChatCompletionMessage.model_validate(message_data), usage
