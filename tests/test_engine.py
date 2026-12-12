import copy
import json

import pytest
from telethon.errors import FloodWaitError

from tp4by import engine as engine_module
from tp4by.engine import CaptionRule, Engine, business_number, presentation
from tp4by.storage import Store


@pytest.mark.parametrize(
    "text,expected",
    [
        ("123456 123456", "123456"),
        ("a1234567!", "1234567"),
        ("012345", "012345"),
        ("", None),
        ("123456 7654321", "123456"),
        ("7654321\n123456", "7654321"),
        ("12345678 012345 7654321", "012345"),
        ("12345 12345678", None),
        ("１２３４５６", None),
        ("١123456", None),
        ("123456٧", None),
    ],
)
def test_business_number_first_match_and_digit_boundaries(text, expected):
    if expected is None:
        with pytest.raises(ValueError, match="必须包含 6/7 位业务编号"):
            business_number(text)
    else:
        assert business_number(text) == expected


def test_presentation_preserves_first_metadata_and_unique_copy_order_without_mutating_input():
    records = [
        {"business_no": "7654321", "media": [{"key": "B", "path": "b-old", "as_document": True}]},
        {
            "business_no": "123456",
            "media": [{"key": "A", "path": "a"}, {"key": "B", "path": "b-new", "as_document": False}],
        },
        {"business_no": "7654321", "media": [{"key": "B", "path": "b-old"}, {"key": "C", "path": "c"}]},
    ]
    original = copy.deepcopy(records)
    assert presentation(records) == (
        [
            {"key": "B", "path": "b-old", "as_document": True, "copies": ["b-old", "b-new"]},
            {"key": "A", "path": "a", "copies": ["a"]},
            {"key": "C", "path": "c", "copies": ["c"]},
        ],
        "7654321 123456",
    )
    assert records == original
    assert presentation([]) == ([], "")


class FakeGateway:
    def __init__(self):
        self.sent = []
        self.deleted = []
        self.accepted = {}
        self.fail = None
        self.uncertain = False

    async def prepare(self, payload):
        return [
            {
                "key": f"image:phash:{key}",
                "kind": "image",
                "path": f"{payload['event_key']}/{key}",
                "as_document": key in payload.get("documents", []),
            }
            for key in payload["keys"]
        ]

    async def send(self, channel, spec, token):
        if self.fail and self.fail(channel, spec):
            raise OSError("injected network failure")
        if token not in self.accepted:
            count = len(spec["message_ids"]) if spec["type"] == "forward" else len(spec.get("items", [1]))
            ids = list(range(10000 + len(self.sent) * 10, 10000 + len(self.sent) * 10 + count))
            self.accepted[token] = ids
            self.sent.append((channel, copy.deepcopy(spec), ids))
            if self.uncertain:
                self.uncertain = False
                raise OSError("accepted remotely but connection lost")
        return self.accepted[token]

    async def delete(self, channel, ids):
        self.deleted.append((channel, ids))

    def media(self, channel):
        return [spec for target, spec, _ in self.sent if target == channel and spec["type"] == "media"]

    def forwards(self, channel):
        return [spec for target, spec, _ in self.sent if target == channel and spec["type"] == "forward"]


@pytest.fixture
def system(tmp_path):
    store = Store(tmp_path / "state.sqlite3")
    gateway = FakeGateway()
    yield store, gateway, Engine(store, gateway)
    store.close()


async def add(system, number, keys, origin="from", event=None, text=None, documents=(), up_key=None):
    store, _, engine = system
    count = store.db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
    payload = {
        "event_key": event or f"event-{count}",
        "origin": origin,
        "text": text or number,
        "keys": keys,
        "chat_id": -123,
        "message_ids": list(range(count * 100 + 1, count * 100 + 1 + len(keys))),
        "grouped": True,
        "documents": list(documents),
    }
    if up_key is not None:
        payload["up_key"] = up_key
    store.enqueue(payload)
    assert await engine.tick()
    return payload


def routes(store):
    return [r["route"] for r in store.records().values()]


def keys(spec):
    return [m["key"].split(":")[-1] for m in spec["items"]]


async def test_repeat_only_archives_new_input_and_event_replay_is_noop(system):
    store, gateway, engine = system
    first = await add(system, "123456", ["A", "B"])
    second = await add(system, "234567", ["B", "C"])
    third = await add(system, "345678", ["A", "D"])
    assert routes(store) == ["oneshot", "repeat", "repeat"]
    assert gateway.forwards("oneshot") == [
        {"type": "forward", "chat_id": first["chat_id"], "message_ids": first["message_ids"]}
    ]
    assert [s["message_ids"] for s in gateway.forwards("repeat")] == [second["message_ids"], third["message_ids"]]
    assert not gateway.media("oneshot") and not gateway.media("repeat")
    assert not gateway.deleted
    assert not store.enqueue(first)
    assert not await engine.tick()
    assert len(gateway.sent) == 3


async def test_manual_number_once_then_hash_closure_and_persistent_up_links(system):
    store, gateway, _ = system
    await add(system, "123456", ["C"])
    await add(system, "234567", ["C", "D"])
    await add(system, "345678", ["D", "E"])
    await add(system, "234567", ["F"])  # Number discovered via hash MUST NOT expand this branch.
    await add(system, "123456", ["A", "B"], "up")
    assert routes(store) == ["up", "up", "up", "oneshot", "up"]
    assert keys(gateway.media("up")[-1]) == ["C", "D", "E", "A", "B"]
    assert gateway.media("up")[-1]["caption"] == "123456 234567 345678"
    assert len(gateway.deleted) == 2  # first ONESHOT + manual input, not old REPEATs
    await add(system, "123456", ["Z"])
    assert routes(store)[-1] == "oneshot"
    await add(system, "456789", ["B", "G"])
    assert keys(gateway.media("up")[-1]) == ["C", "D", "E", "A", "B", "G"]
    assert gateway.media("up")[-1]["items"][0]["path"] == "event-0/C"


async def test_down_closure_incremental_and_manual_original_preserved(system):
    store, gateway, _ = system
    first = await add(system, "222222", ["B", "C"])
    second = await add(system, "333333", ["C", "D"])
    manual = await add(system, "111111", ["A", "B"], "down")
    assert routes(store) == ["down", "down", "down"]
    assert [s["message_ids"] for s in gateway.forwards("down")] == [first["message_ids"], second["message_ids"]]
    assert ("down", manual["message_ids"]) not in gateway.deleted
    third = await add(system, "444444", ["D", "E"])
    assert sorted(r[0] for r in store.db.execute("SELECT hash FROM down_hashes")) == [
        f"image:phash:{k}" for k in "ABCDE"
    ]
    assert [s["message_ids"] for s in gateway.forwards("down")] == [
        first["message_ids"],
        second["message_ids"],
        third["message_ids"],
    ]
    assert not gateway.media("down")
    assert [target for target, _ in gateway.deleted] == ["oneshot"]


async def test_manual_down_number_seeds_disjoint_media_then_only_expands_hashes(system):
    store, gateway, _ = system
    first = await add(system, "123456", ["A"])
    second = await add(system, "234567", ["A", "C"])
    await add(system, "234567", ["D"])
    manual = await add(system, "123456", ["B"], "down")
    assert routes(store) == ["down", "down", "oneshot", "down"]
    assert [s["message_ids"] for s in gateway.forwards("down")] == [first["message_ids"], second["message_ids"]]
    assert ("down", manual["message_ids"]) not in gateway.deleted
    await add(system, "345678", ["B"])
    await add(system, "456789", ["D"])
    assert routes(store)[-2:] == ["down", "repeat"]


async def test_down_beats_up_for_entire_record_without_number_link_spill(system):
    store, gateway, _ = system
    await add(system, "123456", ["A"])
    manual_up = await add(system, "123456", ["B"], "up")  # Explicit disconnected number relation.
    await add(system, "222222", ["A"], "down")
    assert routes(store) == ["down", "up", "down"]
    assert keys(gateway.media("up")[-1]) == ["B"]
    incoming = await add(system, "333333", ["A", "B", "C"])
    assert routes(store) == ["down", "down", "down", "down"]
    assert gateway.forwards("down")[-1]["message_ids"] == incoming["message_ids"]
    # The manual UP original was cleaned up; only that record needs reuploading.
    assert [keys(spec) for spec in gateway.media("down")] == [["B"]]
    assert gateway.media("down")[0]["caption"] == manual_up["text"]
    assert store.db.execute("SELECT COUNT(*) FROM up_groups").fetchone()[0] == 0


@pytest.mark.parametrize("origin", ["from", "up", "down"])
@pytest.mark.parametrize(
    "incoming,from_route",
    [
        (["X"], "oneshot"),
        (["H", "X"], "repeat"),
        (["U", "X"], "up"),
        (["D", "X"], "down"),
        (["H", "U", "X"], "up"),
        (["H", "D", "X"], "down"),
        (["U", "D", "X"], "down"),
        (["H", "U", "D", "X"], "down"),
    ],
)
async def test_routing_priority_for_from_and_manual_inputs(system, origin, incoming, from_route):
    store, gateway, _ = system
    await add(system, "111111", ["H"])
    await add(system, "222222", ["U"], "up")
    await add(system, "333333", ["D"], "down")
    expected = from_route if origin == "from" else "down" if "D" in incoming else origin
    sent_before = len(gateway.sent)
    payload = await add(system, "444444", incoming, origin)
    assert routes(store)[-1] == expected
    assert store.db.execute("SELECT status FROM jobs ORDER BY id DESC LIMIT 1").fetchone()[0] == "done"
    if origin == "down":
        archive = store.db.execute("SELECT messages FROM archives WHERE record_id=4 AND channel='down'").fetchone()
        assert json.loads(archive[0]) == payload["message_ids"]
        assert ("down", payload["message_ids"]) not in gateway.deleted
    else:
        assert any(target == expected for target, _, _ in gateway.sent[sent_before:])


async def test_up_merges_two_groups_and_skips_unchanged_display(system):
    store, gateway, _ = system
    await add(system, "123456", ["A", "B"], "up")
    await add(system, "234567", ["C", "D"], "up")
    old_ids = [ids for target, _, ids in gateway.sent if target == "up"]
    await add(system, "345678", ["B", "C", "E"])
    assert keys(gateway.media("up")[-1]) == ["A", "B", "C", "D", "E"]
    assert all(("up", ids) in gateway.deleted for ids in old_ids)
    assert store.db.execute("SELECT COUNT(*) FROM up_groups").fetchone()[0] == 1
    count = len(gateway.sent)
    await add(system, "123456", ["A", "B"])
    assert len(gateway.sent) == count
    members = json.loads(store.db.execute("SELECT members FROM up_groups").fetchone()[0])
    assert members == [1, 2, 3, 4]


async def test_partial_publish_keeps_old_version_and_resumes_after_restart(system, tmp_path):
    store, gateway, engine = system
    await add(system, "123456", ["A"], "up")
    await add(system, "234567", [str(i) for i in range(10)])
    old_group = tuple(store.db.execute("SELECT * FROM up_groups").fetchone())
    old_deleted = list(gateway.deleted)
    gateway.fail = lambda target, spec: target == "up" and len(spec.get("items", [])) == 2
    await add(system, "345678", ["A", "0", "Z"])
    assert tuple(store.db.execute("SELECT * FROM up_groups").fetchone()) == old_group
    assert gateway.deleted == old_deleted
    assert store.db.execute("SELECT COUNT(*) FROM archives WHERE channel='oneshot'").fetchone()[0] == 1
    first_batch = gateway.media("up")[-1]
    assert len(first_batch["items"]) == 10
    store.close()
    recovered = Store(tmp_path / "state.sqlite3")
    try:
        engine = Engine(recovered, gateway)
        gateway.fail = None
        with recovered.db:
            recovered.db.execute("UPDATE jobs SET next_at=0")
        await engine.tick()
        assert [len(s["items"]) for s in gateway.media("up")] == [1, 10, 2]
        assert gateway.media("up")[-2]["caption"] == gateway.media("up")[-1]["caption"]
        assert gateway.media("up")[-1]["caption"] == "123456 234567 345678"
        assert recovered.db.execute("SELECT COUNT(*) FROM archives WHERE channel='oneshot'").fetchone()[0] == 0
        assert len(gateway.deleted) > len(old_deleted)
    finally:
        recovered.close()
        # Fixture still owns original closed connection; sqlite close is idempotent.


async def test_uncertain_send_uses_same_token_and_does_not_duplicate(system):
    store, gateway, engine = system
    gateway.uncertain = True
    await add(system, "123456", ["A", "B"])
    assert len(gateway.sent) == 1
    assert not gateway.deleted
    with store.db:
        store.db.execute("UPDATE jobs SET next_at=0")
    await engine.tick()
    assert len(gateway.sent) == 1
    assert store.db.execute("SELECT status FROM jobs").fetchone()[0] == "done"
    assert len(store.records()) == 1


async def test_long_numbers_sent_as_boundary_split_text_not_captions(system):
    _, gateway, _ = system
    for i in range(600):
        await add(system, str(1000000 + i), ["A"])
    await add(system, "1000000", ["A"], "up")
    assert gateway.media("up")[-1]["caption"] == ""
    texts = [spec["text"] for target, spec, _ in gateway.sent if target == "up" and spec["type"] == "text"]
    assert len(texts) == 2
    assert all(len(text) <= 4096 for text in texts)
    assert " ".join(texts).split() == [str(1000000 + i) for i in range(600)]


async def test_multiple_business_numbers_archive_with_first_number(system):
    store, gateway, engine = system
    payload = await add(system, "", ["A"], text="7654321 123456")
    assert [record["business_no"] for record in store.records().values()] == ["7654321"]
    assert gateway.forwards("oneshot")[0]["message_ids"] == payload["message_ids"]
    assert not gateway.media("oneshot")
    assert store.db.execute("SELECT status FROM jobs").fetchone()[0] == "done"
    assert not await engine.report_failure()


@pytest.mark.parametrize("text", ["no number", "12345 12345678"])
async def test_business_errors_deliver_original_and_notice_to_man(system, text):
    store, gateway, engine = system
    payload = await add(system, "", ["A"], text=text)
    assert not store.records()
    assert await engine.report_failure()
    assert [spec["type"] for target, spec, _ in gateway.sent if target == "man"] == ["text", "forward"]
    assert gateway.sent[-1][1]["message_ids"] == payload["message_ids"]
    assert not await engine.report_failure()


async def test_retry_exhaustion_reports_and_preserves_oneshot(system):
    store, gateway, engine = system
    engine.retries = 2
    await add(system, "123456", ["A"])
    gateway.fail = lambda target, spec: target == "up"
    await add(system, "123456", ["B"], "up")
    with store.db:
        store.db.execute("UPDATE jobs SET next_at=0")
    await engine.tick()
    assert store.db.execute("SELECT status FROM jobs ORDER BY id DESC LIMIT 1").fetchone()[0] == "failed"
    assert not gateway.deleted
    assert store.db.execute("SELECT COUNT(*) FROM archives WHERE channel='oneshot'").fetchone()[0] == 1
    assert await engine.report_failure()
    assert gateway.sent[-1][0] == "man"


@pytest.mark.parametrize("origin", ["from", "up", "down"])
async def test_failed_archive_does_not_change_successful_history(system, origin):
    store, gateway, engine = system
    engine.retries = 1
    await add(system, "123456", ["A"])
    await add(system, "999999", ["X"], "down")
    gateway.fail = lambda channel, spec: channel != "man"
    failed = await add(system, "123456", ["B"], origin)
    assert routes(store) == ["oneshot", "down"]
    assert await engine.report_failure()
    assert gateway.sent[-1][1]["message_ids"] == failed["message_ids"]
    assert not store.enqueue(failed)
    gateway.fail = None
    await add(system, "234567", ["B"])
    await add(system, "345678", ["A"])
    await add(system, "456789", ["X"])
    assert routes(store) == ["oneshot", "down", "oneshot", "repeat", "down"]
    assert sorted(row[0] for row in store.db.execute("SELECT hash FROM down_hashes")) == ["image:phash:X"]


async def test_exhausted_partial_up_is_not_rebuilt_by_unrelated_input(system, tmp_path):
    store, gateway, engine = system
    engine.retries = 1
    await add(system, "123456", ["A"], "up")
    await add(system, "234567", [str(i) for i in range(10)])
    old_group = tuple(store.db.execute("SELECT * FROM up_groups").fetchone())
    gateway.fail = lambda channel, spec: channel == "up" and len(spec.get("items", [])) == 2
    await add(system, "345678", ["A", "0", "Z"])
    assert routes(store) == ["up", "oneshot"]
    assert tuple(store.db.execute("SELECT * FROM up_groups").fetchone()) == old_group
    store.close()
    recovered = Store(tmp_path / "state.sqlite3")
    try:
        gateway.fail = None
        engine = Engine(recovered, gateway)
        await add((recovered, gateway, engine), "456789", ["Q"])
        assert [len(spec["items"]) for spec in gateway.media("up")] == [1, 10]
        assert tuple(recovered.db.execute("SELECT * FROM up_groups").fetchone()) == old_group
        assert ("up", json.loads(old_group[3])) not in gateway.deleted
        assert await engine.report_failure()
    finally:
        recovered.close()


async def test_cleanup_failure_preserves_published_history_and_reports_phase(system):
    store, gateway, engine = system
    engine.retries = 1
    await add(system, "123456", ["A"], "up")
    old_ids = json.loads(store.db.execute("SELECT messages FROM up_groups").fetchone()[0])

    async def fail_delete(channel, ids):
        raise OSError("delete permission denied")

    gateway.delete = fail_delete
    await add(system, "234567", ["A", "B"])
    assert routes(store) == ["up", "up"]
    current_group = tuple(store.db.execute("SELECT * FROM up_groups").fetchone())
    assert json.loads(current_group[2]) != old_ids
    assert await engine.report_failure()
    notice = next(spec["text"] for channel, spec, _ in gateway.sent if channel == "man")
    assert "清理" in notice
    await add(system, "345678", ["Q"])
    assert tuple(store.db.execute("SELECT * FROM up_groups").fetchone()) == current_group
    assert [keys(spec) for spec in gateway.media("up")] == [["A"], ["A", "B"]]


@pytest.mark.parametrize("following", ["none", "pending", "published"])
async def test_legacy_failed_plan_is_excluded_from_history_on_restart(system, tmp_path, following):
    store, gateway, engine = system
    await add(system, "123456", ["A"])
    gateway.fail = lambda channel, spec: channel == "down"
    await add(system, "123456", ["B"], "down")
    # Recreate the pre-fix format: provisional mutations remain after terminal failure.
    row = store.db.execute("SELECT id,plan FROM jobs ORDER BY id DESC LIMIT 1").fetchone()
    plan = json.loads(row["plan"])
    plan.pop("undo", None)
    with store.db:
        store.db.execute("UPDATE jobs SET status='failed',plan=? WHERE id=?", (json.dumps(plan), row["id"]))
    if following != "none":
        if following == "published":
            gateway.fail = None
        await add(system, "345678", ["C"])
        row = store.db.execute("SELECT id,plan FROM jobs ORDER BY id DESC LIMIT 1").fetchone()
        plan = json.loads(row["plan"])
        plan.pop("undo", None)
        with store.db:
            store.db.execute("UPDATE jobs SET plan=? WHERE id=?", (json.dumps(plan), row["id"]))
    store.close()
    recovered = Store(tmp_path / "state.sqlite3")
    try:
        gateway.fail = None
        engine = Engine(recovered, gateway)
        expected = ["down", "down", "oneshot"] if following == "published" else ["oneshot"]
        assert routes(recovered) == expected
        await add((recovered, gateway, engine), "234567", ["B"])
        assert routes(recovered) == expected + ["down" if following == "published" else "oneshot"]
        if following != "published":
            assert not list(recovered.db.execute("SELECT * FROM down_hashes"))
        if following == "pending":
            assert recovered.db.execute("SELECT COUNT(*) FROM jobs WHERE status='failed'").fetchone()[0] == 2
    finally:
        recovered.close()


async def test_floodwait_and_man_retry_respect_wait_and_keep_progress(system, monkeypatch):
    store, gateway, engine = system
    clock = [1000.0]
    monkeypatch.setattr(engine_module.time, "time", lambda: clock[0])
    original_send = gateway.send
    raised = False

    async def send(channel, spec, token):
        nonlocal raised
        if not raised:
            raised = True
            raise FloodWaitError(request=None, capture=10)
        return await original_send(channel, spec, token)

    gateway.send = send
    await add(system, "123456", ["A"])
    row = store.db.execute("SELECT * FROM jobs").fetchone()
    assert row["next_at"] == 1011
    assert row["attempts"] == 0
    clock[0] = 1010
    assert not await engine.tick()
    clock[0] = 1011
    assert await engine.tick()
    assert len(gateway.sent) == 1
    await add(system, "", ["B"], text="missing number")
    gateway.fail = lambda target, spec: spec["type"] == "forward"
    assert await engine.report_failure()
    assert [s[1]["type"] for s in gateway.sent if s[0] == "man"] == ["text"]
    assert not await engine.report_failure()
    clock[0] += 60
    gateway.fail = None
    assert await engine.report_failure()
    assert [s[1]["type"] for s in gateway.sent if s[0] == "man"] == ["text", "forward"]


async def test_up_splits_document_albums_without_reordering_or_losing_captions(system):
    _, gateway, _ = system
    await add(system, "123456", ["P", "D1", "D2", "Q"], "up", documents=["D1", "D2"])
    assert [keys(spec) for spec in gateway.media("up")] == [["P"], ["D1", "D2"], ["Q"]]
    assert [spec["caption"] for spec in gateway.media("up")] == ["123456"] * 3


def test_caption_rule_uses_first_start_then_first_end_and_normalizes():
    rule = CaptionRule.from_patterns(r"\[", r"\]")
    assert rule.extract("ignored [ first ] middle [ second ] tail") == "first"
    assert rule.extract("closing ] first [ value ]") == "value"
    assert rule.extract("start [ value") is None
    assert rule.extract("no markers") is None
    assert rule.extract("[   ]") is None
    assert rule.extract("[\u0065\u0301]") == "\u00e9"
    assert rule.extract("[line1\r\nline2]") == "line1line2"
    regex = CaptionRule.from_patterns(r"<<\s*", r"\s*>>")
    assert regex.extract("<<  title  >>") == "title"
    labels = CaptionRule.from_patterns("标题：", "作者：")
    assert labels.extract("标题：\n正文第一行\n正文第二行\n作者：某人") == "正文第一行正文第二行"
    assert rule.key(" [ same ] ") == rule.key("[same]")
    assert rule.key("[same]").startswith("text:sha256:")
    assert rule.key("[same]") != rule.key("[other]")


def test_caption_key_ignores_spacing_before_normalization():
    rule = CaptionRule.from_patterns(r"\[", r"\]")
    spacing = " \t\r\n\u3000\xa0\u00ad\u200b\u2060\ufeff"
    assert rule.key(f"[{spacing}]") is None
    assert rule.key(f"[甲{spacing}乙e \u0301]") == rule.key("[甲乙é]")
    assert rule.key("[甲，乙]") != rule.key("[甲乙]")


async def test_caption_text_duplicate_routes_to_repeat_without_media_hit(system):
    store, gateway, engine = system
    engine.caption_rule = CaptionRule.from_patterns("【", "】")
    first = await add(system, "111111", ["A"], text="111111 【 Shared Story 】 note")
    second = await add(system, "222222", ["B"], text="222222 【Sha\r\nredSto\u200bry】 other")
    assert routes(store) == ["oneshot", "repeat"]
    assert gateway.forwards("oneshot")[0]["message_ids"] == first["message_ids"]
    assert gateway.forwards("repeat")[0]["message_ids"] == second["message_ids"]
    records = store.records()
    assert records[1]["caption_key"] == records[2]["caption_key"]
    assert records[1]["caption_key"].startswith("text:sha256:")
    assert [item["key"] for item in records[2]["media"]] == ["image:phash:B"]


async def test_caption_duplicate_joins_the_matching_up_group(system):
    store, gateway, engine = system
    engine.caption_rule = CaptionRule.from_patterns("【", "】")
    await add(system, "111111", ["A"], "up", text="111111 【Same】")
    await add(system, "222222", ["B"], text="222222 【Same】")
    assert routes(store) == ["up", "up"]
    assert keys(gateway.media("up")[-1]) == ["A", "B"]
    assert gateway.media("up")[-1]["caption"] == "111111 222222"
    assert [item["key"] for item in store.records()[2]["media"]] == ["image:phash:B"]


async def test_caption_duplicate_propagates_down(system):
    store, gateway, engine = system
    engine.caption_rule = CaptionRule.from_patterns("【", "】")
    await add(system, "111111", ["A"], text="111111 【X】")
    await add(system, "222222", ["B"], text="222222 【X】")
    await add(system, "333333", ["C"], text="333333 【Y】")
    manual = await add(system, "999999", ["D"], "down", text="999999 【X】")
    assert routes(store) == ["down", "down", "oneshot", "down"]
    assert [spec["message_ids"] for spec in gateway.forwards("down")] == [
        [1],
        [101],
    ]
    assert ("down", manual["message_ids"]) not in gateway.deleted
    key = store.records()[1]["caption_key"]
    assert key in {row[0] for row in store.db.execute("SELECT hash FROM down_hashes")}
    incoming = await add(system, "444444", ["E"], text="444444 【X】")
    assert routes(store)[-1] == "down"
    assert gateway.forwards("down")[-1]["message_ids"] == incoming["message_ids"]


async def test_multiple_up_channels_are_independent_directories(tmp_path):
    store = Store(tmp_path / "state.sqlite3")
    gateway = FakeGateway()
    engine = Engine(store, gateway, up_channels=("up", "up2"))
    system = (store, gateway, engine)
    try:
        first = await add(system, "111111", ["A"], "up", up_key="up")
        second = await add(system, "222222", ["B"], "up", up_key="up2")
        assert routes(store) == ["up", "up"]
        assert keys(gateway.media("up")[-1]) == ["A"]
        assert keys(gateway.media("up2")[-1]) == ["B"]
        groups = {row["channel"]: json.loads(row["members"]) for row in store.db.execute("SELECT * FROM up_groups")}
        assert groups == {"up": [1], "up2": [2]}
        assert ("up", first["message_ids"]) in gateway.deleted
        assert ("up2", second["message_ids"]) in gateway.deleted
        old_up = json.loads(store.db.execute("SELECT messages FROM up_groups WHERE channel='up'").fetchone()[0])
        old_up2 = json.loads(store.db.execute("SELECT messages FROM up_groups WHERE channel='up2'").fetchone()[0])

        await add(system, "333333", ["A", "C"])
        assert keys(gateway.media("up")[-1]) == ["A", "C"]
        assert keys(gateway.media("up2")[-1]) == ["B"]
        assert ("up", old_up) in gateway.deleted
        assert ("up2", old_up2) not in gateway.deleted

        await add(system, "444444", ["B", "D"])
        assert keys(gateway.media("up2")[-1]) == ["B", "D"]
        assert keys(gateway.media("up")[-1]) == ["A", "C"]

        # A hash present in both directories joins the first configured UP.
        await add(system, "555555", ["A", "B", "E"])
        assert keys(gateway.media("up")[-1]) == ["A", "C", "B", "E"]
        assert keys(gateway.media("up2")[-1]) == ["B", "D"]
        assert store.records()[5]["up_channel"] == "up"
    finally:
        store.close()


async def test_caption_text_does_not_cross_up_directories(tmp_path):
    store = Store(tmp_path / "state.sqlite3")
    gateway = FakeGateway()
    engine = Engine(
        store,
        gateway,
        caption_rule=CaptionRule.from_patterns("【", "】"),
        up_channels=("up", "up2"),
    )
    system = (store, gateway, engine)
    try:
        await add(system, "111111", ["A"], "up", text="111111 【X】", up_key="up")
        await add(system, "222222", ["B"], text="222222 【X】")
        assert keys(gateway.media("up")[-1]) == ["A", "B"]
        await add(system, "333333", ["C"], "up", text="333333 【X】", up_key="up2")
        # The up2 manual input is an explicit target; the up group is not pulled in.
        assert keys(gateway.media("up2")[-1]) == ["C"]
        assert keys(gateway.media("up")[-1]) == ["A", "B"]
        # Automatic routing prefers the first configured matching directory.
        await add(system, "444444", ["D"], text="444444 【X】")
        assert keys(gateway.media("up")[-1]) == ["A", "B", "D"]
        assert keys(gateway.media("up2")[-1]) == ["C"]
        assert [record["up_channel"] for record in store.records().values()] == ["up", "up", "up2", "up"]
    finally:
        store.close()


async def test_failed_down_restores_the_up_directory_of_existing_records(tmp_path):
    store = Store(tmp_path / "state.sqlite3")
    gateway = FakeGateway()
    engine = Engine(store, gateway, retries=1, up_channels=("up", "up2"))
    system = (store, gateway, engine)
    try:
        await add(system, "111111", ["A"], "up", up_key="up2")
        old_group = tuple(store.db.execute("SELECT * FROM up_groups").fetchone())
        gateway.fail = lambda channel, spec: channel == "down"
        await add(system, "222222", ["A"], "down")
        assert routes(store) == ["up"]
        assert store.records()[1]["up_channel"] == "up2"
        assert tuple(store.db.execute("SELECT * FROM up_groups").fetchone()) == old_group
        assert not list(store.db.execute("SELECT * FROM down_hashes"))
        assert store.db.execute("SELECT status FROM jobs ORDER BY id DESC LIMIT 1").fetchone()[0] == "failed"
    finally:
        store.close()


def test_engine_refuses_groups_from_an_unconfigured_up_channel(tmp_path):
    store = Store(tmp_path / "state.sqlite3")
    try:
        with store.db:
            store.db.execute(
                "INSERT INTO up_groups(channel,signature,members,messages) VALUES ('up2','sig','[1]','[10]')"
            )
        with pytest.raises(ValueError, match="未配置的 UP 频道"):
            Engine(store, None, up_channels=("up",))
    finally:
        store.close()


async def test_failed_caption_down_does_not_leave_the_text_key_in_history(system):
    store, gateway, engine = system
    engine.caption_rule = CaptionRule.from_patterns("【", "】")
    engine.retries = 1
    await add(system, "111111", ["A"], text="111111 【X】")
    gateway.fail = lambda channel, spec: channel == "down"
    await add(system, "222222", ["D"], "down", text="222222 【X】")
    assert routes(store) == ["oneshot"]
    assert not list(store.db.execute("SELECT * FROM down_hashes"))
    gateway.fail = None
    await add(system, "333333", ["B"], text="333333 【X】")
    assert routes(store) == ["oneshot", "repeat"]
