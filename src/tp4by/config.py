from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

# The original single-UP layout is still valid. Additional UP channels are
# added as up2, up3, ... and each one owns an independent aggregation.
CHANNELS = ("from", "oneshot", "repeat", "up", "down", "man")


def _chat(value: str) -> int | str:
    return int(value) if value.lstrip("-").isdigit() else value


def _up_values() -> list[str]:
    many = os.environ.get("T4BY_UP_CHATS", "").strip()
    one = os.environ.get("T4BY_UP_CHAT", "").strip()
    if many and one:
        raise ValueError("请只设置 T4BY_UP_CHATS 或 T4BY_UP_CHAT，不要同时设置")
    if many:
        values = [value.strip() for value in many.split(",")]
        if any(not value for value in values):
            raise ValueError("T4BY_UP_CHATS 中不能有空频道")
        return values
    if one:
        return [one]
    raise ValueError("缺少环境变量 T4BY_UP_CHATS（或兼容的 T4BY_UP_CHAT）")


@dataclass(frozen=True)
class Settings:
    api_id: int
    api_hash: str
    data_dir: Path
    chats: dict[str, int | str]
    retries: int = 5
    up_channels: tuple[str, ...] | None = None
    caption_start: str | None = None
    caption_end: str | None = None

    def __post_init__(self) -> None:
        if self.up_channels is not None:
            missing = [key for key in self.up_channels if key not in self.chats]
            if missing:
                raise ValueError(f"UP 频道不存在：{', '.join(missing)}")
            if not self.up_channels:
                raise ValueError("至少需要一个 UP 频道")
        if bool(self.caption_start) != bool(self.caption_end):
            raise ValueError("caption 的 start 和 end pattern 必须同时设置")

    @property
    def up_keys(self) -> tuple[str, ...]:
        """The ordered UP channels. `up` is kept for a single-channel layout."""
        if self.up_channels:
            return self.up_channels
        keys = tuple(key for key in self.chats if key == "up" or (key.startswith("up") and key[2:].isdigit()))
        return keys or ("up",)

    @classmethod
    def from_env(cls):
        def required(name):
            value = os.environ.get(f"T4BY_{name}", "").strip()
            if not value:
                raise ValueError(f"缺少环境变量 T4BY_{name}")
            return value

        chats = {}
        for name in ("from", "oneshot", "repeat"):
            chats[name] = _chat(required(f"{name.upper()}_CHAT"))
        up_channels = []
        for index, raw in enumerate(_up_values()):
            key = "up" if index == 0 else f"up{index + 1}"
            up_channels.append(key)
            chats[key] = _chat(raw)
        for name in ("down", "man"):
            chats[name] = _chat(required(f"{name.upper()}_CHAT"))

        if len(set(chats.values())) != len(chats):
            raise ValueError("所有频道必须互不相同")

        retries = int(os.environ.get("T4BY_RETRIES", "5"))
        api_id = int(required("WRITER_API_ID"))
        if retries < 1 or api_id < 1:
            raise ValueError("API ID 和重试上限必须是正整数")

        caption_start = os.environ.get("T4BY_CAPTION_START", "").strip() or None
        caption_end = os.environ.get("T4BY_CAPTION_END", "").strip() or None
        if bool(caption_start) != bool(caption_end):
            raise ValueError("T4BY_CAPTION_START 和 T4BY_CAPTION_END 必须同时设置")
        for name, pattern in (("START", caption_start), ("END", caption_end)):
            if pattern is None:
                continue
            try:
                re.compile(pattern)
            except re.error as error:
                raise ValueError(f"T4BY_CAPTION_{name} 不是合法正则表达式：{error}") from error

        return cls(
            api_id,
            required("WRITER_API_HASH"),
            Path(os.getenv("T4BY_DATA_DIR", "data")),
            chats,
            retries,
            tuple(up_channels),
            caption_start,
            caption_end,
        )
