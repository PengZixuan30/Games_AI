"""ChatHistoryStore: one long-lived connection, metadata counts and the singleton lifecycle.

The same promise ``test_public_database.py`` makes for ``!!data`` holds for the conversations: the
store opens **one** SQLite connection per load, every call reuses it under one re-entrant lock, and
a close/reopen or a data-path change does not leak the old handle. The metadata columns let a
listing show how big a conversation is without reading its payload; a table written by an older
build gets those columns added in place, with the old rows still readable.

Every store created here is closed by its fixture: on Windows an open SQLite handle keeps the
temporary folder from being removed.
"""
import json
import sqlite3
import threading

import pytest

from games_ai.core import database
from games_ai.core.database import (HISTORY_FORMAT, ChatHistoryStore, chat_history,
                                    close_chat_history, open_chat_history)


OLD_SCHEMA = """
    CREATE TABLE chat_history(
        user TEXT PRIMARY KEY,
        format INTEGER NOT NULL,
        model_id TEXT,
        saved_at INTEGER NOT NULL,
        rounds_since_time INTEGER NOT NULL DEFAULT 0,
        payload TEXT NOT NULL
    )
"""


@pytest.fixture(autouse=True)
def clean_singleton():
    close_chat_history()
    yield
    close_chat_history()


@pytest.fixture
def store(tmp_path):
    history_store = ChatHistoryStore(str(tmp_path / "history.db"))
    yield history_store
    history_store.close()


def record(messages=(), queue=()):
    return json.dumps({"messages": list(messages), "queue": list(queue)})


def test_one_connection_is_reused_for_the_whole_store(tmp_path, monkeypatch):
    opened = []
    real_connect = sqlite3.connect

    def counting_connect(*args, **kwargs):
        opened.append((args, kwargs))
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(database.sqlite3, "connect", counting_connect)
    history_store = ChatHistoryStore(str(tmp_path / "history.db"))
    try:
        history_store.save("Steve", HISTORY_FORMAT, "main", 111, 2,
                           record([{"role": "user", "content": "hi"}]))
        assert len(opened) == 1, f"the first call opens the one connection: {len(opened)}"
        assert opened[0][1].get("check_same_thread") is False, \
            "the single connection is shared by the locked threads"
        connection = history_store._connection
        assert connection is not None
        assert connection.execute("PRAGMA busy_timeout").fetchone()[0] == 5000, \
            "a write waits for a competing connection instead of failing at once"

        history_store.load("Steve")
        history_store.load_all()
        history_store.list_metadata()
        history_store.count()
        history_store.save("Steve", HISTORY_FORMAT, "main", 112, 3,
                           record([{"role": "user", "content": "again"}]))
        history_store.delete("nobody")
        history_store.delete_all()

        assert len(opened) == 1, f"every call reuses it: {len(opened)} connection(s) opened"
        assert history_store._connection is connection and history_store._cursor is not None
    finally:
        history_store.close()


def test_save_load_metadata_and_count(store):
    payload = record([{"role": "user", "content": "hi"},
                      {"role": "assistant", "content": "hello"}],
                     [{"role": "user", "content": "queued"}])
    store.save("Steve", HISTORY_FORMAT, "main", 111, 3, payload)

    row = store.load("Steve")
    assert row == {
        "user": "Steve",
        "format": HISTORY_FORMAT,
        "model_id": "main",
        "saved_at": 111,
        "rounds_since_time": 3,
        "payload": payload,
        "message_count": 2,
        "queue_count": 1,
    }, f"the row comes back with its counts: {row}"
    assert store.load("Nobody") is None, "a missing user is None, not an error"
    assert store.count() == 1

    [metadata] = store.list_metadata()
    assert metadata == {
        "user": "Steve",
        "format": HISTORY_FORMAT,
        "model_id": "main",
        "saved_at": 111,
        "rounds_since_time": 3,
        "message_count": 2,
        "queue_count": 1,
        "bytes": len(payload.encode("utf-8")),
    }, f"the metadata never carries the payload but its byte size: {metadata}"
    assert "payload" not in metadata

    store.save("Older", HISTORY_FORMAT, "other", 100, 0, record())
    listing = store.list_metadata()
    assert [entry["user"] for entry in listing] == ["Steve", "Older"], \
        f"the newest saved_at comes first: {[entry['user'] for entry in listing]}"
    assert (listing[1]["message_count"], listing[1]["queue_count"]) == (0, 0), \
        f"a record without messages counts as empty: {listing[1]}"
    assert store.count() == 2


def test_a_malformed_payload_is_stored_with_unknown_counts(store):
    store.save("Bad", HISTORY_FORMAT, "main", 5, 0, "{not json")
    store.save("NotObject", HISTORY_FORMAT, "main", 6, 0, "[1, 2]")

    for user in ("Bad", "NotObject"):
        row = store.load(user)
        assert row is not None, f"{user} is stored even though its payload cannot be read"
        assert row["message_count"] is None and row["queue_count"] is None, \
            f"{user} gets unknown counts instead of a failed save: {row}"
    by_user = {entry["user"]: entry for entry in store.list_metadata()}
    assert (by_user["Bad"]["message_count"], by_user["Bad"]["queue_count"]) == (None, None)


def test_an_old_table_gets_the_metadata_columns_without_a_backfill(tmp_path):
    path = str(tmp_path / "old.db")
    old_payload = record([{"role": "user", "content": "kept from the old build"}])
    connection = sqlite3.connect(path)
    try:
        connection.execute(OLD_SCHEMA)
        connection.execute(
            "INSERT INTO chat_history "
            "(user, format, model_id, saved_at, rounds_since_time, payload) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            ("Old", 1, "main", 42, 1, old_payload),
        )
        connection.commit()
    finally:
        connection.close()

    history_store = ChatHistoryStore(path)
    try:
        with history_store._lock:
            _conn, cursor = history_store._connect()
            cursor.execute("PRAGMA table_info(chat_history)")
            columns = {str(row[1]) for row in cursor.fetchall()}
        assert {"message_count", "queue_count"} <= columns, \
            f"opening the old table adds the metadata columns: {columns}"

        assert history_store.load_all() == [{
            "user": "Old",
            "format": 1,
            "model_id": "main",
            "saved_at": 42,
            "rounds_since_time": 1,
            "payload": old_payload,
        }], "the old row still loads unchanged"
        old = history_store.load("Old")
        assert old is not None and old["message_count"] is None and old["queue_count"] is None, \
            f"the payload was not re-read to backfill the counts: {old}"

        history_store.save("Old", HISTORY_FORMAT, "main", 43, 2,
                           record([{"role": "user", "content": "a"}], []))
        saved = history_store.load("Old")
        assert saved is not None and (saved["message_count"], saved["queue_count"]) == (1, 0), \
            f"the next save fills the counts in: {saved}"
    finally:
        history_store.close()


def test_close_then_reopen_reconnects_lazily(store):
    store.save("Steve", HISTORY_FORMAT, "main", 1, 0,
               record([{"role": "user", "content": "hi"}]))
    old_connection = store._connection
    assert old_connection is not None

    store.close()
    assert store._connection is None and store._cursor is None, "close drops both handles"

    row = store.load("Steve")
    assert row is not None and row["user"] == "Steve", "the next call reconnects on its own"
    assert store._connection is not None and store._connection is not old_connection
    assert store.count() == 1


def test_the_singleton_closes_and_reopens(tmp_path):
    path = str(tmp_path / "history.db")
    first = open_chat_history(path)
    assert open_chat_history(path) is first, "the same path returns the same store"
    assert chat_history() is first
    first.save("Steve", HISTORY_FORMAT, "main", 1, 0,
               record([{"role": "user", "content": "hi"}]))

    close_chat_history()
    assert first._connection is None, "closing the singleton closes its connection"
    with pytest.raises(RuntimeError):
        chat_history()

    second = open_chat_history(path)
    assert second is not first and second._connection is not None
    assert chat_history() is second
    assert second.load("Steve") is not None, "the data survived the close"


def test_switching_the_path_closes_the_previous_connection(tmp_path):
    first = open_chat_history(str(tmp_path / "one.db"))
    first.save("Steve", HISTORY_FORMAT, "main", 1, 0,
               record([{"role": "user", "content": "hi"}]))
    assert first.count() == 1

    second = open_chat_history(str(tmp_path / "two.db"))
    assert second is not first and chat_history() is second
    assert first._connection is None and first._cursor is None, \
        "the previous database is closed before the new one is used"
    assert second.load("Steve") is None and second.count() == 0, \
        "the new database is a different file"


def test_concurrent_saves_and_reads_keep_every_row_intact(store):
    writers = 8
    readers = 4
    rounds = 25
    barrier = threading.Barrier(writers + readers)
    failures = []

    def write(index):
        try:
            barrier.wait(10)
            for round_no in range(rounds):
                store.save(
                    f"P{index}", HISTORY_FORMAT, "main", index * 1000 + round_no, round_no,
                    record([{"role": "user", "content": f"{index}-{round_no}"}],
                           [{"role": "user", "content": "queued"}]),
                )
        except BaseException as exc:      # noqa: BLE001 - reported to the test thread
            failures.append(exc)

    def read():
        try:
            barrier.wait(10)
            for _ in range(rounds):
                # Two separate calls, so a writer may legitimately land between them: a reader
                # only has to see intact rows, never a consistent point-in-time snapshot.
                rows = store.load_all()
                metadata = store.list_metadata()
                assert len(rows) <= writers, f"a reader sees at most one row per writer: {rows}"
                assert len(metadata) <= writers, f"...in the metadata too: {metadata}"
                for row in rows:
                    parsed = json.loads(row["payload"])
                    assert isinstance(parsed.get("messages"), list), f"a row is intact: {row}"
                for entry in metadata:
                    assert entry["bytes"] > 0 and "payload" not in entry
        except BaseException as exc:      # noqa: BLE001
            failures.append(exc)

    threads = [threading.Thread(target=write, args=(index,)) for index in range(writers)]
    threads += [threading.Thread(target=read) for _ in range(readers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)

    assert not any(thread.is_alive() for thread in threads), "every thread finished"
    assert failures == [], f"no save or read failed: {failures!r}"
    assert store.count() == writers, f"one row per writer survived: {store.count()}"
    for index in range(writers):
        row = store.load(f"P{index}")
        assert row is not None, f"writer {index}'s row is still there"
        assert (row["message_count"], row["queue_count"]) == (1, 1), \
            f"its counts match its payload: {row}"
        assert json.loads(row["payload"])["messages"][0]["content"].startswith(f"{index}-"), \
            "no write of another thread overwrote it"
    with store._lock:
        assert store._connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok", \
            "SQLite finds no corruption"


def test_the_core_package_exports_the_history_api():
    from games_ai import core

    assert core.HISTORY_FORMAT == HISTORY_FORMAT == 1
    assert core.open_chat_history is open_chat_history
    assert core.chat_history is chat_history
    assert core.close_chat_history is close_chat_history
