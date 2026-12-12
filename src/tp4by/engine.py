from __future__ import annotations

import hashlib
import json
import logging
import re
import time
import unicodedata
from dataclasses import dataclass
from typing import Protocol

from telethon.errors import FloodWaitError, SlowModeWaitError

from .storage import Store, encode

log = logging.getLogger(__name__)
NUMBER = re.compile(r"(?<!\d)[0-9]{6,7}(?!\d)")
CAPTION_PREFIX = "text:sha256:"
CAPTION_SPACING = re.compile(r"[\s\u00ad\u200b\u2060\ufeff]+")


class Gateway(Protocol):
    async def prepare(self, payload: dict) -> list[dict]: ...
    async def send(self, channel: str, spec: dict, token: str) -> list[int]: ...
    async def delete(self, channel: str, ids: list[int]) -> None: ...


@dataclass(frozen=True)
class CaptionRule:
    """Extract the first text between a start and an end pattern.

    The patterns use Python regular-expression syntax. The extracted value is
    stripped of spacing throughout before NFC normalization. Empty matches
    do not create duplicate keys.
    """

    start: re.Pattern[str]
    end: re.Pattern[str]

    @classmethod
    def from_patterns(cls, start: str, end: str) -> CaptionRule:
        return cls(re.compile(start), re.compile(end))

    def extract(self, text: str) -> str | None:
        if not text:
            return None
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        opening = self.start.search(text)
        if opening is None:
            return None
        closing = self.end.search(text, opening.end())
        if closing is None:
            return None
        value = CAPTION_SPACING.sub("", text[opening.end() : closing.start()])
        return unicodedata.normalize("NFC", value) or None

    def key(self, text: str) -> str | None:
        value = self.extract(text)
        if value is None:
            return None
        return CAPTION_PREFIX + hashlib.sha256(value.encode("utf-8")).hexdigest()


def business_number(text: str) -> str:
    match = NUMBER.search(text)
    if match is None:
        raise ValueError("必须包含 6/7 位业务编号")
    return match.group()


def expand(records: dict[int, dict], seeds: set[int], links=()) -> set[int]:
    """Number links are explicit historical edges, never a live number rule."""
    selected = set(seeds) & records.keys()
    hashes = set().union(*(records[r]["hashes"] for r in selected)) if selected else set()
    while True:
        added = {rid for rid, r in records.items() if r["hashes"] & hashes} - selected
        for link in links:
            if selected.intersection(link):
                added.update(set(link) & records.keys() - selected)
        if not added:
            return selected
        selected.update(added)
        hashes.update(*(records[r]["hashes"] for r in added))


def presentation(records: list[dict]) -> tuple[list[dict], str]:
    copies = {}
    for record in records:
        for item in record["media"]:
            copies.setdefault(item["key"], []).append(item["path"])
    media, numbers = [], []
    for record in records:
        if record["business_no"] not in numbers:
            numbers.append(record["business_no"])
        for item in record["media"]:
            if item["key"] in copies:
                # Persist all copies; gateway can try the next if the earliest cache is unavailable.
                media.append({**item, "copies": list(dict.fromkeys(copies.pop(item["key"])))})
    return media, " ".join(numbers)


def batches(media: list[dict], caption: str) -> list[dict]:
    long_caption = len(caption.encode("utf-16-le")) // 2 > 1024
    result = []
    for item in media:
        # Documents cannot share a Telegram album with photos/videos. Preserve order.
        if (
            not result
            or len(result[-1]["items"]) == 10
            or bool(result[-1]["items"][0].get("as_document")) != bool(item.get("as_document"))
        ):
            result.append({"type": "media", "items": [], "caption": "" if long_caption else caption})
        result[-1]["items"].append(item)
    if long_caption:
        text = ""
        for number in caption.split():
            if len(text) + len(number) + 1 > 4096:
                result.append({"type": "text", "text": text})
                text = ""
            text = f"{text} {number}".strip()
        if text:
            result.append({"type": "text", "text": text})
    return result


class Engine:
    def __init__(
        self,
        store: Store,
        gateway: Gateway,
        retries: int = 5,
        caption_rule: CaptionRule | None = None,
        up_channels: tuple[str, ...] = ("up",),
    ):
        self.store, self.gateway, self.retries = store, gateway, retries
        self.caption_rule = caption_rule
        self.up_channels = tuple(up_channels)
        if not self.up_channels:
            raise ValueError("至少需要一个 UP 频道")
        self._default_up = self.up_channels[0]
        # Older versions left unpublished failed jobs in the classification indexes.
        with store.db:
            failed = store.db.execute(
                "SELECT * FROM jobs WHERE status='failed' AND plan IS NOT NULL ORDER BY id DESC"
            ).fetchall()
            dirty_legacy = any(
                "sends" in (plan := json.loads(job["plan"]))
                and "undo" not in plan
                and not plan.get("published")
                and not plan.get("abandoned")
                for job in failed
            )
            if dirty_legacy:
                # A legacy pending plan may depend on failed history. Preserve its
                # partial sends for MAN rather than resume an invalid classification.
                for job in store.db.execute(
                    "SELECT * FROM jobs WHERE status='pending' AND plan IS NOT NULL ORDER BY id DESC"
                ).fetchall():
                    if not json.loads(job["plan"]).get("published"):
                        self._abandon(job)
                        store.db.execute(
                            "UPDATE jobs SET status='failed',next_at=0,error=? WHERE id=?",
                            ("旧失败历史已撤回，依赖该历史的未发布计划转 MAN", job["id"]),
                        )
            for job in failed:
                self._abandon(job)

        unknown = {
            channel
            for record in store.records().values()
            if record["route"] == "up"
            for channel in [self._channel(record)]
            if channel not in self.up_channels
        }
        unknown.update(
            row[0]
            for row in store.db.execute("SELECT DISTINCT channel FROM up_groups")
            if row[0] not in self.up_channels
        )
        if unknown:
            raise ValueError(
                f"数据库中存在未配置的 UP 频道：{', '.join(sorted(unknown))}；请恢复配置或先人工处理这些聚合"
            )

    def _channel(self, record: dict) -> str:
        return record.get("up_channel") or self._default_up

    def _abandon(self, job):
        """Discard provisional business state, not remotely sent media or failure evidence."""
        plan = json.loads(job["plan"]) if job["plan"] else {}
        if "sends" not in plan or plan.get("published") or plan.get("abandoned"):
            return
        db = self.store.db
        record = db.execute("SELECT id FROM records WHERE event_key=?", (job["event_key"],)).fetchone()
        if "undo" in plan:
            undo = plan["undo"]
        else:
            # Legacy plans have no snapshot. Published mappings are the available
            # evidence of successful history; never infer success from route alone.
            routes = {}
            channels = {}
            for row in db.execute("SELECT record_id,channel FROM archives"):
                previous = routes.get(row[0])
                if previous != "down":
                    routes[row[0]] = row[1]
            for row in db.execute("SELECT channel,members FROM up_groups"):
                for rid in json.loads(row["members"]):
                    if routes.get(rid) != "down":
                        routes[rid] = "up"
                        channels[rid] = row["channel"]
            undo = {
                "routes": [[rid, route, channels.get(rid)] for rid, route in routes.items()],
                "down_hashes": [
                    row[0]
                    for row in db.execute(
                        "SELECT hash FROM down_hashes EXCEPT "
                        "SELECT h.hash FROM media_hashes h JOIN archives a ON a.record_id=h.record_id "
                        "WHERE a.channel='down'"
                    )
                ],
            }
            # A later legacy job may already have successfully archived this input.
            if record and record[0] in routes:
                record = None
        if record:
            rid = record[0]
            db.execute("DELETE FROM manual_operations WHERE record_id=?", (rid,))
            db.execute("DELETE FROM media_hashes WHERE record_id=?", (rid,))
            db.execute("DELETE FROM records WHERE id=?", (rid,))
        for entry in undo["routes"]:
            rid, route = entry[0], entry[1]
            channel = entry[2] if len(entry) > 2 else None
            if route == "up" and channel is None:
                channel = self._default_up
            db.execute("UPDATE records SET route=?,up_channel=? WHERE id=?", (route, channel, rid))
        db.executemany("DELETE FROM down_hashes WHERE hash=?", [(h,) for h in undo["down_hashes"]])
        plan["abandoned"] = True
        db.execute("UPDATE jobs SET plan=? WHERE id=?", (encode(plan), job["id"]))

    async def tick(self) -> bool:
        job = self.store.next_job()
        if job is None:
            return False
        payload = json.loads(job["payload"])
        try:
            if job["plan"] is None:
                media = await self.gateway.prepare(payload)
                number = business_number(payload.get("text", ""))
                if payload["origin"] == "from" and not payload.get("grouped"):
                    raise ValueError("FROM 输入必须是完整组消息")
                if not media:
                    raise ValueError("输入必须包含可处理的图片或视频")
                with self.store.db:
                    plan = self._plan(job["id"], payload, number, media)
                    self.store.db.execute(
                        "UPDATE jobs SET plan=?,payload=? WHERE id=?",
                        (encode(plan), encode(payload), job["id"]),
                    )
            else:
                plan = json.loads(job["plan"])
            await self._execute(job["id"], plan)
        except (FloodWaitError, SlowModeWaitError) as error:
            with self.store.db:
                self.store.db.execute(
                    "UPDATE jobs SET next_at=?,error=?,payload=? WHERE id=?",
                    (time.time() + error.seconds + 1, str(error), encode(payload), job["id"]),
                )
        except Exception as error:
            log.exception("Job %s failed", job["id"])
            attempts = job["attempts"] + 1
            terminal = isinstance(error, ValueError) or attempts >= self.retries
            with self.store.db:
                if terminal:
                    current = self.store.db.execute("SELECT * FROM jobs WHERE id=?", (job["id"],)).fetchone()
                    self._abandon(current)
                self.store.db.execute(
                    "UPDATE jobs SET attempts=?,next_at=?,error=?,status=?,payload=? WHERE id=?",
                    (
                        attempts,
                        0 if terminal else time.time() + min(300, 2**attempts),
                        str(error),
                        "failed" if terminal else "pending",
                        encode(payload),
                        job["id"],
                    ),
                )
        return True

    def _plan(self, job_id: int, payload: dict, number: str, media: list[dict]) -> dict:
        db = self.store.db
        old = self.store.records()
        caption_key = self.caption_rule.key(payload.get("text", "")) if self.caption_rule else None
        hashes = {item["key"] for item in media}
        if caption_key:
            hashes.add(caption_key)
        down = {row[0] for row in db.execute("SELECT hash FROM down_hashes")}
        history = set().union(*(record["hashes"] for record in old.values())) if old else set()
        origin = payload["origin"]
        route = origin
        up_channel = None
        if hashes & down:
            route = "down"
        elif origin == "from":
            matched = [
                channel
                for channel in self.up_channels
                if any(
                    record["route"] == "up" and self._channel(record) == channel and record["hashes"] & hashes
                    for record in old.values()
                )
            ]
            if matched:
                route = "up"
                up_channel = matched[0]
            elif hashes & history:
                route = "repeat"
            else:
                route = "oneshot"
        elif origin == "up":
            up_channel = payload.get("up_key") or self._default_up
            if up_channel not in self.up_channels:
                raise ValueError(f"未知的 UP 频道：{up_channel}")
            route = "up"
        rid = db.execute(
            "INSERT INTO records(event_key,business_no,origin,route,media,source,caption_key,up_channel) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (
                payload["event_key"],
                number,
                origin,
                route,
                encode(media),
                encode(payload),
                caption_key,
                up_channel if route == "up" else None,
            ),
        ).lastrowid
        db.executemany("INSERT INTO media_hashes VALUES (?,?)", [(rid, key) for key in hashes])
        records = self.store.records()
        seeds = {rid}
        if origin != "from":
            seeds.update(record_id for record_id, record in old.items() if record["business_no"] == number)
        if route == "down":
            selected, pending = set(), list(seeds)
            while pending:
                r = pending.pop()
                if r in selected:
                    continue
                selected.add(r)
                db.execute("UPDATE records SET route='down',up_channel=NULL WHERE id=?", (r,))
                for h in records[r]["hashes"]:
                    added = db.execute("INSERT OR IGNORE INTO down_hashes VALUES (?)", (h,)).rowcount
                    if added:
                        pending.extend(
                            row[0] for row in db.execute("SELECT record_id FROM media_hashes WHERE hash=?", (h,))
                        )
            if origin != "from":
                db.execute("INSERT INTO manual_operations VALUES (?,?)", (rid, encode(sorted(seeds))))
        elif route == "up":
            eligible = {
                record_id: record
                for record_id, record in records.items()
                if record["route"] != "down" and (record["route"] != "up" or self._channel(record) == up_channel)
            }
            seed_set = seeds & eligible.keys() if origin == "up" else {rid}
            if origin == "up":
                db.execute("INSERT INTO manual_operations VALUES (?,?)", (rid, encode(sorted(seed_set))))
        links = [
            set(json.loads(row[0]))
            for row in db.execute(
                "SELECT seeds FROM manual_operations m JOIN records r ON r.id=m.record_id WHERE r.origin='up'"
            )
        ]
        if route == "up":
            selected = expand(eligible, seed_set, links)
            for record_id in selected:
                db.execute("UPDATE records SET route='up',up_channel=? WHERE id=?", (up_channel, record_id))
        records = self.store.records()
        plan = {"sends": [], "groups": [], "archives": [], "cleanup": []}

        def send(channel, spec):
            index = len(plan["sends"])
            plan["sends"].append(
                {"channel": channel, "spec": spec, "ids": None, "token": f"{payload['event_key']}:{job_id}:{index}"}
            )
            return index

        for r, item in records.items():
            channel = item["route"]
            if (
                channel == "up"
                or db.execute("SELECT 1 FROM archives WHERE record_id=? AND channel=?", (r, channel)).fetchone()
            ):
                continue
            if channel == "down" and item["origin"] == "down":
                plan["archives"].append(
                    {"rid": r, "channel": channel, "ids": item["source"]["message_ids"], "steps": []}
                )
            else:
                source = item["source"]
                if source.get("replaced"):
                    # Manual UP originals were deleted after aggregation. Their
                    # cached media must be republished rather than forwarded.
                    specs = batches(item["media"], source.get("text", ""))
                else:
                    specs = [{"type": "forward", "chat_id": source["chat_id"], "message_ids": source["message_ids"]}]
                steps = [send(channel, spec) for spec in specs]
                plan["archives"].append({"rid": r, "channel": channel, "ids": [], "steps": steps})

        old_groups = {(row["channel"], row["signature"]): dict(row) for row in db.execute("SELECT * FROM up_groups")}
        by_channel = {channel: {} for channel in self.up_channels}
        for record_id, record in records.items():
            if record["route"] == "up":
                channel = self._channel(record)
                if channel not in by_channel:
                    raise ValueError(f"记录 {record_id} 属于未配置的 UP 频道：{channel}")
                by_channel[channel][record_id] = record
        retained = set()
        for channel, remaining in by_channel.items():
            while remaining:
                component = expand(remaining, {min(remaining)}, links)
                items, caption = presentation([remaining[r] for r in sorted(component)])
                signature = hashlib.sha256(encode([caption, [m["key"] for m in items]]).encode()).hexdigest()
                previous = old_groups.get((channel, signature))
                plan["groups"].append(
                    {
                        "channel": channel,
                        "signature": signature,
                        "members": sorted(component),
                        "ids": json.loads(previous["messages"]) if previous else [],
                        "steps": [] if previous else [send(channel, spec) for spec in batches(items, caption)],
                    }
                )
                retained.add((channel, signature))
                for r in component:
                    del remaining[r]
        for (channel, signature), group in old_groups.items():
            if channel in by_channel and (channel, signature) not in retained:
                plan["cleanup"].append({"channel": channel, "ids": json.loads(group["messages"])})
        for row in db.execute("SELECT * FROM archives WHERE channel='oneshot'"):
            if records[row["record_id"]]["route"] in ("up", "down"):
                plan["cleanup"].append(
                    {"channel": "oneshot", "ids": json.loads(row["messages"]), "rid": row["record_id"]}
                )
        # Only replace manual UP inputs after the entire new presentation has succeeded.
        for r, item in records.items():
            if item["origin"] == "up" and item["route"] == "up" and not item["source"].get("replaced"):
                plan["cleanup"].append(
                    {
                        "channel": item["source"].get("up_key") or self._default_up,
                        "ids": item["source"]["message_ids"],
                        "manual_rid": r,
                    }
                )
        # Pending jobs block all later business. Their mutations become history
        # only at publication; terminal pre-publication failure restores this delta.
        plan["undo"] = {
            "routes": [
                [r, item["route"], item.get("up_channel")]
                for r, item in old.items()
                if item["route"] != records[r]["route"] or item.get("up_channel") != records[r].get("up_channel")
            ],
            "down_hashes": sorted({row[0] for row in db.execute("SELECT hash FROM down_hashes")} - down),
        }
        return plan

    async def _execute(self, job_id: int, plan: dict):
        db = self.store.db
        for step in plan["sends"]:
            if step["ids"] is not None:
                continue
            step["ids"] = await self.gateway.send(step["channel"], step["spec"], step["token"])
            with db:
                db.execute("UPDATE jobs SET plan=? WHERE id=?", (encode(plan), job_id))
        if not plan.get("published"):
            with db:
                for archive in plan["archives"]:
                    ids = archive["ids"] + [mid for i in archive["steps"] for mid in plan["sends"][i]["ids"]]
                    db.execute(
                        "INSERT OR IGNORE INTO archives VALUES (?,?,?)",
                        (archive["rid"], archive["channel"], encode(ids)),
                    )
                placeholders = ",".join("?" for _ in self.up_channels)
                db.execute(f"DELETE FROM up_groups WHERE channel IN ({placeholders})", self.up_channels)
                for group in plan["groups"]:
                    channel = group.get("channel") or self._default_up
                    ids = group["ids"] + [mid for i in group["steps"] for mid in plan["sends"][i]["ids"]]
                    db.execute(
                        "INSERT INTO up_groups(channel,signature,members,messages) VALUES (?,?,?,?)",
                        (channel, group["signature"], encode(group["members"]), encode(ids)),
                    )
                plan["published"] = True
                db.execute("UPDATE jobs SET plan=? WHERE id=?", (encode(plan), job_id))
        for cleanup in plan["cleanup"]:
            if cleanup.get("done"):
                continue
            await self.gateway.delete(cleanup["channel"], cleanup["ids"])
            cleanup["done"] = True
            with db:
                if "rid" in cleanup:
                    db.execute("DELETE FROM archives WHERE record_id=? AND channel='oneshot'", (cleanup["rid"],))
                if "manual_rid" in cleanup:
                    rid = cleanup["manual_rid"]
                    source = json.loads(db.execute("SELECT source FROM records WHERE id=?", (rid,)).fetchone()[0])
                    source["replaced"] = True
                    db.execute("UPDATE records SET source=? WHERE id=?", (encode(source), rid))
                db.execute("UPDATE jobs SET plan=? WHERE id=?", (encode(plan), job_id))
        with db:
            db.execute("UPDATE jobs SET status='done' WHERE id=?", (job_id,))

    async def report_failure(self) -> bool:
        row = self.store.db.execute(
            "SELECT * FROM jobs WHERE status='failed' AND report IS NULL AND next_at<=? ORDER BY id LIMIT 1",
            (time.time(),),
        ).fetchone()
        if row is None:
            return False
        payload = json.loads(row["payload"])
        # Notification and media each use stable tokens and independent persisted progress.
        plan = json.loads(row["plan"]) if row["plan"] else {}
        phase = "归档已成功，旧消息清理失败" if plan.get("published") else "归档未成功，不计入历史"
        message = (
            f"T4BY 异常\n任务：{row['id']}\n事件：{row['event_key']}\n阶段：{phase}\n"
            f"错误：{row['error']}\n原文：{payload.get('text', '')}"
        )
        specs = [
            {"type": "text", "text": message[:2000]},
            {"type": "forward", "chat_id": payload["chat_id"], "message_ids": payload["message_ids"]},
        ]
        for i, spec in enumerate(specs):
            key = f"man:{i}"
            if key not in plan:
                try:
                    plan[key] = await self.gateway.send("man", spec, f"{row['event_key']}:man:{i}")
                except Exception as error:
                    delay = error.seconds + 1 if isinstance(error, (FloodWaitError, SlowModeWaitError)) else 60
                    log.exception("MAN unavailable for event %s; retry in %s seconds", row["event_key"], delay)
                    with self.store.db:
                        self.store.db.execute("UPDATE jobs SET next_at=? WHERE id=?", (time.time() + delay, row["id"]))
                    return True
                with self.store.db:
                    self.store.db.execute("UPDATE jobs SET plan=? WHERE id=?", (encode(plan), row["id"]))
        with self.store.db:
            self.store.db.execute("UPDATE jobs SET report='sent' WHERE id=?", (row["id"],))
        return True
