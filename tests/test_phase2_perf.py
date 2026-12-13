"""阶段 2 性能与内存优化回归测试：缓存命中、失效一致性与内存上限保护。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
from PIL import Image

from companion.config import FilesSkillConfig, load_config
from companion.memory.events import Actor, Event, EventLog
from companion.memory.index import Fact, MemoryIndex
from companion.memory.layout import MemoryLayout, init_memory
from companion.memory.lexicon import LexiconBook
from companion.models.usage import UsageLedger
from companion.skills.access import FileAccess
from companion.skills.base import SkillContext
from companion.skills.files import FileInbox
from companion.stickers import StickerBook
from companion.trpg.store import Store

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def test_event_log_month_cache_hits_and_invalidates(tmp_path: Path, monkeypatch):
    log = EventLog(tmp_path / "events")
    ev1 = Event(
        ts=T0,
        body="qq",
        channel="private:1",
        kind="message",
        actor=Actor(platform="qq", platform_id="1", person_id="p1"),
        content="第一条",
    )
    log.append(ev1)
    first = list(log.iter_events(since=T0 - timedelta(hours=1)))
    assert len(first) == 1

    # 第二次读取应直接命中按月缓存，不触发 read_text_retry
    reads = 0
    import companion.memory.events as ev_mod

    orig = ev_mod.read_text_retry

    def counted(*args, **kwargs):
        nonlocal reads
        reads += 1
        return orig(*args, **kwargs)

    monkeypatch.setattr(ev_mod, "read_text_retry", counted)
    ev2 = Event(
        ts=T0 + timedelta(minutes=1),
        body="qq",
        channel="private:1",
        kind="message",
        actor=Actor(platform="qq", platform_id="1", person_id="p1"),
        content="第二条",
    )
    log.append(ev2)
    second = list(log.iter_events(since=T0 - timedelta(hours=1)))
    assert [e.content for e in second] == ["第一条", "第二条"]
    assert reads == 0

    # redact 后应正确失效缓存并移除事件
    removed = log.redact({ev1.id})
    assert len(removed) == 1
    third = list(log.iter_events(since=T0 - timedelta(hours=1)))
    assert [e.content for e in third] == ["第二条"]


def test_memory_index_vector_cache_invalidates_on_mutations(tmp_path: Path):
    layout = MemoryLayout(tmp_path / "memory")
    init_memory(layout, "白璎", git=False)
    idx = MemoryIndex(layout)
    try:
        f1 = Fact(subject="p1", predicate="a", statement="喜欢喝茶", valid_from=T0)
        idx.add_fact(f1, now=T0)
        v1 = np.asarray([[1.0, 0.0, 0.0, 0.0]], dtype=np.float32)
        idx.put_vectors("m1", [("fact", f1.id)], v1)
        keys, mat = idx.load_vectors("m1")
        assert keys == [("fact", f1.id)] and mat.shape == (1, 4)
        # 第二次直接命中 _vec_cache
        assert "m1" in idx._vec_cache
        idx.delete("fact", f1.id)
        assert "m1" not in idx._vec_cache
        keys2, mat2 = idx.load_vectors("m1")
        assert keys2 == [] and mat2.shape == (0, 0)
    finally:
        idx.close()


def test_sticker_semantic_embedding_cache_reuses_item_vectors(tmp_path: Path):
    img = tmp_path / "s.jpg"
    Image.new("RGB", (16, 16), (255, 0, 0)).save(img, "JPEG")
    book = StickerBook(tmp_path / "stickers")
    book.add(img, "aaaa1111", "一只开心挥手的小猫", "挥手", "p1", now=T0)
    book.add(img, "bbbb2222", "叹气瘫倒的小狗", "躺平", "p1", now=T0)

    calls: list[list[str]] = []

    def fake_embed(texts: list[str]) -> np.ndarray:
        calls.append(list(texts))
        arr = np.ones((len(texts), 4), dtype=np.float32)
        arr /= np.linalg.norm(arr, axis=1, keepdims=True)
        return arr

    # 第一次未精确命中：算 1 条查询 + 2 条表情 = 3 条
    picked1 = book.pick("打招呼", embed=fake_embed)
    assert picked1 is not None and len(calls[0]) == 3
    # 第二次不同情绪词未精确命中：表情向量已缓存，只算 1 条查询！
    picked2 = book.pick("招手", embed=fake_embed)
    assert picked2 is not None and len(calls[1]) == 1


def test_lexicon_mark_recalled_many_single_write_and_event_cap(tmp_path: Path):
    book = LexiconBook(tmp_path / "lexicon")
    e1 = book.upsert_active(
        term="梗A",
        meaning="含义A",
        scope="global",
        event_ids=[f"ev{i}" for i in range(50)],
        now=T0,
    )
    assert len(e1.event_ids) <= 32
    e2 = book.upsert_active(term="梗B", meaning="含义B", scope="global", now=T0)
    book.mark_recalled_many([e1.id, e2.id], now=T0 + timedelta(hours=1))
    assert book._entries[e1.id].recall_count == 1
    assert book._entries[e2.id].recall_count == 1


def test_usage_ledger_month_cost_cache_tracks_records(tmp_path: Path):
    ledger = UsageLedger(tmp_path / "usage.jsonl")
    assert ledger.month_cost("fallback", T0) == 0.0
    ledger.record(
        backend="fallback",
        model="ds",
        input_tokens=100,
        output_tokens=50,
        cost_usd=0.125,
        purpose="chat",
        now=T0,
    )
    assert ledger.month_cost("fallback", T0) == 0.125
    ledger.record(
        backend="fallback",
        model="ds",
        input_tokens=100,
        output_tokens=50,
        cost_usd=0.25,
        purpose="chat",
        now=T0,
    )
    assert ledger.month_cost("fallback", T0) == 0.375


def test_file_inbox_preview_reads_bounded_prefix_and_inventory_cache(tmp_path: Path):
    cfg = FilesSkillConfig(preview_chars=50)
    inbox = FileInbox(cfg, tmp_path, tmp_path / "workspace")
    big = tmp_path / "big.txt"
    big.write_text("a" * 50000, encoding="utf-8")
    preview = inbox._preview(big)
    assert "后面还有" in preview and len(preview) < 120

    access = FileAccess(cfg, tmp_path, tmp_path / "workspace", lambda: [])
    ctx = SkillContext("qq", "private:1", "p1", True, True)
    saved = access.save_new("note.txt", b"hello", ctx)
    first = access.inventory(ctx)
    second = access.inventory(ctx)
    assert saved.resolve() in first and first == second
    # 写入新文件后立即刷新，不返回陈旧缓存
    saved2 = access.save_new("note2.txt", b"world", ctx)
    third = access.inventory(ctx)
    assert saved2.resolve() in third


def test_trpg_store_initializes_once_with_wal(tmp_path: Path):
    store = Store(tmp_path / "trpg.sqlite")
    with store.connect() as conn:
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert str(mode).lower() == "wal"
    assert store._initialized is True
    # 再次连接不重复建表
    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM campaigns").fetchone()[0] == 0


def test_web_settings_describe_works_after_hoist(tmp_path: Path):
    from companion.web import settings as web_settings

    (tmp_path / "config.toml").write_text("", encoding="utf-8")
    load_config(tmp_path, environ={})
    fields = web_settings.describe(tmp_path)
    assert len(fields) > 20
    assert all("value" in f and "default" in f for f in fields)
