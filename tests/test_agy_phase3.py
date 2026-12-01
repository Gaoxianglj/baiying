"""阶段 3 测试：AGY-10 电脑助手解耦与 AGY-11 双订阅互备（AGY ↔ Codex 自动接力）。"""

from __future__ import annotations

import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from companion.config import AgentSkillConfig, Config, load_config
from companion.core.companion import Companion
from companion.media import MediaStore
from companion.memory.events import EventLog
from companion.memory.layout import MemoryLayout, init_memory
from companion.models.agy_backend import AgyBackend
from companion.models.codex_app_server import CodexAppServerBackend
from companion.models.factory import build_gateway
from companion.models.gateway import ModelGateway, PricedBackend
from companion.models.openai_compat import ChatMessage, OpenAICompatClient
from companion.models.sessions import ChatSessions
from companion.models.usage import UsageLedger
from companion.skills.builtin import build_skills
from companion.skills.reminder import ReminderBook
from companion.web import settings as web_settings
from companion.web.server import ConsoleApp

FAKE_AGY = str(Path(__file__).with_name("fake_agy_acp.py"))
FAKE_CODEX = str(Path(__file__).with_name("fake_codex_app_server.py"))
MESSAGES = [ChatMessage("system", "你是白璎"), ChatMessage("user", "在吗")]
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def _child_env(extra: dict[str, str] | None) -> dict[str, str] | None:
    if extra is None:
        return None
    return dict(os.environ, **extra)


def _make_agy(
    tmp_path: Path,
    *,
    name: str = "subscription",
    sessions: ChatSessions | None = None,
    env: dict[str, str] | None = None,
    persistent: bool = False,
) -> AgyBackend:
    wd = tmp_path / f"agy-{name}"
    wd.mkdir(parents=True, exist_ok=True)
    return AgyBackend(
        command=[sys.executable, FAKE_AGY],
        workdir=wd,
        app_data_dir="test-agy",
        timeout=10.0,
        name=name,
        env=_child_env(env),
        sessions=sessions,
        persistent_chats=persistent,
        gemini_home=tmp_path / "gemini",
    )


def _make_codex(
    tmp_path: Path,
    *,
    name: str = "subscription",
    sessions: ChatSessions | None = None,
    env: dict[str, str] | None = None,
    persistent: bool = False,
) -> CodexAppServerBackend:
    wd = tmp_path / f"codex-{name}"
    wd.mkdir(parents=True, exist_ok=True)
    return CodexAppServerBackend(
        command=[sys.executable, FAKE_CODEX],
        workdir=wd,
        timeout=10.0,
        name=name,
        env=_child_env(env),
        sessions=sessions,
        persistent_chats=persistent,
    )


def _make_deepseek(reply: str = "（兜底）你好") -> PricedBackend:
    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            200,
            json={
                "model": "deepseek-flash",
                "choices": [{"message": {"content": reply}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 20},
            },
        )

    client = OpenAICompatClient(
        name="fallback",
        base_url="https://api.example.com",
        model="deepseek-flash",
        api_key="sk-test",
        transport=httpx.MockTransport(handler),
    )
    return PricedBackend(client=client, price_in=0.3, price_out=1.2, monthly_budget_usd=20)


# ---- AGY-10：电脑助手引擎配置与主通道解耦 ----


def test_agent_engine_config_locked_to_codex():
    cfg = AgentSkillConfig()
    assert cfg.engine == "codex"
    with pytest.raises(ValidationError):
        AgentSkillConfig(engine="agy")  # type: ignore[arg-type]


def test_codex_agent_decoupled_from_agy_cooldown_and_group_agent_still_blocked(tmp_path: Path):
    """主通道走 AGY 且冷却时，主人电脑助手不误杀；有 Codex 备援跟备援走；群沙箱仍硬禁。"""
    cfg = Config(root=tmp_path)
    cfg.models.subscription.provider = "agy"
    cfg.models.subscription.backup_provider = "none"
    cfg.skills.group_agent.enabled = True

    agy_sub = _make_agy(tmp_path, name="subscription")
    gw = ModelGateway(subscription=agy_sub)
    gw._pause_subscription(NOW + timedelta(hours=1))  # 模拟 AGY 冷却中

    log = EventLog(tmp_path / "events.jsonl")
    store = MediaStore(tmp_path / "media")
    reminders = ReminderBook(tmp_path / "reminders.json")
    skills = {s.name: s for s in build_skills(cfg, gw, reminders, log, store)}
    try:
        # 未开 Codex 备援时，主人电脑助手独立于 AGY 冷却状态
        assert skills["agent"].quota_ok() is True  # type: ignore[attr-defined]
        # 群聊沙箱仍被硬门禁禁止
        assert skills["group_agent"].quota_ok() is False  # type: ignore[attr-defined]

        # 开启 Codex 备援后，电脑助手 quota_ok 跟随 Codex 备援状态
        cfg2 = Config(root=tmp_path)
        cfg2.models.subscription.provider = "agy"
        cfg2.models.subscription.backup_provider = "codex"
        codex_bak = _make_codex(
            tmp_path, name="backup_subscription", env={"FAKE_USED_PERCENT": "100"}
        )
        gw2 = ModelGateway(subscription=agy_sub, backup_subscription=codex_bak)
        skills2 = {s.name: s for s in build_skills(cfg2, gw2, reminders, log, store)}
        try:
            assert skills2["agent"].quota_ok() is False  # type: ignore[attr-defined]
            assert skills2["group_agent"].quota_ok() is False  # type: ignore[attr-defined]
        finally:
            codex_bak.close()
    finally:
        agy_sub.close()


# ---- AGY-11：双订阅互备（AGY ↔ Codex → DeepSeek） ----


def test_dual_subscription_agy_to_codex_to_deepseek(tmp_path: Path):
    """主 AGY 触限 → 自动接力备 Codex → 备 Codex 也触限时再切 DeepSeek。"""
    agy_fail = _make_agy(tmp_path, name="subscription", env={"FAKE_AGY_FAIL": "rate_limit"})
    codex_ok = _make_codex(
        tmp_path, name="backup_subscription", env={"FAKE_REPLY": "来自 Codex 备订阅"}
    )
    gw = ModelGateway(
        subscription=agy_fail,
        backup_subscription=codex_ok,
        fallback=_make_deepseek("来自 DeepSeek"),
        ledger=UsageLedger(tmp_path / "usage.jsonl"),
    )
    try:
        r1 = gw.chat(MESSAGES, now=NOW)
        assert r1.backend == "backup_subscription"
        assert r1.text == "来自 Codex 备订阅"
        assert not gw.primary_subscription_available(NOW)
        assert gw.backup_subscription_available(NOW)
        assert gw.subscription_available(NOW)
        assert gw.active_subscription(NOW) is codex_ok

        statuses = {s.name: s for s in gw.status(now=NOW)}
        assert not statuses["subscription"].available and "暂停" in statuses["subscription"].detail
        assert statuses["backup_subscription"].available

        # 随后让备订阅也模拟冷却，下一次应平滑落入 DeepSeek
        gw._pause_slot(gw._backup, NOW)
        r2 = gw.chat(MESSAGES, now=NOW)
        assert r2.backend == "fallback"
        assert r2.text == "来自 DeepSeek"
        assert not gw.subscription_available(NOW)
    finally:
        gw.close()


def test_dual_subscription_codex_to_agy_on_quota_exhausted(tmp_path: Path):
    """主 Codex 额度用尽（100%）→ 不发多余请求，直接接力备 AGY。"""
    codex_full = _make_codex(tmp_path, name="subscription", env={"FAKE_USED_PERCENT": "100"})
    agy_ok = _make_agy(
        tmp_path, name="backup_subscription", env={"FAKE_AGY_REPLY": "来自 AGY 备订阅"}
    )
    gw = ModelGateway(
        subscription=codex_full,
        backup_subscription=agy_ok,
        fallback=_make_deepseek(),
    )
    try:
        r = gw.chat(MESSAGES, now=NOW)
        assert r.backend == "backup_subscription"
        assert r.text == "来自 AGY 备订阅"
        assert gw.active_subscription(NOW) is agy_ok
    finally:
        gw.close()


def test_dual_subscription_shared_sessions_isolate_by_policy(tmp_path: Path):
    """主备共享同一 ChatSessions 时，切换底座触发 policy-change 退休旧线程并安全重建。"""
    sessions = ChatSessions(tmp_path / "chat-sessions.sqlite")
    agy_sub = _make_agy(
        tmp_path,
        name="subscription",
        sessions=sessions,
        persistent=True,
        env={"FAKE_AGY_REPLY": "AGY 首轮"},
    )
    codex_bak = _make_codex(
        tmp_path,
        name="backup_subscription",
        sessions=sessions,
        persistent=True,
        env={"FAKE_REPLY": "Codex 接力"},
    )
    gw = ModelGateway(subscription=agy_sub, backup_subscription=codex_bak)
    try:
        r1 = gw.chat(
            MESSAGES,
            now=NOW,
            session_key="qq:private:1",
            session_messages=[ChatMessage("user", "你好", event_id="e1")],
            session_bootstrap=[ChatMessage("system", "你是白璎", event_id="state@sys=1")],
        )
        assert r1.backend == "subscription"
        gw.note_response(r1, "r1")
        row1 = sessions.get("qq:private:1")
        assert row1 is not None and row1[0]

        # 主订阅暂停，切换至 Codex 备订阅：应自动退休 AGY 线程并新建 Codex 线程
        gw._pause_subscription(NOW)
        r2 = gw.chat(
            MESSAGES,
            now=NOW,
            session_key="qq:private:1",
            session_messages=[ChatMessage("user", "接着聊", event_id="e2")],
            session_bootstrap=[ChatMessage("system", "你是白璎", event_id="state@sys=1")],
        )
        assert r2.backend == "backup_subscription"
        gw.note_response(r2, "r2")
        row2 = sessions.get("qq:private:1")
        assert row2 is not None and row2[0] != row1[0] and row2[1] != row1[1]
        assert gw.rotate_chat_sessions("sleep") == 1
        assert sessions.get("qq:private:1") is None
    finally:
        gw.close()  # 共享同一个 sessions 实例不能重复 close 报错


def test_build_gateway_dual_and_same_provider_skip(tmp_path: Path, monkeypatch):
    """factory 按 provider + backup_provider 装配双订阅；同源或备订阅缺失时优雅容错。"""
    fake_agy_bin = tmp_path / "agy.exe"
    fake_codex_bin = tmp_path / "codex.exe"
    fake_agy_bin.write_text("stub", encoding="utf-8")
    fake_codex_bin.write_text("stub", encoding="utf-8")
    monkeypatch.setattr(
        "companion.models.agy_backend.ensure_lockdown_settings",
        lambda *a, **kw: tmp_path / "s.json",
    )

    cfg = Config(root=tmp_path)
    cfg.models.subscription.provider = "agy"
    cfg.models.subscription.backup_provider = "codex"
    cfg.models.subscription.agy_command = str(fake_agy_bin)
    cfg.models.subscription.codex_command = str(fake_codex_bin)
    gw = build_gateway(cfg)
    try:
        assert isinstance(gw.subscription, AgyBackend)
        assert isinstance(gw.backup_subscription, CodexAppServerBackend)
        assert gw.subscription.name == "subscription"
        assert gw.backup_subscription.name == "backup_subscription"
        assert gw.subscription.sessions is gw.backup_subscription.sessions
    finally:
        gw.close()

    # 主备同源时跳过备订阅
    cfg.models.subscription.backup_provider = "agy"
    gw_same = build_gateway(cfg)
    try:
        assert gw_same.backup_subscription is None
        assert gw_same.backup_subscription_error is None
    finally:
        gw_same.close()

    # 备订阅缺失二进制时记录错误但不阻塞主订阅
    cfg.models.subscription.backup_provider = "codex"
    cfg.models.subscription.codex_command = str(tmp_path / "missing-codex.exe")
    gw_missing = build_gateway(cfg)
    try:
        assert gw_missing.subscription is not None
        assert gw_missing.backup_subscription is None
        assert gw_missing.backup_subscription_error is not None
    finally:
        gw_missing.close()


def test_console_settings_and_overview_for_dual_subscription(tmp_path: Path):
    """控制台可保存 backup_provider，概览返回 backup_provider 并能读取备订阅 Codex 额度窗口。"""
    init_memory(MemoryLayout(tmp_path / "data" / "memory"), "白璎", git=False)
    web_settings.save(
        tmp_path,
        {
            "models.subscription.provider": "agy",
            "models.subscription.backup_provider": "codex",
        },
    )
    loaded = load_config(tmp_path)
    assert loaded.models.subscription.provider == "agy"
    assert loaded.models.subscription.backup_provider == "codex"

    agy_sub = _make_agy(tmp_path, name="subscription")
    codex_bak = _make_codex(
        tmp_path, name="backup_subscription", env={"FAKE_USED_PERCENT": "35"}
    )
    gw = ModelGateway(subscription=agy_sub, backup_subscription=codex_bak)
    c = Companion(loaded, gateway=gw)
    try:
        app = ConsoleApp(tmp_path, "tok", companion=c)
        ov = app.overview(refresh=True)
        assert ov["subscription_provider"] == "agy"
        assert ov["backup_provider"] == "codex"
        names = [b["name"] for b in ov["backends"]]
        assert "subscription" in names and "backup_subscription" in names
        assert any(w["used"] == 35 for w in ov["quota_windows"])
    finally:
        c.close()


def test_painter_defaults_codex_first_with_agy_backup_and_failover(tmp_path: Path, monkeypatch):
    """绘图默认优先 Codex、AGY 留作备用：主画师失败或 429 时自动切备用画师重试成功。"""
    calls: list[str] = []
    out_codex = tmp_path / "codex.png"
    out_agy = tmp_path / "agy.png"
    out_codex.write_bytes(b"png-codex")
    out_agy.write_bytes(b"png-agy")

    class StubPainter:
        def __init__(self, tag: str, *, fail: bool = False):
            self.tag = tag
            self.fail = fail
            self.closed = False

        def generate_image(self, prompt: str, references=()):
            del references
            calls.append(self.tag)
            if self.fail:
                from companion.models.openai_compat import ModelError

                raise ModelError(f"{self.tag} 429 quota exhausted", retryable=True)
            return (out_codex if self.tag == "codex" else out_agy), prompt

        def close(self) -> None:
            self.closed = True

    codex_fail = False
    agy_fail = False
    monkeypatch.setattr(
        "companion.skills.builtin.CodexAppServerBackend.from_codex",
        lambda *a, **kw: StubPainter("codex", fail=codex_fail),
    )
    monkeypatch.setattr(
        "companion.skills.builtin.AgyBackend.from_agy",
        lambda *a, **kw: StubPainter("agy", fail=agy_fail),
    )

    cfg = Config(root=tmp_path)
    cfg.models.subscription.provider = "agy"  # 即使聊天主通道走 AGY
    assert cfg.skills.image.provider == "codex"
    assert cfg.skills.image.backup_provider == "agy"

    agy_sub = _make_agy(tmp_path, name="subscription")
    gw = ModelGateway(subscription=agy_sub)
    try:
        skills = {
            s.name: s
            for s in build_skills(
                cfg,
                gw,
                ReminderBook(tmp_path / "r.json"),
                EventLog(tmp_path / "e.jsonl"),
                MediaStore(tmp_path / "m"),
            )
        }
        image_skill = skills["image"]
        painter = image_skill._make_painter()  # type: ignore[attr-defined]
        try:
            # 1. 默认优先 Codex
            path, _ = painter.generate_image("画一朵小花")
            assert path == out_codex and calls == ["codex"]

            # 2. Codex 失败时自动回退到 AGY 备用画师
            codex_fail = True
            painter.close()
            calls.clear()
            path2, _ = painter.generate_image("画一只小猫")
            assert path2 == out_agy and calls == ["codex", "agy"]
        finally:
            painter.close()

        # 3. 切为 provider="agy", backup_provider="codex" 且 AGY 单独 429 时，自动切 Codex 重试
        cfg.skills.image.provider = "agy"
        cfg.skills.image.backup_provider = "codex"
        codex_fail = False
        agy_fail = True
        calls.clear()
        skills2 = {
            s.name: s
            for s in build_skills(
                cfg,
                gw,
                ReminderBook(tmp_path / "r2.json"),
                EventLog(tmp_path / "e2.jsonl"),
                MediaStore(tmp_path / "m2"),
            )
        }
        painter2 = skills2["image"]._make_painter()  # type: ignore[attr-defined]
        try:
            path3, _ = painter2.generate_image("画星空")
            assert path3 == out_codex and calls == ["agy", "codex"]
        finally:
            painter2.close()
    finally:
        gw.close()


def test_find_brain_image_allows_registered_subagent_and_blocks_unrelated_session(tmp_path: Path):
    """AGY image-generator 子代理落盘在 brain/<subagent_id>/ 时应安全放行，未登记目录严格拒绝。"""
    from companion.models.agy_backend import _find_brain_image

    brain_root = tmp_path / "brain"
    main_sid = "main-sess-1"
    sub_sid = "sub-agent-2"
    other_sid = "other-sess-3"

    sub_meta = brain_root / main_sid / ".system_generated" / "subagents"
    sub_meta.mkdir(parents=True)
    (sub_meta / f"{sub_sid}.json").write_text("{}", encoding="utf-8")

    (brain_root / sub_sid).mkdir(parents=True)
    sub_img = brain_root / sub_sid / "cat.png"
    sub_img.write_bytes(b"\x89PNG\r\n\x1a\n")

    (brain_root / other_sid).mkdir(parents=True)
    other_img = brain_root / other_sid / "secret.png"
    other_img.write_bytes(b"\x89PNG\r\n\x1a\n")

    # 1. 指向未登记的其他会话目录时，不采用该 URI（回退命中本会话登记的子代理图）
    found = _find_brain_image(brain_root, main_sid, f"见 file:///{other_img.as_posix()}")
    assert found == sub_img.resolve()

    # 2. 删掉子代理图后，指向未登记会话的 URI 必须返回 None（拒绝越界）
    sub_img.unlink()
    assert _find_brain_image(brain_root, main_sid, f"见 file:///{other_img.as_posix()}") is None
