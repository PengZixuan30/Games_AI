import json
import sqlite3
import threading


#: The format of a stored conversation record this build writes and can restore.
HISTORY_FORMAT = 1


class PublicDatabase:
    """The ``!!data`` key/value table, through one long-lived SQLite connection.

    The connection is opened once (see :func:`open_public_database`) and reused for the whole
    plugin lifetime; every method runs under one re-entrant lock, so a multi-threaded caller
    (`!!data add` commands and AI tool calls run on separate threads) can never interleave a
    read-modify-write. :meth:`append` is the atomic operation for that pattern: two concurrent
    appends both land instead of the second overwriting the first.
    """

    def __init__(self, db_path: str):
        self.db_path = db_path
        self._lock = threading.RLock()
        self._connection: sqlite3.Connection | None = None
        self._cursor: sqlite3.Cursor | None = None

    def _connect(self):
        """The one connection and its cursor (called under the lock; created on first use)."""
        if self._connection is None:
            # check_same_thread=False: the calls are serialised by `_lock`, not by one thread.
            self._connection = sqlite3.connect(self.db_path, check_same_thread=False)
            self._cursor = self._connection.cursor()
            self._cursor.execute('''
                CREATE TABLE IF NOT EXISTS public_data(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    key TEXT NOT NULL UNIQUE,
                    value TEXT NOT NULL
                )
            ''')
            self._connection.commit()
        return self._connection, self._cursor

    def close(self) -> None:
        """Close the connection (plugin unload, or a data-path change on reload)."""
        with self._lock:
            if self._connection is not None:
                try:
                    self._connection.close()
                except sqlite3.Error:
                    pass
            self._connection = None
            self._cursor = None

    def write_data(self, key: str, value: str):
        with self._lock:
            conn, cursor = self._connect()
            cursor.execute("INSERT OR REPLACE INTO public_data (key, value) VALUES (?, ?)", (key, value))
            conn.commit()

    def delete_data(self, key: str):
        with self._lock:
            conn, cursor = self._connect()
            cursor.execute("DELETE FROM public_data WHERE key = ?", (key,))
            conn.commit()

    def read_data(self, key: str) -> str | None:
        with self._lock:
            _conn, cursor = self._connect()
            cursor.execute("SELECT value FROM public_data WHERE key = ?", (key,))
            result = cursor.fetchone()
        return result[0] if result else None

    def append(self, key: str, value: str) -> str:
        """Read, concatenate and write one key atomically; returns the new value."""
        with self._lock:
            conn, cursor = self._connect()
            cursor.execute("SELECT value FROM public_data WHERE key = ?", (key,))
            row = cursor.fetchone()
            new_value = str(value) if row is None else str(row[0]) + str(value)
            cursor.execute("INSERT OR REPLACE INTO public_data (key, value) VALUES (?, ?)",
                           (key, new_value))
            conn.commit()
            return new_value

    def data_list(self) -> list[tuple[str, str]]:
        with self._lock:
            _conn, cursor = self._connect()
            cursor.execute("SELECT key, value FROM public_data")
            return cursor.fetchall()

    def get_all_key(self) -> list[str]:
        with self._lock:
            _conn, cursor = self._connect()
            cursor.execute("SELECT key FROM public_data")
            return [row[0] for row in cursor.fetchall()]


# ── the plugin-lifetime singleton ─────────────────────────────────────────────
_public_lock = threading.RLock()
_public_db: PublicDatabase | None = None
_public_db_path: str | None = None


def open_public_database(path: str) -> PublicDatabase:
    """Open (or re-open, when the path changed) the one public database of this plugin load."""
    global _public_db, _public_db_path
    with _public_lock:
        if _public_db is not None and _public_db_path == path:
            return _public_db
        if _public_db is not None:
            _public_db.close()
        _public_db = PublicDatabase(path)
        _public_db_path = path
        _public_db._connect()          # fail at load, not on the first command
        return _public_db


def public_database() -> PublicDatabase:
    """The open public database (``open_public_database`` must have run)."""
    with _public_lock:
        if _public_db is None:
            raise RuntimeError("the public database is not open (open_public_database first)")
        return _public_db


def close_public_database() -> None:
    """Close and drop the singleton (plugin unload)."""
    global _public_db, _public_db_path
    with _public_lock:
        if _public_db is not None:
            _public_db.close()
        _public_db = None
        _public_db_path = None


def _payload_counts(payload: str) -> tuple[int | None, int | None]:
    """The message and queue counts of a JSON conversation record.

    ``(None, None)`` when the payload cannot be read as a JSON object: a malformed payload is
    stored anyway (it is just a row a later load will skip), and the counts simply stay unknown.
    A readable record without the two keys counts as empty rather than unknown.
    """
    try:
        record = json.loads(str(payload))
    except (TypeError, ValueError):
        return None, None
    if not isinstance(record, dict):
        return None, None
    messages = record.get("messages")
    queue = record.get("queue")
    message_count = len(messages) if isinstance(messages, list) else 0
    queue_count = len(queue) if isinstance(queue, list) else 0
    return message_count, queue_count


class ChatHistoryStore:
    """Every stored conversation, one row per user, in its own table of the public database file.

    Kept in the same SQLite file as ``public_data`` rather than in a file of its own: it is
    ``config/games_ai/database/public_database.db`` either way, but a **different table**, so
    ``!!data`` and the conversations never touch each other's rows. One row holds the whole
    conversation -- the message list, the pending queue and the lifetime token counters -- as
    JSON, which makes every write a single UPSERT and every read a single SELECT.

    Like :class:`PublicDatabase` the store keeps **one** connection for its whole life and every
    method runs under one re-entrant lock, so a round finishing on a worker thread and a
    ``!!ask context`` on the server thread cannot interleave. The metadata columns
    (``message_count``/``queue_count``) let a listing show how big a conversation is without
    reading its payload.

    MCDR never deletes a plugin's data folder (not on unload, reload, update or plugin removal),
    so a conversation stored here survives all of them. Deleting that database file is the one
    way to lose both ``!!data`` and every conversation.
    """

    def __init__(self, db_path: str):
        self.db_path = db_path
        self._lock = threading.RLock()
        self._connection: sqlite3.Connection | None = None
        self._cursor: sqlite3.Cursor | None = None

    def _connect(self):
        """The one connection and its cursor (created lazily on first use)."""
        if self._connection is None:
            # check_same_thread=False: the calls are serialised by `_lock`, not by one thread.
            self._connection = sqlite3.connect(self.db_path, check_same_thread=False)
            self._cursor = self._connection.cursor()
            self._cursor.execute("PRAGMA busy_timeout = 5000")
            self._cursor.execute('''
                CREATE TABLE IF NOT EXISTS chat_history(
                    user TEXT PRIMARY KEY,
                    format INTEGER NOT NULL,
                    model_id TEXT,
                    saved_at INTEGER NOT NULL,
                    rounds_since_time INTEGER NOT NULL DEFAULT 0,
                    payload TEXT NOT NULL,
                    message_count INTEGER,
                    queue_count INTEGER
                )
            ''')
            self._migrate_locked()
            self._connection.commit()
        return self._connection, self._cursor

    def _migrate_locked(self) -> None:
        """Add the metadata columns a table written by an older build does not have.

        Existing rows keep NULL counts: the payloads are not re-read here (a large history must
        not slow the plugin load down), so an old row has no counts until it is saved again.
        """
        _conn, cursor = self._connection, self._cursor
        cursor.execute("PRAGMA table_info(chat_history)")
        columns = {str(row[1]) for row in cursor.fetchall()}
        if "message_count" not in columns:
            cursor.execute("ALTER TABLE chat_history ADD COLUMN message_count INTEGER")
        if "queue_count" not in columns:
            cursor.execute("ALTER TABLE chat_history ADD COLUMN queue_count INTEGER")

    def close(self) -> None:
        """Close the connection (plugin unload, or a data-path change on reload)."""
        with self._lock:
            if self._connection is not None:
                try:
                    self._connection.close()
                except sqlite3.Error:
                    pass
            self._connection = None
            self._cursor = None

    def save(self, user: str, format_version: int, model_id: str | None, saved_at: int,
             rounds_since_time: int, payload: str) -> None:
        """Create or overwrite the row of one user (one statement, so a row is never half written)."""
        message_count, queue_count = _payload_counts(payload)
        with self._lock:
            conn, cursor = self._connect()
            cursor.execute(
                "INSERT OR REPLACE INTO chat_history "
                "(user, format, model_id, saved_at, rounds_since_time, payload, "
                "message_count, queue_count) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (str(user), int(format_version), model_id, int(saved_at), int(rounds_since_time),
                 str(payload), message_count, queue_count),
            )
            conn.commit()

    def load_all(self) -> list[dict]:
        """Every stored conversation, newest first is not needed: the payload decides everything."""
        with self._lock:
            _conn, cursor = self._connect()
            cursor.execute(
                "SELECT user, format, model_id, saved_at, rounds_since_time, payload "
                "FROM chat_history"
            )
            rows = cursor.fetchall()
            return [
                {
                    "user": row[0],
                    "format": row[1],
                    "model_id": row[2],
                    "saved_at": row[3],
                    "rounds_since_time": row[4],
                    "payload": row[5],
                }
                for row in rows
            ]

    def load(self, user: str) -> dict | None:
        """One stored conversation (payload included), or None when this user has no row."""
        with self._lock:
            _conn, cursor = self._connect()
            cursor.execute(
                "SELECT user, format, model_id, saved_at, rounds_since_time, payload, "
                "message_count, queue_count FROM chat_history WHERE user = ?",
                (str(user),),
            )
            row = cursor.fetchone()
        if row is None:
            return None
        return {
            "user": row[0],
            "format": row[1],
            "model_id": row[2],
            "saved_at": row[3],
            "rounds_since_time": row[4],
            "payload": row[5],
            "message_count": row[6],
            "queue_count": row[7],
        }

    def list_metadata(self) -> list[dict]:
        """Every row's metadata, newest first, without reading any payload."""
        with self._lock:
            _conn, cursor = self._connect()
            cursor.execute(
                "SELECT user, format, model_id, saved_at, rounds_since_time, message_count, "
                "queue_count, length(CAST(payload AS BLOB)) AS bytes "
                "FROM chat_history ORDER BY saved_at DESC"
            )
            rows = cursor.fetchall()
            return [
                {
                    "user": row[0],
                    "format": row[1],
                    "model_id": row[2],
                    "saved_at": row[3],
                    "rounds_since_time": row[4],
                    "message_count": row[5],
                    "queue_count": row[6],
                    "bytes": row[7],
                }
                for row in rows
            ]

    def count(self) -> int:
        """How many conversations are stored."""
        with self._lock:
            _conn, cursor = self._connect()
            cursor.execute("SELECT COUNT(*) FROM chat_history")
            row = cursor.fetchone()
        return int(row[0]) if row else 0

    def delete(self, user: str) -> int:
        """Delete one conversation; returns how many rows were removed (0 or 1)."""
        with self._lock:
            conn, cursor = self._connect()
            cursor.execute("DELETE FROM chat_history WHERE user = ?", (str(user),))
            removed = cursor.rowcount
            conn.commit()
            return max(0, int(removed))

    def delete_all(self) -> None:
        with self._lock:
            conn, cursor = self._connect()
            cursor.execute("DELETE FROM chat_history")
            conn.commit()


# ── the plugin-lifetime history singleton ─────────────────────────────────────
_history_lock = threading.RLock()
_chat_history: ChatHistoryStore | None = None
_chat_history_path: str | None = None


def open_chat_history(path: str) -> ChatHistoryStore:
    """Open (or re-open, when the path changed) the one history store of this plugin load."""
    global _chat_history, _chat_history_path
    with _history_lock:
        if _chat_history is not None and _chat_history_path == path:
            return _chat_history
        if _chat_history is not None:
            _chat_history.close()
        _chat_history = ChatHistoryStore(path)
        _chat_history_path = path
        _chat_history._connect()       # fail at load, not on the first round
        return _chat_history


def chat_history() -> ChatHistoryStore:
    """The open history store (``open_chat_history`` must have run)."""
    with _history_lock:
        if _chat_history is None:
            raise RuntimeError("the chat history store is not open (open_chat_history first)")
        return _chat_history


def close_chat_history() -> None:
    """Close and drop the singleton (plugin unload)."""
    global _chat_history, _chat_history_path
    with _history_lock:
        if _chat_history is not None:
            _chat_history.close()
        _chat_history = None
        _chat_history_path = None
