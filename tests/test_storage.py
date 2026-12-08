import json
import sqlite3

import pytest

from tp4by.storage import Store


def test_records_load_every_persisted_key_from_the_index(tmp_path):
    store = Store(tmp_path / "state.sqlite3")
    try:
        with store.db:
            store.db.execute(
                "INSERT INTO records(id,event_key,business_no,origin,route,media,source,caption_key,up_channel) "
                "VALUES (1,'e','123456','from','up',?,'{}','text:sha256:abc','up')",
                (json.dumps([{"key": "image:phash:1", "path": "p"}]),),
            )
            store.db.executemany(
                "INSERT INTO media_hashes VALUES (?,?)",
                [(1, "image:phash:1"), (1, "text:sha256:abc")],
            )
        record = store.records()[1]
        assert record["hashes"] == {"image:phash:1", "text:sha256:abc"}
        assert record["caption_key"] == "text:sha256:abc"
        assert record["up_channel"] == "up"
    finally:
        store.close()


def test_single_up_database_is_migrated_in_place(tmp_path):
    path = tmp_path / "old.sqlite3"
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE records (
            id INTEGER PRIMARY KEY, event_key TEXT UNIQUE NOT NULL,
            business_no TEXT NOT NULL, origin TEXT NOT NULL, route TEXT NOT NULL,
            media TEXT NOT NULL, source TEXT NOT NULL
        );
        CREATE TABLE media_hashes (
            record_id INTEGER NOT NULL, hash TEXT NOT NULL, PRIMARY KEY(record_id, hash)
        );
        CREATE TABLE up_groups (
            signature TEXT PRIMARY KEY, members TEXT NOT NULL, messages TEXT NOT NULL
        );
    """)
    db.execute(
        "INSERT INTO records VALUES (1,'e','123456','up','up','[]','{}')",
    )
    db.execute("INSERT INTO media_hashes VALUES (1,'image:phash:A')")
    db.execute("INSERT INTO up_groups VALUES ('sig','[1]','[10]')")
    db.commit()
    db.close()

    store = Store(path)
    try:
        columns = {row[1] for row in store.db.execute("PRAGMA table_info(records)")}
        assert {"caption_key", "up_channel"} <= columns
        group_columns = {row[1] for row in store.db.execute("PRAGMA table_info(up_groups)")}
        assert "channel" in group_columns
        record = store.records()[1]
        assert record["up_channel"] == "up"
        assert record["hashes"] == {"image:phash:A"}
        group = store.db.execute("SELECT * FROM up_groups").fetchone()
        assert (group["channel"], group["signature"], group["members"], group["messages"]) == (
            "up",
            "sig",
            "[1]",
            "[10]",
        )
    finally:
        store.close()


def test_up_channel_names_are_pinned_to_the_same_chat(tmp_path):
    store = Store(tmp_path / "state.sqlite3")
    try:
        store.pin_up_channels({"up": -1003, "up2": -1004})
        store.pin_up_channels({"up": -1003, "up2": -1004, "up3": -1005})
        with pytest.raises(ValueError, match="UP 频道映射已变化"):
            store.pin_up_channels({"up": -1003, "up2": -9999})
        assert {row["channel"]: row["chat"] for row in store.db.execute("SELECT * FROM up_channel_map")} == {
            "up": -1003,
            "up2": -1004,
            "up3": -1005,
        }
    finally:
        store.close()
