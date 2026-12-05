"""Read-only access to stored conversations (the "old sessions" API).

The data lives in :class:`games_ai.core.database.ChatHistoryStore`; this module is the one
place that turns a stored row (or a live ``ChatParam`` snapshot) into the public view, applies
the permission rules and produces the paginated/chunked shapes both the in-process API and the
CrossServer RPC use.

It must stay importable before the dependency gate: only the standard library and
``games_ai.core`` are imported here. In particular it deliberately does not import
``games_ai.ai.chat_param`` (that module pulls ``openai``).
"""
import hashlib
import json
import math
import os
import threading
import time
from dataclasses import dataclass, field

from ..core.config import plugin_config
from ..core.database import HISTORY_FORMAT

SESSION_API_VERSION = 1
DEFAULT_PAGE = 50
MAX_PAGE = 200
DEFAULT_INLINE_BYTES = 256 * 1024
MAX_SESSION_BYTES = 16 * 1024 * 1024
DEFAULT_CHUNK_CHARS = 32 * 1024


@dataclass(frozen=True)
class Principal:
    """Who is asking. ``plugin``/``console`` are trusted; ``player``/``external`` are not."""
    kind: str                       # "plugin" | "console" | "player" | "external"
    name: str = ""
    permission: int = 0
    external_app: str = ""


@dataclass(frozen=True)
class SessionSummary:
    user: str
    format: int
    model_id: str | None
    saved_at: int
    rounds_since_time: int
    messages: int | None
    queued: int | None
    bytes: int | None
    live: bool
    restorable: bool
    effective_model_id: str | None

    def as_dict(self) -> dict:
        return {
            "user": self.user,
            "format": self.format,
            "model_id": self.model_id,
            "saved_at": self.saved_at,
            "rounds_since_time": self.rounds_since_time,
            "messages": self.messages,
            "queued": self.queued,
            "bytes": self.bytes,
            "live": self.live,
            "restorable": self.restorable,
            "effective_model_id": self.effective_model_id,
        }


@dataclass
class SessionStream:
    """One snapshot, ready to be sliced and sent in pieces."""
    user: str
    view: str
    text: str
    sha256: str
    size: int
    chunks: int
    chunk_chars: int = DEFAULT_CHUNK_CHARS
    cancel_event: threading.Event = field(default_factory=threading.Event)

    def cancel(self) -> None:
        self.cancel_event.set()

    def iter_chunks(self):
        if self.chunk_chars <= 0:
            self.chunk_chars = DEFAULT_CHUNK_CHARS
        for offset in range(0, len(self.text), self.chunk_chars):
            if self.cancel_event.is_set():
                return
            yield offset, self.text[offset:offset + self.chunk_chars]


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _json_text(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _message_view(message) -> dict | None:
    """A version-stable message shape; never returns SDK objects."""
    if not isinstance(message, dict):
        return None
    role = message.get("role")
    if not isinstance(role, str) or not role:
        return None
    view = {"role": role, "content": message.get("content") or ""}
    for key in ("tool_calls", "tool_call_id", "reasoning_content", "name"):
        if key in message and message.get(key) is not None:
            view[key] = message[key]
    return view


def _view_messages(messages) -> list[dict]:
    out = []
    for message in messages or []:
        view = _message_view(message)
        if view is not None:
            out.append(view)
    return out


class SessionService:
    """The read model over one instance's conversation store."""

    def __init__(self, *, store_of, conversations, frozen, config=plugin_config):
        self._store_of = store_of
        self._conversations_of = conversations
        self._frozen = frozen
        self._config = config

    # ------------------------------------------------------------------ helpers
    def _store(self):
        store = self._store_of()
        if store is None:
            raise RuntimeError("the conversation store is not open")
        return store

    def _all_ai(self) -> dict:
        return getattr(self._config, "all_ai", {}) or {}

    def _default_ai(self) -> str:
        return str(getattr(self._config, "default_ai", "") or "")

    def _allow_permission(self) -> int:
        try:
            return int(getattr(self._config, "allow_permission", 3))
        except (TypeError, ValueError):
            return 3

    def _external_access(self, principal: Principal) -> dict:
        access = getattr(self._config, "websocket_peer_access", {}) or {}
        entry = access.get(principal.external_app) if isinstance(access, dict) else None
        if not isinstance(entry, dict):
            # 9.2 b: an admitted app reads sessions by default; raw stays off.
            return {"sessions": "all", "raw": False, "permission": 0}
        return entry

    def _can_list_all(self, principal: Principal) -> bool:
        if principal.kind in ("plugin", "console"):
            return True
        if principal.kind == "external":
            return str(self._external_access(principal).get("sessions", "all")) != "none"
        return False

    def _can_read(self, principal: Principal, user: str, view: str) -> bool:
        if principal.kind in ("plugin", "console"):
            return True
        if principal.kind == "external":
            access = self._external_access(principal)
            if str(access.get("sessions", "all")) == "none":
                return False
            return view != "raw" or bool(access.get("raw", False))
        if principal.kind == "player":
            if principal.name == user:
                return True
            if view == "raw":
                return False
            return int(principal.permission) >= self._allow_permission()
        return False

    def _restorable(self, model_id: str | None) -> tuple[bool, str | None]:
        all_ai = self._all_ai()
        effective = model_id if model_id in all_ai else (self._default_ai() or None)
        if effective not in all_ai:
            effective = None
        return (effective is not None and bool(all_ai)), effective

    def _live_available(self) -> bool:
        try:
            return not bool(self._frozen())
        except Exception:
            return True

    def _live_record(self, user: str) -> dict | None:
        if not self._live_available():
            return None
        conversations = self._conversations_of()
        if not isinstance(conversations, dict):
            return None
        conversation = conversations.get(user)
        if conversation is None:
            return None
        try:
            return conversation.session_snapshot()
        except Exception:
            return None

    def _summary(self, row: dict, *, live: bool = False, live_record: dict | None = None) -> dict:
        model_id = row.get("model_id")
        restorable, effective = self._restorable(model_id)
        restorable = restorable and int(row.get("format") or 0) == HISTORY_FORMAT
        if live and live_record is not None:
            record = live_record.get("record") or {}
            messages = len(record.get("messages") or [])
            queued = len(record.get("queue") or [])
            raw = _json_text(record)
            size = len(raw.encode("utf-8"))
            saved_at = int(time.time())
            rounds = int(record.get("rounds_since_time") or 0)
            model_id = model_id or getattr(self._config, "default_ai", None)
            restorable, effective = self._restorable(model_id)
            restorable = restorable   # a live snapshot is always current format
        else:
            messages = row.get("message_count")
            queued = row.get("queue_count")
            size = row.get("bytes")
            saved_at = int(row.get("saved_at") or 0)
            rounds = int(row.get("rounds_since_time") or 0)
        return SessionSummary(
            user=str(row.get("user") or ""),
            format=int(row.get("format") or 0),
            model_id=model_id,
            saved_at=saved_at,
            rounds_since_time=rounds,
            messages=messages,
            queued=queued,
            bytes=size,
            live=live,
            restorable=restorable,
            effective_model_id=effective,
        ).as_dict()

    def _record_from_row(self, row: dict, *, view: str) -> dict:
        raw_payload = row.get("payload")
        try:
            record = json.loads(str(raw_payload or ""))
        except (TypeError, ValueError):
            raise ValueError("the stored conversation is not valid JSON")
        if not isinstance(record, dict):
            raise ValueError("the stored conversation is not an object")
        if view == "raw":
            return record
        return {
            "messages": _view_messages(record.get("messages")),
            "queue": _view_messages(record.get("queue")),
        }

    # -------------------------------------------------------------------- list
    def list(self, principal: Principal, *, user: str | None = None, prefix: str | None = None,
             limit: int = DEFAULT_PAGE, offset: int = 0, include_live: bool = False) -> dict:
        try:
            limit = max(1, min(int(limit), MAX_PAGE))
        except (TypeError, ValueError):
            limit = DEFAULT_PAGE
        try:
            offset = max(0, int(offset))
        except (TypeError, ValueError):
            offset = 0
        rows = self._store().list_metadata()
        if principal.kind == "player":
            rows = [row for row in rows if str(row.get("user") or "") == principal.name]
        elif not self._can_list_all(principal):
            return {"ok": False, "error": "permission_denied", "sessions": [], "total": 0,
                    "next_offset": None}
        if user:
            rows = [row for row in rows if str(row.get("user") or "") == str(user)]
        if prefix:
            rows = [row for row in rows if str(row.get("user") or "").startswith(str(prefix))]

        sessions = []
        for row in rows:
            live_record = self._live_record(str(row.get("user") or "")) if include_live else None
            sessions.append(self._summary(row, live=live_record is not None,
                                          live_record=live_record))
        sessions.sort(key=lambda item: (item.get("saved_at") or 0), reverse=True)
        total = len(sessions)
        page = sessions[offset:offset + limit]
        next_offset = offset + limit if offset + limit < total else None
        return {"ok": True, "sessions": page, "total": total, "next_offset": next_offset}

    # --------------------------------------------------------------------- get
    def get(self, principal: Principal, user: str, *, view: str = "transcript") -> dict:
        user = str(user or "")
        if view not in ("raw", "transcript"):
            return {"ok": False, "error": "invalid_view"}
        if not user:
            return {"ok": False, "error": "user_required"}
        if not self._can_read(principal, user, view):
            return {"ok": False, "error": "permission_denied"}
        live_record = self._live_record(user)
        if live_record is not None:
            record = live_record.get("record") or {}
            source_row = {"user": user, "format": HISTORY_FORMAT,
                          "model_id": live_record.get("model_id"),
                          "saved_at": int(time.time()),
                          "rounds_since_time": int(record.get("rounds_since_time") or 0),
                          "message_count": len(record.get("messages") or []),
                          "queue_count": len(record.get("queue") or []),
                          "bytes": None}
            summary = self._summary(source_row, live=True, live_record=live_record)
            value = record if view == "raw" else {
                "messages": _view_messages(record.get("messages")),
                "queue": _view_messages(record.get("queue")),
            }
        else:
            row = self._store().load(user)
            if row is None:
                return {"ok": False, "error": "not_found"}
            summary = self._summary(row)
            try:
                value = self._record_from_row(row, view=view)
            except ValueError as exc:
                return {"ok": False, "error": "invalid_session", "detail": str(exc)}
        text = _json_text({"summary": summary, "session": value})
        return {
            "ok": True,
            "user": user,
            "view": view,
            "summary": summary,
            "session": value,
            "sha256": _sha256(text),
            "size": len(text.encode("utf-8")),
        }

    # -------------------------------------------------------------- chunked API
    def open_stream(self, principal: Principal, user: str, *, view: str = "raw",
                    chunk_chars: int = DEFAULT_CHUNK_CHARS) -> SessionStream:
        user = str(user or "")
        if view not in ("raw", "transcript"):
            raise ValueError("invalid_view")
        if not self._can_read(principal, user, view):
            raise PermissionError("permission_denied")
        live_record = self._live_record(user)
        if live_record is not None:
            record = live_record.get("record") or {}
            source_row = {"user": user, "format": HISTORY_FORMAT,
                          "model_id": live_record.get("model_id"),
                          "saved_at": int(time.time()),
                          "rounds_since_time": int(record.get("rounds_since_time") or 0)}
            summary = self._summary(source_row, live=True, live_record=live_record)
            value = record if view == "raw" else {
                "messages": _view_messages(record.get("messages")),
                "queue": _view_messages(record.get("queue")),
            }
        else:
            row = self._store().load(user)
            if row is None:
                raise LookupError("not_found")
            summary = self._summary(row)
            value = self._record_from_row(row, view=view)
        text = _json_text({"summary": summary, "session": value})
        size = len(text.encode("utf-8"))
        if size > MAX_SESSION_BYTES:
            raise ValueError("session_too_large")
        chunk_chars = max(1024, min(int(chunk_chars or DEFAULT_CHUNK_CHARS), 64 * 1024))
        return SessionStream(
            user=user, view=view, text=text, sha256=_sha256(text), size=size,
            chunks=max(1, math.ceil(len(text) / chunk_chars)), chunk_chars=chunk_chars,
        )

    def export(self, user: str, path: str) -> str | None:
        result = self.get(self._plugin_principal(), user, view="raw")
        if not result.get("ok"):
            return None
        target = os.path.abspath(str(path))
        with open(target, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(_json_text(result.get("session") or {}))
        return target

    @staticmethod
    def _plugin_principal() -> Principal:
        return Principal(kind="plugin", name="in-process")


_SERVICE_OF = lambda: None
_SERVICE_LOCK = threading.Lock()


def attach(service_of) -> None:
    """Bind the entry module's live service accessor (it is read at call time)."""
    global _SERVICE_OF
    with _SERVICE_LOCK:
        _SERVICE_OF = service_of


def session_service() -> "SessionService | None":
    """The plugin's session read model, or None when the plugin is not loaded."""
    with _SERVICE_LOCK:
        accessor = _SERVICE_OF
    try:
        return accessor() if accessor is not None else None
    except Exception:
        return None


def session_api_version() -> int:
    return SESSION_API_VERSION
