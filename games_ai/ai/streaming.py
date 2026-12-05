"""Provider-neutral streaming events shared by ChatParam and the cross-server path.

This module is deliberately standard-library only: it is imported by code that must stay
importable while the plugin is still repairing its Python packages, and it must not pull in
``openai``. The provider adapter in :mod:`games_ai.ai.openai_api` translates SDK chunks into
:class:`StreamEvent` objects and hands them to a :data:`StreamSink`.
"""
from collections.abc import Callable
from dataclasses import dataclass


@dataclass(frozen=True)
class StreamEvent:
    """One observable moment of a streamed AI round.

    ``kind`` identifies the event (for example ``content``, ``reasoning``, ``tool_call``,
    ``tool_result``, ``finish``, ``usage``, ``round_start``, ``round_end`` or ``error``); the
    other fields are filled in only where they apply. The round/session fields are carried on
    every event so a sink can render them without keeping side state.
    """

    kind: str
    round: int = 0
    rounds: int = 0
    message_count: int = 0
    model: str = ""
    ai_name: str = ""
    text: str = ""
    index: int = 0
    tool_call_id: str = ""
    tool_name: str = ""
    arguments: str = ""
    result_chars: int = 0
    finish_reason: str | None = None
    usage: dict | None = None
    ok: bool = True
    stopped: bool = False
    error: str = ""


StreamSink = Callable[[StreamEvent], None]
