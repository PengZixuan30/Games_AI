"""Streaming AI requests from a crossing peer.

The hub owns the AI and the conversation.  A peer sends an ``ai_request`` message, gets one
normal ``reply`` acknowledging it, and then receives ``ai_stream`` **event** frames (no per-chunk
ack).  The worker lives off the link thread, because an AI round can take minutes; the link
thread must stay free to read routed tool results and cancellation frames.

This module is deliberately imported only after the dependency gate (it is listed as a lazy
module by :mod:`games_ai.cluster`).  It must not import :mod:`games_ai.ai.chat_param` (which pulls
``openai``) at module import: the entry module supplies a conversation factory through
:func:`attach`.
"""
import logging
import queue
import threading
import time
import uuid

from .ws_command import WebSocketCommandSource

FEATURE_AI_STREAM = "ai_stream"
FEATURE_TOOL_CALL = "tool_call"

MAX_CONTENT = 32 * 1024
COALESCE_SECONDS = 0.05
MAX_STREAM_CHARS = 32 * 1024 * 1024


_server_ref = None
_manager_of = lambda: None
_conversation_for = lambda user: None
_conversations_of = lambda: {}
_save_history = lambda user, param: None
_public_data = lambda: None
_resolve_permission = lambda data: 0
_peer_access = lambda app: {}
_log = logging.getLogger(__name__)


def attach(*, server, manager_of, conversation_for, conversations_of, save_history,
           public_data, resolve_permission, peer_access, logger=None) -> None:
    """Bind the entry module's live state; every callable is read at use time."""
    global _server_ref, _manager_of, _conversation_for, _conversations_of, _save_history
    global _public_data, _resolve_permission, _peer_access, _log
    _server_ref = server
    _manager_of = manager_of
    _conversation_for = conversation_for
    _conversations_of = conversations_of
    _save_history = save_history
    _public_data = public_data
    _resolve_permission = resolve_permission
    _peer_access = peer_access
    _log = logger or logging.getLogger(__name__)


def _hub():
    manager = _manager_of()
    if manager is None or not manager.is_server:
        return None
    return manager.hub


def _app_id(origin: str) -> str:
    """The app id a peer announced, or the peer name when the hub does not know it."""
    hub = _hub()
    if hub is None:
        return ""
    return str(hub.peer_apps.get(origin) or origin)


def _external_app(origin: str) -> bool:
    hub = _hub()
    if hub is None:
        return False
    return str(hub.peer_apps.get(origin) or "") != "games_ai_mcdr"


def _effective_permission(origin: str, data: dict) -> int:
    """Resolve the level a request may use on the hub.

    For an external app the identity is the requested ``user``: the hub resolves *that*
    player's permission from its own ``permission.yml`` and takes the smaller of it and the
    level the peer declared.  An external ``console`` claim is not trusted as level 4; it is
    resolved through the same player path.  A ``websocket.peer_access`` entry may lower the
    result further; a missing entry does not zero it (0.8.2 behaviour requested by the owner).
    """
    fields = dict(data)
    external = _external_app(origin)
    if external:
        fields["console"] = False
        fields["player"] = str(fields.get("user") or fields.get("player") or "")
        permission = int(_resolve_permission(fields) or 0)
        access = _peer_access(_app_id(origin)) or {}
        if "permission" in access:
            cap = int(access.get("permission", 0) or 0)
            permission = min(permission, max(0, min(cap, 4)))
    else:
        permission = int(_resolve_permission(data) or 0)
    return max(0, min(permission, 4))


def _streams() -> dict:
    return _STREAMS


# Streaming concurrency is intentionally unbounded (the per-conversation round lock is the
# only AI limit); the resource/fairness trade-off is tracked in issue #22.
_STREAMS: dict[str, "_AiStreamSender"] = {}
_STREAMS_LOCK = threading.Lock()


class _AiStreamSender:
    """One bounded, coalescing outbound stream for one ``ai_request``."""

    def __init__(self, hub, origin: str, stream_id: str, client_request_id: str):
        self.hub = hub
        self.origin = origin
        self.stream_id = stream_id
        self.client_request_id = client_request_id or ""
        self.chat_param = None
        self._queue: queue.Queue = queue.Queue(maxsize=64)
        self._thread = threading.Thread(target=self._run, name="games_ai@ai_stream_send",
                                        daemon=True)
        self._stop = threading.Event()
        self._seq = 0
        self._final_bytes = 0
        self._closed = False
        self._lock = threading.Lock()
        self._thread.start()

    # ---------------------------------------------------------------- producer
    def emit(self, event) -> None:
        """Accept one :class:`StreamEvent` from ChatParam; never blocks the AI worker."""
        if self._closed:
            return
        kind = str(event.kind)
        if kind == "done":
            self.end(ok=bool(event.ok), stopped=bool(event.stopped), error=str(event.error or ""),
                     usage=event.usage, rounds=int(event.rounds or 0))
            return
        payload = {
            "stream_id": self.stream_id,
            "client_request_id": self.client_request_id,
            "kind": kind,
            "round": int(event.round or 0),
            "text": event.text,
            "index": int(event.index or 0),
            "tool_call_id": event.tool_call_id,
            "tool_name": event.tool_name,
            "arguments": event.arguments,
            "result_chars": int(event.result_chars or 0),
            "finish_reason": event.finish_reason,
            "usage": event.usage,
            "ok": bool(event.ok),
            "stopped": bool(event.stopped),
            "error": event.error,
            "model": event.model,
            "ai_name": event.ai_name,
            "message_count": int(event.message_count or 0),
        }
        if kind == "content_delta":
            self._final_bytes += len(event.text.encode("utf-8"))
            if self._final_bytes > MAX_STREAM_CHARS:
                self._stop.set()
                if self.chat_param is not None:
                    self.chat_param.request_stop()
                self.end(ok=False, error="stream_too_large")
                return
        self._put(payload)

    def notice(self, text) -> None:
        self._put({"stream_id": self.stream_id, "client_request_id": self.client_request_id,
                   "kind": "notice", "text": str(text)})

    def end(self, *, ok: bool = True, stopped: bool = False, error: str = "",
            usage=None, rounds: int = 0) -> None:
        if self._closed:
            return
        self._closed = True
        self._put({
            "stream_id": self.stream_id,
            "client_request_id": self.client_request_id,
            "kind": "end",
            "ok": bool(ok),
            "stopped": bool(stopped),
            "error": error,
            "usage": usage,
            "rounds": int(rounds or 0),
            "final_text_bytes": self._final_bytes,
        })
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass

    def close(self) -> None:
        self._closed = True
        self._stop.set()
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass

    # ------------------------------------------------------------------ sender
    def _put(self, payload: dict) -> None:
        try:
            self._queue.put_nowait(payload)
        except queue.Full:
            # A slow consumer must not silently lose text: stop the round, then try to send one
            # honest end. If even that cannot be enqueued the transport is gone anyway.
            self._stop.set()
            if self.chat_param is not None:
                self.chat_param.request_stop()
            self._closed = True
            try:
                self._queue.put_nowait(None)
            except queue.Full:
                pass

    def _send(self, payload: dict) -> bool:
        if self._stop.is_set():
            return False
        with self._lock:
            self._seq += 1
            seq = self._seq
        data = dict(payload)
        data["seq"] = seq
        try:
            sent = self.hub.send_event(self.origin, FEATURE_AI_STREAM, data=data)
        except Exception:
            _log.exception("failed to send an ai_stream frame")
            sent = False
        if not sent:
            self._stop.set()
            if self.chat_param is not None:
                self.chat_param.request_stop()
        return sent

    def _run(self) -> None:
        pending: dict | None = None
        last = 0.0
        while True:
            item = self._get(COALESCE_SECONDS if pending else None)
            now = time.monotonic()
            if pending is not None and (item is None or now - last >= COALESCE_SECONDS):
                if not self._send(pending):
                    return
                pending = None
            if item is None:
                if self._closed or self._stop.is_set():
                    return
                continue
            if item is None:
                return
            kind = str(item.get("kind") or "")
            if kind in ("content_delta", "reasoning_delta"):
                if pending is not None and pending.get("kind") == kind:
                    pending["text"] = str(pending.get("text") or "") + str(item.get("text") or "")
                else:
                    if pending is not None and not self._send(pending):
                        return
                    pending = dict(item)
                    pending["text"] = str(item.get("text") or "")
                last = time.monotonic()
                continue
            if pending is not None:
                if not self._send(pending):
                    return
                pending = None
            if not self._send(item) and kind == "end":
                return
            if kind == "end":
                return

    def _get(self, timeout):
        try:
            if timeout is None:
                return self._queue.get(timeout=0.5)
            return self._queue.get(timeout=timeout)
        except queue.Empty:
            return None


def _handle_request(origin: str, data: dict, request_id: str = "") -> dict:
    hub = _hub()
    if hub is None:
        return {"ok": False, "error": "this instance is not the hub"}
    if not hub.peer_supports(origin, FEATURE_AI_STREAM):
        return {"ok": False, "error": "peer does not support ai_stream"}
    if _external_app(origin):
        access = _peer_access(_app_id(origin)) or {}
        if "ai" in access and not access.get("ai"):
            return {"ok": False, "error": "ai is not enabled for this app"}
    user = str(data.get("user") or "").strip()
    content = str(data.get("content") or "").strip()
    if not user or not content:
        return {"ok": False, "error": "user and content are required"}
    if len(content) > 32 * 1024:
        return {"ok": False, "error": "content is too long"}
    if not data.get("stream"):
        return {"ok": False, "error": "stream_required"}
    if data.get("console") and user != "Server Control Panel":
        return {"ok": False, "error": "console requests must use the console conversation key"}
    if data.get("history") is False:
        return {"ok": False, "error": "history:false is not supported"}
    tools = data.get("tools")
    if tools and _external_app(origin) and not hub.peer_supports(origin, FEATURE_TOOL_CALL):
        return {"ok": False, "error": "peer must announce tool_call to upload tools"}
    chat_param = _conversation_for(user)
    if chat_param is None:
        return {"ok": False, "error": f"no conversation for {user!r}"}
    if not chat_param.try_claim_round():
        return {"ok": False, "error": "busy", "data": {"retry_after": 2.0}}
    stream_id = "{}#{}".format(hub.name, uuid.uuid4().hex[:12])
    sender = _AiStreamSender(hub, origin, stream_id, str(data.get("client_request_id") or request_id))
    sender.chat_param = chat_param
    with _STREAMS_LOCK:
        _STREAMS[stream_id] = sender
    try:
        threading.Thread(
            target=_run_request,
            args=(chat_param, sender, origin, data),
            name="games_ai@ai_stream",
            daemon=True,
        ).start()
    except Exception:
        with _STREAMS_LOCK:
            _STREAMS.pop(stream_id, None)
        sender.close()
        chat_param.release_round()
        raise
    return {"ok": True, "data": {
        "stream_id": stream_id,
        "client_request_id": sender.client_request_id,
        "model": chat_param.get_model_id,
        "user": user,
        "stream": True,
    }}


def _run_request(chat_param, sender: _AiStreamSender, origin: str, data: dict) -> None:
    user = str(data.get("user") or "")
    try:
        server = _server_ref
        if server is None:
            raise RuntimeError("the server interface is not available")
        console = bool(data.get("console"))
        source = WebSocketCommandSource(
            server,
            origin=origin,
            player=None if console else str(data.get("player") or user or ""),
            is_console=console,
            permission_level=_effective_permission(origin, data),
            sink=sender.notice,
            tools=data.get("tools") if isinstance(data.get("tools"), list) else [],
            session="",
            command=None,
        )
        use_public = data.get("use_public_data")
        if use_public is None:
            use_public = not _external_app(origin)
        public = _public_data() if use_public else None
        # The question only exists on the wire: unlike a local !!ask, nothing has queued it in
        # the conversation yet. Without this the model would see the previous assistant message
        # as the latest turn and continue (repeat) it.
        chat_param.forced_add_to_response_list("user", str(data.get("content") or "").strip())
        chat_param.stream_response_ai(source, public, sink=sender.emit)
        sender.end(ok=True)
    except Exception as exc:
        _log.warning("ai_request failed for %r: %s", user, exc)
        sender.end(ok=False, error=f"{type(exc).__name__}: {exc}")
    finally:
        _save_history(user, chat_param)
        try:
            chat_param.release_round()
        except Exception:
            _log.exception("failed to release the ai_request round")
        with _STREAMS_LOCK:
            _STREAMS.pop(sender.stream_id, None)


def handle_request(origin: str, data: dict, request_id: str = "") -> dict:
    """Link-thread entry point: validate, claim the round, start the worker, return the ack."""
    return _handle_request(origin, data, request_id)


def handle_cancel(origin: str, data: dict) -> dict:
    stream_id = str(data.get("stream_id") or "")
    with _STREAMS_LOCK:
        sender = _STREAMS.get(stream_id)
    if sender is None:
        return {"ok": False, "error": "unknown stream"}
    if sender.origin != origin:
        return {"ok": False, "error": "only the requesting peer may cancel this stream"}
    if sender.chat_param is not None:
        sender.chat_param.request_stop()
    return {"ok": True, "data": {"cancelled": True}}


def stop_all() -> None:
    """Stop every worker/stream (plugin unload or link shutdown)."""
    with _STREAMS_LOCK:
        senders = list(_STREAMS.values())
        _STREAMS.clear()
    for sender in senders:
        try:
            if sender.chat_param is not None:
                sender.chat_param.request_stop()
            sender.close()
        except Exception:
            _log.exception("failed to stop an ai stream")
