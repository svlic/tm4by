from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class Store:
    """One SQLite connection, owned by the single async writer worker."""

    def __init__(self, path: str | Path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            PRAGMA foreign_keys=ON;
            CREATE TABLE IF NOT EXISTS jobs (
                id INTEGER PRIMARY KEY, event_key TEXT UNIQUE NOT NULL,
                payload TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
                attempts INTEGER NOT NULL DEFAULT 0, next_at REAL NOT NULL DEFAULT 0,
                plan TEXT, error TEXT, report TEXT
            );
            CREATE TABLE IF NOT EXISTS records (
                id INTEGER PRIMARY KEY, event_key TEXT UNIQUE NOT NULL,
                business_no TEXT NOT NULL, origin TEXT NOT NULL, route TEXT NOT NULL,
                media TEXT NOT NULL, source TEXT NOT NULL,
                caption_key TEXT, up_channel TEXT
            );
            CREATE INDEX IF NOT EXISTS records_number ON records(business_no);
            -- Indexes every dedupe key: typed media hashes and the optional
            -- caption text key. `records.media` still lists only visible media.
            CREATE TABLE IF NOT EXISTS media_hashes (
                record_id INTEGER NOT NULL REFERENCES records(id), hash TEXT NOT NULL,
                PRIMARY KEY(record_id, hash)
            );
            CREATE INDEX IF NOT EXISTS hash_lookup ON media_hashes(hash);
            CREATE TABLE IF NOT EXISTS manual_operations (
                record_id INTEGER PRIMARY KEY REFERENCES records(id), seeds TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS down_hashes (hash TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS archives (
                record_id INTEGER NOT NULL REFERENCES records(id), channel TEXT NOT NULL,
                messages TEXT NOT NULL, PRIMARY KEY(record_id, channel)
            );
            -- Each configured UP channel is an independent aggregation directory.
            CREATE TABLE IF NOT EXISTS up_groups (
                channel TEXT NOT NULL, signature TEXT NOT NULL,
                members TEXT NOT NULL, messages TEXT NOT NULL,
                PRIMARY KEY(channel, signature)
            );
            -- Pin positional UP names (up, up2, ...) to actual chats so a later
            -- reorder cannot silently move historical groups to another channel.
            CREATE TABLE IF NOT EXISTS up_channel_map (
                channel TEXT PRIMARY KEY, chat INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS cursors (
                chat INTEGER PRIMARY KEY, message INTEGER NOT NULL, floor INTEGER NOT NULL
            );
        """)
        self._migrate()

    def _migrate(self) -> None:
        """Upgrade a database created by the single-UP implementation."""
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(records)")}
        group_columns = {row[1] for row in self.db.execute("PRAGMA table_info(up_groups)")}
        with self.db:
            if "caption_key" not in columns:
                self.db.execute("ALTER TABLE records ADD COLUMN caption_key TEXT")
            if "up_channel" not in columns:
                self.db.execute("ALTER TABLE records ADD COLUMN up_channel TEXT")
                self.db.execute("UPDATE records SET up_channel='up' WHERE route='up'")
            if "channel" not in group_columns:
                # The old primary key was signature alone. Rebuild once so the
                # same signature can exist independently in several UP channels.
                self.db.executescript("""
                    ALTER TABLE up_groups RENAME TO up_groups_single;
                    CREATE TABLE up_groups (
                        channel TEXT NOT NULL, signature TEXT NOT NULL,
                        members TEXT NOT NULL, messages TEXT NOT NULL,
                        PRIMARY KEY(channel, signature)
                    );
                    INSERT INTO up_groups(channel,signature,members,messages)
                        SELECT 'up',signature,members,messages FROM up_groups_single;
                    DROP TABLE up_groups_single;
                """)

    def enqueue(self, payload: dict) -> bool:
        with self.db:
            cursor = self.db.execute(
                "INSERT OR IGNORE INTO jobs(event_key,payload) VALUES (?,?)",
                (payload["event_key"], encode(payload)),
            )
        return cursor.rowcount == 1

    def pin_up_channels(self, channels: dict[str, int]) -> None:
        """Persist the UP name -> chat mapping; refuse reordering or replacement."""
        stored = {row["channel"]: row["chat"] for row in self.db.execute("SELECT channel,chat FROM up_channel_map")}
        conflicts = [
            f"{key}: {stored[key]} -> {chat}" for key, chat in channels.items() if key in stored and stored[key] != chat
        ]
        if conflicts:
            raise ValueError(
                "UP 频道映射已变化（"
                + "; ".join(conflicts)
                + "）；up/up2/... 依赖稳定顺序，请恢复原配置或使用新的数据目录"
            )
        with self.db:
            self.db.executemany(
                "INSERT OR IGNORE INTO up_channel_map(channel,chat) VALUES (?,?)",
                channels.items(),
            )

    def next_job(self):
        # Do not overtake a sleeping retry: plans assume sequential business events.
        row = self.db.execute("SELECT * FROM jobs WHERE status='pending' ORDER BY id LIMIT 1").fetchone()
        return row if row and row["next_at"] <= time.time() else None

    def records(self) -> dict[int, dict]:
        result = {}
        for row in self.db.execute("SELECT * FROM records ORDER BY id"):
            item = dict(row)
            item["media"] = json.loads(item["media"])
            item["source"] = json.loads(item["source"])
            item["hashes"] = set()
            result[item["id"]] = item
        for row in self.db.execute("SELECT record_id,hash FROM media_hashes"):
            if row["record_id"] in result:
                result[row["record_id"]]["hashes"].add(row["hash"])
        return result

    def close(self):
        self.db.close()
