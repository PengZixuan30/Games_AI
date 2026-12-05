"""CrossServer RPC for the stored-conversation read model.

Hub side: ``session_list``/``session_get``/``session_cancel`` are normal ``message`` requests
answered by exactly one ``reply``; a large ``session_get`` is acknowledged and then streamed as
``session_chunk`` **event** frames followed by ``session_end``. Client side: the same frames are
consumed by a small pending-stream collector, which lets a plugin on a client node call
``games_ai.session_service()`` as if the store were local.

This module must stay importable before the dependency gate: it imports only the standard
library, MCDR command plumbing and the (stdlib-only) session service types.
"""
import json
import logging
import os
import threading
import time
import uuid

FEATURE_SESSION_API = "session_api"
DEFAULT_TIMEOUT = 10.0
MAX_CONCURRENT_STREAMS = 4


_server_ref = None
_manager_of = lambda: None
_service_of = lambda: None
_resolve_permission_of = None
_log = logging.getLogger(__name__)

_OUT_STREAMS: dict[str, "_OutStream"] = {}
_OUT_LOCK = threading.Lock()
_PENDING: dict[str, "_Pending"] = {}
_PENDING_LOCK = threading.Lock()
# Events may arrive before the proxy registers its pending collector (the hub starts the worker
# before sending the ack). Keep a small per-stream buffer so the ack race cannot lose data.
_ORPHAN: dict[str, list[dict]] = {}
_ORPHAN_LOCK = threading.Lock()


def attach(*, service_of, manager_of, server, resolve_permission=None, logger=None) -> None:
    global _service_of, _manager_of, _server_ref, _resolve_permission_of, _log
    _service_of = service_of
    _manager_of = manager_of
    _server_ref = server
    _resolve_permission_of = resolve_permission
    _log = logger or logging.getLogger(__name__)


def _hub():
    manager = _manager_of()
    if manager is None or not manager.is_server:
        return None
    return manager.hub


def _manager():
    return _manager_of()


def _access_of(app: str) -> dict:
    try:
        manager = _manager()
        access = getattr(manager, "peer_access", None)
        if callable(access):
            return access(app) or {}
    except Exception:
        pass
    try:
        from ..core.config import plugin_config
        entries = getattr(plugin_config, "websocket_peer_access", {}) or {}
        entry = entries.get(app)
        return entry if isinstance(entry, dict) else {}
    except Exception:
        return {}


def _principal_for(origin: str, data: dict):
    """Build a Principal from the sender + the request fields (hub side)."""
    from ..ai.session_service import Principal
    hub = _hub()
    app = str(hub.peer_apps.get(origin) or "") if hub is not None else ""
    if app == "games_ai_mcdr":
        console = bool(data.get("console"))
        permission = _resolve_permission(data)
        return Principal(kind="console" if console else "player",
                         name="Server Control Panel" if console else str(data.get("player") or ""),
                         permission=permission)
    access = _access_of(app or origin)
    return Principal(kind="external", name=origin,
                     permission=int(access.get("permission", 0) or 0),
                     external_app=app or origin)


def _resolve_permission(data: dict) -> int:
    try:
        if _resolve_permission_of is not None:
            return int(_resolve_permission_of(data))
    except Exception:
        pass
    try:
        return int(data.get("permission") or 0)
    except (TypeError, ValueError):
        return 0


def _peer_supports(origin: str) -> bool:
    hub = _hub()
    return bool(hub is not None and hub.peer_supports(origin, FEATURE_SESSION_API))


def _reply_error(error: str, **extra) -> dict:
    payload = {"ok": False, "error": error}
    payload.update(extra)
    return payload


def _request_fields(data: dict) -> dict:
    return {
        "player": data.get("player"),
        "console": bool(data.get("console")),
        "permission": data.get("permission", 0),
    }


class _OutStream:
    def __init__(self, origin: str, stream_id: str, client_request_id: str, stream, hub):
        self.origin = origin
        self.stream_id = stream_id
        self.client_request_id = client_request_id or ""
        self.stream = stream
        self.hub = hub
        self.cancel = threading.Event()
        self.thread = threading.Thread(target=self._run, name="games_ai@session_stream",
                                       daemon=True)
        self.thread.start()

    def _send(self, kind: str, seq: int, **fields) -> bool:
        data = {"stream_id": self.stream_id, "client_request_id": self.client_request_id,
                "seq": seq, "kind": kind}
        data.update(fields)
        return self.hub.send_event(self.origin, "session_chunk", data=data)

    def _run(self) -> None:
        try:
            if not self.hub.send_event(self.origin, "session_chunk", data={
                "stream_id": self.stream_id,
                "client_request_id": self.client_request_id,
                "seq": 0,
                "kind": "start",
                "size": self.stream.size,
                "sha256": self.stream.sha256,
                "total_chunks": self.stream.chunks,
                "user": self.stream.user,
                "view": self.stream.view,
            }):
                return
            seq = 1
            for offset, text in self.stream.iter_chunks():
                if self.cancel.is_set():
                    self.hub.send_event(self.origin, "session_end", data={
                        "stream_id": self.stream_id,
                        "client_request_id": self.client_request_id,
                        "ok": False, "error": "cancelled",
                        "sha256": self.stream.sha256, "bytes": self.stream.size,
                    })
                    return
                if not self.hub.send_event(self.origin, "session_chunk", data={
                    "stream_id": self.stream_id,
                    "client_request_id": self.client_request_id,
                    "seq": seq,
                    "kind": "chunk",
                    "offset": offset,
                    "text": text,
                    "total_chunks": self.stream.chunks,
                }):
                    return
                seq += 1
            self.hub.send_event(self.origin, "session_end", data={
                "stream_id": self.stream_id,
                "client_request_id": self.client_request_id,
                "seq": seq,
                "ok": True,
                "sha256": self.stream.sha256,
                "bytes": self.stream.size,
            })
        except Exception:
            _log.exception("session stream failed")
            try:
                self.hub.send_event(self.origin, "session_end", data={
                    "stream_id": self.stream_id,
                    "client_request_id": self.client_request_id,
                    "ok": False,
                    "error": "session_stream_failed",
                })
            except Exception:
                pass
        finally:
            with _OUT_LOCK:
                _OUT_STREAMS.pop(self.stream_id, None)


class _Pending:
    def __init__(self):
        self.event = threading.Event()
        self.chunks: dict[int, str] = {}
        self.start: dict | None = None
        self.end: dict | None = None
        self.error: str = ""


def _start_stream(origin: str, principal, data: dict) -> dict:
    from ..ai.session_service import SessionService
    service = _service_of()
    if service is None:
        return _reply_error("session_api_unavailable")
    user = str(data.get("user") or "")
    view = str(data.get("view") or "transcript")
    try:
        stream = service.open_stream(principal, user, view=view,
                                     chunk_chars=int(data.get("chunk_chars") or 32768))
    except PermissionError:
        return _reply_error("permission_denied")
    except LookupError:
        return _reply_error("not_found")
    except ValueError as exc:
        return _reply_error(str(exc))
    except Exception as exc:
        _log.warning("session_get failed: %s", exc)
        return _reply_error("session_api_error")
    hub = _hub()
    if hub is None:
        return _reply_error("session_api_unavailable")
    stream_id = "{}#{}".format(hub.name, uuid.uuid4().hex[:12])
    with _OUT_LOCK:
        if len(_OUT_STREAMS) >= MAX_CONCURRENT_STREAMS:
            return _reply_error("too_many_streams")
        out = _OutStream(origin, stream_id, str(data.get("client_request_id") or ""), stream, hub)
        _OUT_STREAMS[stream_id] = out
    return {"ok": True, "data": {
        "stream_id": stream_id,
        "client_request_id": out.client_request_id,
        "size": stream.size,
        "sha256": stream.sha256,
        "chunks": stream.chunks,
        "view": view,
        "user": user,
    }}


def handle(action: str, origin: str, data: dict) -> dict:
    """Hub-side link-thread dispatcher for the session actions."""
    hub = _hub()
    if hub is None:
        return _reply_error("this instance is not the hub")
    if not _peer_supports(origin):
        return _reply_error("peer does not support session_api")
    service = _service_of()
    if service is None:
        return _reply_error("session_api_unavailable")
    principal = _principal_for(origin, data)
    if action == "session_list":
        result = service.list(
            principal,
            user=data.get("user"),
            prefix=data.get("prefix"),
            limit=int(data.get("limit") or 50),
            offset=int(data.get("offset") or 0),
            include_live=bool(data.get("include_live", False)),
        )
        return {"ok": True, "data": result}
    if action == "session_get":
        if not data.get("inline", True):
            return _start_stream(origin, principal, data)
        result = service.get(principal, str(data.get("user") or ""),
                             view=str(data.get("view") or "transcript"))
        if not result.get("ok"):
            return result
        max_bytes = int(data.get("max_bytes") or 256 * 1024)
        if int(result.get("size") or 0) > max_bytes:
            return _reply_error("too_large", data={"size": result.get("size"),
                                                    "sha256": result.get("sha256")})
        return {"ok": True, "data": result}
    if action == "session_cancel":
        stream_id = str(data.get("stream_id") or "")
        with _OUT_LOCK:
            out = _OUT_STREAMS.get(stream_id)
        if out is None:
            return _reply_error("unknown stream")
        if out.origin != origin:
            return _reply_error("only the requesting peer may cancel this stream")
        out.cancel.set()
        return {"ok": True, "data": {"cancelled": True}}
    return _reply_error("unsupported action: " + action)


def handle_event(msg: dict) -> None:
    """Client-side collector for session_chunk/session_end events."""
    data = msg.get("data") if isinstance(msg.get("data"), dict) else {}
    stream_id = str(data.get("stream_id") or "")
    with _PENDING_LOCK:
        pending = _PENDING.get(stream_id)
    if pending is None:
        if stream_id:
            with _ORPHAN_LOCK:
                bucket = _ORPHAN.setdefault(stream_id, [])
                if len(bucket) < 256:
                    bucket.append(msg)
        return
    kind = str(data.get("kind") or msg.get("action") or "")
    try:
        if kind == "start":
            pending.start = data
        elif kind == "chunk":
            pending.chunks[int(data.get("seq") or 0)] = str(data.get("text") or "")
        elif msg.get("action") == "session_end" or kind == "end":
            pending.end = data
            pending.event.set()
    except Exception:
        pending.error = "malformed session stream"
        pending.event.set()


def _client_send(action: str, data: dict, timeout: float = DEFAULT_TIMEOUT) -> dict:
    manager = _manager()
    if manager is None or not manager.is_client or not manager.connected:
        return _reply_error("session_api_unavailable")
    try:
        reply = manager.send_to_hub(action, data=data, wait=True, timeout=timeout)
    except Exception as exc:
        return _reply_error(str(exc))
    return reply if isinstance(reply, dict) else _reply_error("no_reply")


def _collect_session(reply: dict) -> dict:
    data = reply.get("data") if isinstance(reply.get("data"), dict) else {}
    stream_id = str(data.get("stream_id") or "")
    if not stream_id:
        return _reply_error("no_stream_id")
    pending = _Pending()
    with _PENDING_LOCK:
        _PENDING[stream_id] = pending
    with _ORPHAN_LOCK:
        early = _ORPHAN.pop(stream_id, [])
    for msg in early:
        handle_event(msg)
    try:
        if not pending.event.wait(DEFAULT_TIMEOUT):
            return _reply_error("session_stream_timeout")
        if pending.error:
            return _reply_error(pending.error)
        if pending.end is None or not pending.end.get("ok"):
            return _reply_error(str((pending.end or {}).get("error") or "session_stream_failed"))
        text = "".join(pending.chunks[seq] for seq in sorted(pending.chunks))
        expected = str((pending.start or {}).get("sha256") or "")
        if expected and _sha256(text) != expected:
            return _reply_error("session_checksum_mismatch")
        parsed = json.loads(text)
        if not isinstance(parsed, dict):
            return _reply_error("invalid_session")
        result = {"ok": True}
        result.update(parsed)
        return result
    finally:
        with _PENDING_LOCK:
            _PENDING.pop(stream_id, None)


def _sha256(text: str) -> str:
    import hashlib
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class SessionProxy:
    """Same surface as SessionService, backed by the hub (client-node in-process API)."""

    def list(self, principal, *, user=None, prefix=None, limit=50, offset=0,
             include_live=False) -> dict:
        data = {"user": user, "prefix": prefix, "limit": limit, "offset": offset,
                "include_live": include_live}
        data.update(_principal_fields(principal))
        reply = _client_send("session_list", data)
        if not reply.get("ok"):
            return {"ok": False, "error": str(reply.get("error") or "session_api_unavailable")}
        return reply.get("data") or {"ok": True, "sessions": [], "total": 0, "next_offset": None}

    def get(self, principal, user, *, view="transcript") -> dict:
        data = {"user": user, "view": view, "inline": True}
        data.update(_principal_fields(principal))
        reply = _client_send("session_get", data)
        if reply.get("ok"):
            return reply.get("data") or _reply_error("no_session")
        if str(reply.get("error") or "") != "too_large":
            return reply
        data["inline"] = False
        reply = _client_send("session_get", data)
        if not reply.get("ok"):
            return reply
        return _collect_session(reply)

    def open_stream(self, principal, user, *, view="raw", chunk_chars=32768):
        # The proxy API cannot return a local iterable without buffering the whole record;
        # it is still useful for callers that need a stream-like object.
        result = self.get(principal, user, view=view)
        if not result.get("ok"):
            raise LookupError(str(result.get("error") or "not_found"))
        text = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
        return _ProxyStream(user, view, text, _sha256(text), len(text.encode("utf-8")))

    def export(self, user, path):
        result = self.get(_plugin_principal(), user, view="raw")
        if not result.get("ok"):
            return None
        with open(str(path), "w", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(result.get("session") or {}, ensure_ascii=False))
        return os.path.abspath(str(path))


class _ProxyStream:
    def __init__(self, user, view, text, sha256, size):
        self.user = user
        self.view = view
        self.text = text
        self.sha256 = sha256
        self.size = size
        self.chunks = 1
        self.chunk_chars = 32768
        self.cancel = lambda: None

    def iter_chunks(self):
        yield 0, self.text


def _principal_fields(principal) -> dict:
    if principal.kind in ("plugin", "console"):
        return {"console": True, "player": None, "permission": 4}
    if principal.kind == "player":
        return {"console": False, "player": principal.name,
                "permission": int(principal.permission)}
    return {}


def _plugin_principal():
    from ..ai.session_service import Principal
    return Principal(kind="plugin", name="in-process")


def proxy() -> SessionProxy:
    return SessionProxy()


def handle_event_frame(msg: dict) -> None:
    handle_event(msg)


def stop_all() -> None:
    with _OUT_LOCK:
        streams = list(_OUT_STREAMS.values())
        _OUT_STREAMS.clear()
    for out in streams:
        out.cancel.set()
    with _PENDING_LOCK:
        _PENDING.clear()
    with _ORPHAN_LOCK:
        _ORPHAN.clear()
