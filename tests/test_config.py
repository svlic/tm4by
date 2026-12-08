from pathlib import Path

import pytest

from tp4by.config import Settings


def set_env(monkeypatch, **overrides):
    values = {
        "T4BY_WRITER_API_ID": "12345",
        "T4BY_WRITER_API_HASH": "secret",
        "T4BY_FROM_CHAT": "-1001",
        "T4BY_ONESHOT_CHAT": "-1002",
        "T4BY_REPEAT_CHAT": "-1003",
        "T4BY_UP_CHAT": "-1004",
        "T4BY_DOWN_CHAT": "-1005",
        "T4BY_MAN_CHAT": "-1006",
        "T4BY_DATA_DIR": "/tmp/t4by-data",
        "T4BY_CAPTION_START": "",
        "T4BY_CAPTION_END": "",
    }
    for key in values:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.delenv("T4BY_UP_CHATS", raising=False)
    for key, value in {**values, **overrides}.items():
        if value is None:
            monkeypatch.delenv(key, raising=False)
        else:
            monkeypatch.setenv(key, value)


def test_single_up_chat_remains_compatible(monkeypatch):
    set_env(monkeypatch)
    settings = Settings.from_env()
    assert settings.up_keys == ("up",)
    assert settings.chats["up"] == -1004
    assert settings.caption_start is None
    assert settings.caption_end is None
    assert settings.data_dir == Path("/tmp/t4by-data")


def test_multiple_up_chats_are_ordered_and_named(monkeypatch):
    set_env(monkeypatch, T4BY_UP_CHAT=None, T4BY_UP_CHATS="-1004, -1007, @another_up")
    settings = Settings.from_env()
    assert settings.up_keys == ("up", "up2", "up3")
    assert settings.chats["up"] == -1004
    assert settings.chats["up2"] == -1007
    assert settings.chats["up3"] == "@another_up"
    assert list(settings.chats) == ["from", "oneshot", "repeat", "up", "up2", "up3", "down", "man"]


def test_caption_patterns_are_kept_for_the_engine(monkeypatch):
    set_env(
        monkeypatch,
        T4BY_CAPTION_START=r"^标题：",
        T4BY_CAPTION_END=r"^作者：",
    )
    settings = Settings.from_env()
    assert settings.caption_start == r"^标题："
    assert settings.caption_end == r"^作者："


@pytest.mark.parametrize(
    "overrides,match",
    [
        ({"T4BY_CAPTION_START": "start"}, "必须同时设置"),
        ({"T4BY_CAPTION_END": "end"}, "必须同时设置"),
        (
            {"T4BY_CAPTION_START": "[", "T4BY_CAPTION_END": "]"},
            "不是合法正则",
        ),
        (
            {"T4BY_UP_CHAT": None, "T4BY_UP_CHATS": "-1004,"},
            "不能有空频道",
        ),
        (
            {"T4BY_UP_CHAT": None, "T4BY_UP_CHATS": "-1004,-1005"},
            "互不相同",
        ),
        (
            {"T4BY_UP_CHAT": "-1004", "T4BY_UP_CHATS": "-1007"},
            "只设置",
        ),
        ({"T4BY_UP_CHAT": None}, "缺少环境变量 T4BY_UP_CHATS"),
    ],
)
def test_invalid_configuration_is_rejected(monkeypatch, overrides, match):
    set_env(monkeypatch, **overrides)
    with pytest.raises(ValueError, match=match):
        Settings.from_env()


def test_settings_rejects_unknown_up_key():
    chats = {"from": 1, "oneshot": 2, "repeat": 3, "up": 4, "down": 5, "man": 6}
    with pytest.raises(ValueError, match="UP 频道不存在"):
        Settings(1, "hash", Path("/tmp/x"), chats, up_channels=("up", "up9"))


def test_up_keys_are_derived_when_not_explicit():
    chats = {"from": 1, "up": 2, "up2": 3, "down": 4}
    assert Settings(1, "hash", Path("/tmp/x"), chats).up_keys == ("up", "up2")
