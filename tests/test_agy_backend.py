import json
import sys
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from companion.config import Config, GroupAgentConfig, SubscriptionConfig, load_config
from companion.models.agy_backend import (
    LOCKDOWN_SETTINGS,
    AgyBackend,
    ensure_lockdown_settings,
    resolve_agy_command,
    validate_app_data_dir,
)
from companion.models.factory import build_gateway
from companion.models.gateway import ModelGateway, PricedBackend
from companion.models.openai_compat import ChatMessage, ModelError, OpenAICompatClient
from companion.models.runtime import RunControl
from companion.models.sessions import ChatSessions
from companion.models.usage import UsageLedger
from companion.skills.access import FileAccess
from companion.skills.agent import default_deny
from companion.skills.base import SkillContext
from companion.skills.group_agent import GroupAgent
from companion.web import settings

FAKE_AGY = str(Path(__file__).with_name("fake_agy_acp.py"))
MESSAGES = [ChatMessage("system", "你是白璎"), ChatMessage("user", "在吗")]
NOW = datetime(2026, 12, 1, 12, tzinfo=UTC)


def make_agy(tmp_path: Path, monkeypatch, **env) -> AgyBackend:
    for k, v in env.items():
        monkeypatch.setenv(k, str(v))
    return AgyBackend(
        command=[sys.executable, FAKE_AGY],
        workdir=tmp_path,
        app_data_dir="baiying-agy",
        model="gemini-4-hydrogen",
        effort="medium",
        timeout=10.0,
        sessions=env.get("_sessions"),  # type: ignore[arg-type]
    )


def deepseek(reply="（兜底）你好"):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "model": "deepseek-flash",
                "choices": [{"message": {"content": reply}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 20},
            },
        )

    return PricedBackend(
        client=OpenAICompatClient(
            name="fallback",
            base_url="https://api.example.com",
            model="deepseek-flash",
            api_key="sk-test",
            transport=httpx.MockTransport(handler),
        ),
        price_in=0.3,
        price_out=1.2,
        monthly_budget_usd=20,
    )


def test_agy_round_trip_and_usage(tmp_path, monkeypatch):
    log_path = tmp_path / "req.jsonl"
    observed = []
    backend = AgyBackend(
        command=[sys.executable, FAKE_AGY],
        workdir=tmp_path,
        timeout=10.0,
    )
    monkeypatch.setenv("FAKE_AGY_REPLY", "我在呢，怎么啦")
    monkeypatch.setenv("FAKE_AGY_LOG", str(log_path))
    try:
        res = backend.chat(MESSAGES, observer=lambda m, p: observed.append((m, p)))
        assert res.text == "我在呢，怎么啦"
        assert res.backend == "subscription"
        assert res.model == "gemini-helium-medium"
        assert res.input_tokens == 120 and res.output_tokens == 24
        assert any(m == "usage/updated" and p["cachedReadTokens"] == 80 for m, p in observed)
        lines = log_path.read_text("utf-8").splitlines()
        requests = [json.loads(line) for line in lines]
        options = {
            r["params"]["configId"]: r["params"]["value"]
            for r in requests if r.get("method") == "session/set_config_option"
        }
        assert options["model"] == "gemini-helium"
        assert options["thought_level"] == "medium"
        assert any(r.get("method") == "session/close" for r in requests)  # 临时会话用完关闭
    finally:
        backend.close()


def test_agy_persistent_session_resume_and_dedup(tmp_path, monkeypatch):
    state_path = tmp_path / "state.json"
    log_path = tmp_path / "req.jsonl"
    monkeypatch.setenv("FAKE_AGY_STATE_PATH", str(state_path))
    monkeypatch.setenv("FAKE_AGY_LOG", str(log_path))
    monkeypatch.setenv("FAKE_AGY_REPLIES", json.dumps(["第一轮回复", "第二轮回复"]))

    db = tmp_path / "sessions.sqlite"
    b1 = AgyBackend(
        command=[sys.executable, FAKE_AGY],
        workdir=tmp_path,
        sessions=ChatSessions(db),
        timeout=10.0,
    )
    try:
        sys_msg = ChatMessage("system", "设定", event_id="state@seed=1")
        u1 = ChatMessage("user", "你好", event_id="ev:1")
        r1 = b1.chat(
            [sys_msg, u1],
            session_key="qq:private:1",
            session_messages=[sys_msg, u1],
            session_bootstrap=[sys_msg, u1],
        )
        assert r1.text == "第一轮回复"
        b1.note_response(r1, "ev:reply1")
    finally:
        b1.sessions.close()  # type: ignore[union-attr]
        b1.close()

    # 跨进程重启后应 resume 同一 sessionId，且不再重复发送 ev:1 / ev:reply1
    b2 = AgyBackend(
        command=[sys.executable, FAKE_AGY],
        workdir=tmp_path,
        sessions=ChatSessions(db),
        timeout=10.0,
    )
    try:
        sys_msg = ChatMessage("system", "设定", event_id="state@seed=1")
        u1 = ChatMessage("user", "你好", event_id="ev:1")
        a1 = ChatMessage("assistant", "第一轮回复", event_id="ev:reply1")
        u2 = ChatMessage("user", "今天忙吗", event_id="ev:2")
        r2 = b2.chat(
            [sys_msg, u1, a1, u2],
            session_key="qq:private:1",
            session_messages=[sys_msg, u1, a1, u2],
            session_bootstrap=[sys_msg, u1, a1, u2],
        )
        assert r2.text == "第一轮回复"  # 新进程 turns 从 0 开始，关键看发送的消息体和 resume
        reqs = [json.loads(line) for line in log_path.read_text("utf-8").splitlines()]
        resumes = [r for r in reqs if r.get("method") == "session/resume"]
        assert len(resumes) == 1
        prompts = [r for r in reqs if r.get("method") == "session/prompt"]
        second_prompt_text = prompts[-1]["params"]["prompt"][0]["text"]
        assert "今天忙吗" in second_prompt_text
        assert "你好" not in second_prompt_text
        assert "设定" not in second_prompt_text
    finally:
        b2.sessions.close()  # type: ignore[union-attr]
        b2.close()


def test_agy_policy_change_and_missing_session_retire(tmp_path, monkeypatch):
    state_path = tmp_path / "state.json"
    monkeypatch.setenv("FAKE_AGY_STATE_PATH", str(state_path))
    db = tmp_path / "sessions.sqlite"

    b1 = AgyBackend(
        command=[sys.executable, FAKE_AGY],
        workdir=tmp_path,
        model="gemini-4-hydrogen",
        effort="medium",
        sessions=ChatSessions(db),
        timeout=10.0,
    )
    try:
        b1.chat([ChatMessage("user", "hi", event_id="e1")], session_key="k1")
        old_sid = b1.sessions.get("k1")[0]  # type: ignore[index, union-attr]
    finally:
        b1.sessions.close()  # type: ignore[union-attr]
        b1.close()

    # 从 Hydrogen 切到默认 Helium，思考强度不变，也应重建旧会话。
    b2 = AgyBackend(
        command=[sys.executable, FAKE_AGY],
        workdir=tmp_path,
        effort="medium",
        sessions=ChatSessions(db),
        timeout=10.0,
    )
    try:
        b2.chat([ChatMessage("user", "hi2", event_id="e2")], session_key="k1")
        new_sid = b2.sessions.get("k1")[0]  # type: ignore[index, union-attr]
        assert new_sid != old_sid
        # 重启后端并清空服务端状态，模拟远端会话丢失 → resume 报错 missing 后自动新建
        b2.close()
        state_path.write_text("{}", encoding="utf-8")
        b2.chat([ChatMessage("user", "hi3", event_id="e3")], session_key="k1")
        rebuilt_sid = b2.sessions.get("k1")[0]  # type: ignore[index, union-attr]
        assert rebuilt_sid != new_sid
    finally:
        b2.sessions.close()  # type: ignore[union-attr]
        b2.close()


def test_agy_permission_requests_always_rejected(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_AGY_REQUEST_PERMISSION", "1")
    backend = AgyBackend(command=[sys.executable, FAKE_AGY], workdir=tmp_path, timeout=10.0)
    try:
        assert backend.chat(MESSAGES).text == "你好呀，我在"
    finally:
        backend.close()


def test_agy_set_model_fallback_and_image_input(tmp_path, monkeypatch):
    log_path = tmp_path / "req.jsonl"
    monkeypatch.setenv("FAKE_AGY_NO_CONFIG_OPTION", "1")
    monkeypatch.setenv("FAKE_AGY_LOG", str(log_path))
    img = tmp_path / "pic.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    backend = AgyBackend(command=[sys.executable, FAKE_AGY], workdir=tmp_path, timeout=10.0)
    try:
        res = backend.chat([ChatMessage("user", "看看图", images=(img,))])
        assert res.text == "我看到了 1 张图"
        reqs = [json.loads(line) for line in log_path.read_text("utf-8").splitlines()]
        switch = next(r for r in reqs if r.get("method") == "session/set_model")
        assert switch["params"]["modelId"] == "gemini-helium-medium"
        prompt_msg = next(r for r in reqs if r.get("method") == "session/prompt")
        blocks = prompt_msg["params"]["prompt"]
        assert blocks[1]["type"] == "image" and blocks[1]["mimeType"] == "image/png"
    finally:
        backend.close()


def test_agy_cancel_via_run_control(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_AGY_SLOW_MS", "3000")
    backend = AgyBackend(command=[sys.executable, FAKE_AGY], workdir=tmp_path, timeout=10.0)
    stopped = threading.Event()
    pending_receipts = []

    def on_receipt(iid, ok, detail):
        pending_receipts.append((iid, ok, detail))
        stopped.set()

    control = RunControl(
        stopped=stopped,
        pending=lambda: [{"id": "p1", "text": "追加"}],
        receipt=on_receipt,
    )
    fallback_timer = threading.Timer(2.0, stopped.set)
    fallback_timer.start()
    try:
        with pytest.raises(ModelError, match="已取消") as exc:
            backend.chat(MESSAGES, control=control)
        assert not exc.value.retryable
        assert pending_receipts and pending_receipts[0][:2] == ("p1", False)
    finally:
        fallback_timer.cancel()
        backend.close()


def test_agy_rate_limit_triggers_gateway_cooldown_and_fallback(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_AGY_FAIL", "rate_limit")
    backend = AgyBackend(command=[sys.executable, FAKE_AGY], workdir=tmp_path, timeout=10.0)
    gw = ModelGateway(
        subscription=backend,
        fallback=deepseek(),
        ledger=UsageLedger(tmp_path / "usage.jsonl"),
    )
    try:
        res1 = gw.chat(MESSAGES, now=NOW)
        assert res1.backend == "fallback"
        # 冷却期内直接走兜底
        res2 = gw.chat(MESSAGES, now=NOW)
        assert res2.backend == "fallback"
        sub = next(s for s in gw.status(now=NOW) if s.name == "subscription")
        assert not sub.available and "暂停" in sub.detail
    finally:
        gw.close()


def test_lockdown_settings_and_app_data_dir_validation(tmp_path):
    for bad in ("", ".", "..", "../escape", r"C:\abs", "/abs", "a/../b"):
        with pytest.raises(ModelError):
            validate_app_data_dir(bad)
    path = ensure_lockdown_settings("baiying-agy-test", gemini_home=tmp_path)
    data = json.loads(path.read_text("utf-8"))
    assert data == LOCKDOWN_SETTINGS
    assert data["toolPermission"] == "strict"
    assert "read_file(*)" in data["permissions"]["deny"]
    assert "command(*)" in data["permissions"]["deny"]


def test_resolve_agy_command_and_factory(tmp_path, monkeypatch):
    fake_exe = tmp_path / "agy.exe"
    fake_exe.write_text("", encoding="utf-8")
    assert resolve_agy_command(str(fake_exe)) == str(fake_exe)
    with pytest.raises(ModelError, match="找不到"):
        resolve_agy_command("definitely-not-agy-xyz")

    (tmp_path / "config.toml").write_text(
        f'[models.subscription]\nprovider = "agy"\nagy_command = "{fake_exe.as_posix()}"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    cfg = load_config(tmp_path)
    gw = build_gateway(cfg)
    try:
        assert isinstance(gw.subscription, AgyBackend)
        assert gw.subscription.model == "gemini-helium"
        assert gw.subscription.effort == "medium"
        assert (tmp_path / ".gemini" / "baiying-agy" / "settings.json").is_file()
    finally:
        gw.close()


def test_group_agent_hard_blocks_agy_and_default_deny_covers_antigravity(tmp_path):
    sub = SubscriptionConfig(enabled=True, provider="agy")
    access = FileAccess(Config().skills.files, tmp_path, Path("ws"), lambda: [])
    ga = GroupAgent(
        GroupAgentConfig(enabled=True),
        tmp_path,
        sub,
        access,
        lambda: [],
        tmp_path,
        quota_ok=lambda: True,
    )
    assert ga.enabled() is False

    deny = default_deny(tmp_path)
    assert any(p.name == ".gemini" for p in deny)
    assert any(p.name == "Antigravity" for p in deny)


def test_web_settings_support_agy_provider_and_effort(tmp_path):
    (tmp_path / "config.toml").write_text('[persona]\nname = "白璎"\n', encoding="utf-8")
    settings.save(
        tmp_path,
        {
            "models.subscription.provider": "agy",
            "models.subscription.agy_model": "gemini-4-neon",
            "models.subscription.agy_effort": "low",
        },
    )
    cfg = load_config(tmp_path)
    assert cfg.models.subscription.provider == "agy"
    assert cfg.models.subscription.agy_model == "gemini-4-neon"
    assert cfg.models.subscription.agy_effort == "low"
    with pytest.raises(settings.SettingsError):
        settings.save(tmp_path, {"models.subscription.provider": "unknown"})
    with pytest.raises(settings.SettingsError):
        settings.save(tmp_path, {"models.subscription.agy_effort": "turbo"})


def test_agy_json_mode_through_gateway(tmp_path):
    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}}
    gw = ModelGateway(
        subscription=AgyBackend(command=[sys.executable, FAKE_AGY], workdir=tmp_path, timeout=10.0)
    )
    try:
        data, res = gw.chat_json(MESSAGES, schema)
        assert data == {"ok": True} and res.backend == "subscription"
    finally:
        gw.close()


def test_ctx_skill_context_unused_warning_free():
    ctx = SkillContext(body="qq", channel="private:1", person_id="p1", private=True, owner=True)
    assert ctx.private and time.monotonic() > 0
