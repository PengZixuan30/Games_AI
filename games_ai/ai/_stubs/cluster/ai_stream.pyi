# Generated from games_ai/cluster/ai_stream.py by tools/build_tool_stubs.py -- do not edit.
import queue
from .ws_command import WebSocketCommandSource as WebSocketCommandSource
from _typeshed import Incomplete

FEATURE_AI_STREAM: str
FEATURE_TOOL_CALL: str
MAX_CONTENT: Incomplete
COALESCE_SECONDS: float
MAX_STREAM_CHARS: Incomplete
_server_ref: Incomplete
_manager_of: Incomplete
_conversation_for: Incomplete
_conversations_of: Incomplete
_save_history: Incomplete
_public_data: Incomplete
_resolve_permission: Incomplete
_peer_access: Incomplete
_log: Incomplete

def attach(*, server, manager_of, conversation_for, conversations_of, save_history, public_data, resolve_permission, peer_access, logger=None) -> None:
    """Bind the entry module's live state; every callable is read at use time."""
def _hub(): ...
def _app_id(origin: str) -> str:
    """The app id a peer announced, or the peer name when the hub does not know it."""
def _external_app(origin: str) -> bool: ...
def _effective_permission(origin: str, data: dict) -> int:
    """Resolve the level a request may use on the hub.

    For an external app the identity is the requested ``user``: the hub resolves *that*
    player's permission from its own ``permission.yml`` and takes the smaller of it and the
    level the peer declared.  An external ``console`` claim is not trusted as level 4; it is
    resolved through the same player path.  A ``websocket.peer_access`` entry may lower the
    result further; a missing entry does not zero it (0.8.2 behaviour requested by the owner).
    """
def _streams() -> dict: ...

_STREAMS: dict[str, '_AiStreamSender']
_STREAMS_LOCK: Incomplete

class _AiStreamSender:
    """One bounded, coalescing outbound stream for one ``ai_request``."""
    hub: Incomplete
    origin: Incomplete
    stream_id: Incomplete
    client_request_id: Incomplete
    chat_param: Incomplete
    _queue: queue.Queue
    _thread: Incomplete
    _stop: Incomplete
    _seq: int
    _final_bytes: int
    _closed: bool
    _lock: Incomplete
    def __init__(self, hub, origin: str, stream_id: str, client_request_id: str) -> None: ...
    def emit(self, event) -> None:
        """Accept one :class:`StreamEvent` from ChatParam; never blocks the AI worker."""
    def notice(self, text) -> None: ...
    def end(self, *, ok: bool = True, stopped: bool = False, error: str = '', usage=None, rounds: int = 0) -> None: ...
    def close(self) -> None: ...
    def _put(self, payload: dict) -> None: ...
    def _send(self, payload: dict) -> bool: ...
    def _run(self) -> None: ...
    def _get(self, timeout): ...

def _handle_request(origin: str, data: dict, request_id: str = '') -> dict: ...
def _run_request(chat_param, sender: _AiStreamSender, origin: str, data: dict) -> None: ...
def handle_request(origin: str, data: dict, request_id: str = '') -> dict:
    """Link-thread entry point: validate, claim the round, start the worker, return the ack."""
def handle_cancel(origin: str, data: dict) -> dict: ...
def stop_all() -> None:
    """Stop every worker/stream (plugin unload or link shutdown)."""
