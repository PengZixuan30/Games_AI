# Generated from games_ai/ai/openai_api.py by tools/build_tool_stubs.py -- do not edit.
import logging
from _typeshed import Incomplete
from collections.abc import Callable as Callable
from dataclasses import dataclass
from openai import APIStatusError, OpenAI, Stream as Stream
from openai.types.chat.chat_completion_chunk import ChatCompletionChunk as ChatCompletionChunk
from openai.types.chat.chat_completion_message import ChatCompletionMessage
from typing import Literal

@dataclass(frozen=True)
class ChatStreamDelta:
    """One fragment of a streamed chat completion, as the provider sent it.

    ``kind`` says which aggregation state the fragment belongs to; the remaining fields carry
    only the data that kind uses (``text`` for content/reasoning, the tool-call fields for
    ``tool_call``, ``finish_reason`` for ``finish`` and ``usage`` for ``usage``).
    """
    kind: Literal['content', 'reasoning', 'tool_call', 'finish', 'usage']
    text: str = ...
    index: int = ...
    tool_call_id: str | None = ...
    tool_name: str | None = ...
    arguments_delta: str = ...
    finish_reason: str | None = ...
    usage: dict | None = ...

class _MCDRBridgeHandler(logging.Handler):
    _mcdr: Incomplete
    def __init__(self, mcdr_logger: logging.Logger) -> None: ...
    def emit(self, record: logging.LogRecord): ...

_openai_bridge_setup_done: bool

def http_logger_names() -> list[str]:
    """Every logger the OpenAI SDK may write its HTTP traffic to.

    The SDK's HTTP dependency gets renamed from time to time -- ``httpx`` in the 1.x SDKs,
    ``httpx2`` in the 2.x/3.x ones -- and a hardcoded list is exactly how
    ``INFO:httpx2:HTTP Request: ...`` ended up printed by the root logger instead of the
    MCDR console. The names are therefore read from the installed SDK's own metadata, with
    the known ones kept as a fallback for the import-shadowing case.
    """
def setup_openai_logging(mcdr_logger: logging.Logger, level=...): ...
def response_chat(client: OpenAI, model: str, response_list: list, *, tools=None, extra_body=None, timeout: float | None = None) -> tuple[ChatCompletionMessage, dict | None]:
    """
    Send one chat completion request.

    :return: ``(message, usage)`` — ``usage`` is the raw provider usage dict
             (``prompt_tokens`` / ``completion_tokens`` / ``total_tokens`` / cache fields)
             or ``None`` when the provider did not report it. The usage is used for
             context management (calibration and window triggers).
    """
def _usage_dict(usage) -> dict | None:
    """The raw provider usage dict, whether the SDK gave us a model or a plain mapping."""
def _is_status_400(exc: APIStatusError) -> bool:
    """True for the 400 the ``stream_options`` capability probe is allowed to recover from."""
def response_chat_stream(client: OpenAI, model: str, response_list: list, *, tools=None, extra_body=None, timeout: float | None = None, include_usage: bool | Literal['auto'] = 'auto', on_delta: Callable[[ChatStreamDelta], None] | None = None) -> tuple[ChatCompletionMessage, dict | None]:
    '''Send one streamed chat completion request and rebuild the whole answer from its chunks.

    The final message and usage match :func:`response_chat`, so callers can share their handling
    of the result; ``on_delta`` additionally receives one :class:`ChatStreamDelta` per fragment
    so a caller can render the answer while it is being generated.

    ``include_usage`` controls the provider\'s usage report:

    * ``True`` -- ask for it with ``stream_options={"include_usage": True}``;
    * ``"auto"`` -- try to ask for it, but if the provider rejects ``stream_options`` with a 400
      before sending any chunk, retry the request once without it (usage is then ``None``);
    * ``False`` -- never send ``stream_options``.

    A failure after the first chunk is never retried: re-requesting then would produce a second
    answer. If ``on_delta`` raises, the stream is closed by its context manager and the exception
    propagates unchanged.
    '''
