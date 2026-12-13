"""原始事件日志：每行一个 JSON 事件，按 UTC 月份分文件，只追加不修改。"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError

from companion.fs import atomic_write_text, read_text_retry

log = logging.getLogger(__name__)

EVENT_SCHEMA_VERSION = 1

EventKind = Literal["message", "action", "observation", "system"]


class Actor(BaseModel):
    """事件的发出者。`person_id` 在身份绑定后才有（P0-04）。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    platform: str  # 账号所属平台：qq / minecraft / cli；伙伴自己为 "self"
    platform_id: str  # 平台内的账号：QQ 号、MC 玩家名；伙伴自己为 "self"
    person_id: str | None = None  # 写入时解析出的人，可能日后被 merged_into 指向别人
    display_name: str | None = None


class Event(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal[1] = EVENT_SCHEMA_VERSION
    id: str = Field(default_factory=lambda: uuid4().hex)
    ts: AwareDatetime = Field(default_factory=lambda: datetime.now(UTC))
    body: str  # 哪个身体：qq / minecraft / cli / system
    channel: str  # 哪个频道：private:<id> / group:<id> / world:<name> / cli
    kind: EventKind
    actor: Actor
    content: str
    meta: dict[str, Any] = Field(default_factory=dict)


class EventLog:
    """事件日志：附带按月文件解析缓存，避免每轮对话重复全量扫描与反序列化整月 JSONL。"""

    _MAX_CACHED_MONTHS = 2

    def __init__(
        self,
        events_dir: Path,
        *,
        event_filter: Callable[[Event], bool] | None = None,
    ) -> None:
        self._dir = events_dir
        self._event_filter = event_filter
        self._lock = threading.RLock()
        # 文件名 → (mtime_ns, size, list[Event])；最多缓存最近 2 个月，控制内存占用
        self._month_cache: dict[str, tuple[int, int, list[Event]]] = {}

    def file_for(self, ts: datetime) -> Path:
        return self._dir / f"{ts.astimezone(UTC):%Y-%m}.jsonl"

    def append(self, event: Event) -> Path:
        path = self.file_for(event.ts)
        line = event.model_dump_json() + "\n"
        with self._lock:
            self._dir.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8", newline="\n") as f:
                f.write(line)
                f.flush()
            cached = self._month_cache.get(path.name)
            if cached is not None:
                try:
                    st = path.stat()
                    cached[2].append(event)
                    self._month_cache[path.name] = (st.st_mtime_ns, st.st_size, cached[2])
                except OSError:
                    self._month_cache.pop(path.name, None)
        return path

    def redact(self, event_ids: set[str]) -> list[Event]:
        """从日志里彻底删除这些事件（用于“忘掉这件事”），返回被删除的事件。

        这是唯一会改写日志的操作：逐个月份文件重写，先写临时文件再原子替换。
        """
        removed: list[Event] = []
        with self._lock:
            for path in sorted(self._dir.glob("*.jsonl")):
                lines = path.read_text("utf-8").splitlines(keepends=True)
                kept = []
                for line in lines:
                    try:
                        event = Event.model_validate_json(line)
                    except ValidationError:
                        event = None
                    if event is not None and event.id in event_ids:
                        removed.append(event)
                    else:
                        kept.append(line)
                if len(kept) != len(lines):
                    atomic_write_text(path, "".join(kept), newline="")
                    self._month_cache.pop(path.name, None)
        return removed

    def _load_month(self, path: Path) -> list[Event]:
        with self._lock:
            try:
                st = path.stat()
            except FileNotFoundError:
                self._month_cache.pop(path.name, None)
                return []
            cached = self._month_cache.get(path.name)
            if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
                return list(cached[2])
            raw = read_text_retry(path)
            if not raw:
                return []
            parsed: list[Event] = []
            for lineno, line in enumerate(raw.splitlines(), 1):
                if not line.strip():
                    continue
                try:
                    parsed.append(Event.model_validate_json(line))
                except ValidationError:
                    log.warning("跳过损坏的事件行 %s:%d", path.name, lineno)
            if len(self._month_cache) >= self._MAX_CACHED_MONTHS:
                oldest = min(self._month_cache)
                self._month_cache.pop(oldest, None)
            self._month_cache[path.name] = (st.st_mtime_ns, st.st_size, parsed)
            return list(parsed)

    def _is_public_event(self, event: Event) -> bool:
        if self._event_filter is not None:
            return self._event_filter(event)
        from companion.trpg.policy import public_event

        return public_event(event, self._dir.parent.parent / "run/trpg-protected.json")

    def iter_events(self, since: datetime | None = None,
                    *, include_private: bool = False) -> Iterator[Event]:
        """按文件（月份）顺序读出事件。损坏的行（如写到一半断电）记录警告后跳过。"""
        since_month = f"{since.astimezone(UTC):%Y-%m}" if since is not None else None
        with self._lock:
            paths = sorted(self._dir.glob("*.jsonl")) if self._dir.exists() else []
        for path in paths:
            if since_month is not None and path.stem < since_month:
                continue
            for event in self._load_month(path):
                if since is not None and event.ts < since:
                    continue
                if not include_private and not self._is_public_event(event):
                    continue
                yield event
