"""模型网关：按顺序尝试 GPT 订阅 → 兜底 API → 本地模型。

- 订阅：任一额度窗口用到阈值（或调用报额度错误）就暂停使用，直到窗口重置。
- 兜底 API：按量计费，记账；本月花费达到预算后不再使用。
- 本地模型：可选，最后一道兜底。
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Protocol

from companion.models.openai_compat import (
    ChatMessage,
    ChatResult,
    ModelError,
    OpenAICompatClient,
)
from companion.models.protocol import RateLimits
from companion.models.runtime import Observer, RunControl, ToolSet
from companion.models.sessions import ChatSessions
from companion.models.usage import UsageLedger, estimate_cost

log = logging.getLogger(__name__)

Prefer = Literal["auto", "subscription", "fallback", "local"]

RATE_LIMIT_CACHE = timedelta(seconds=60)
DEFAULT_COOLDOWN = timedelta(minutes=10)


class ChatBackend(Protocol):
    name: str

    def chat(self, messages: list[ChatMessage], **kwargs: Any) -> ChatResult: ...


class SubscriptionBackend(Protocol):
    """订阅主通道后端协议（Codex app-server / AGY ACP 共用）。"""

    name: str
    sessions: ChatSessions | None
    last_rate_limits: RateLimits | None
    native_tools_supported: bool
    supports_runtime_hooks: bool
    supports_rate_limits: bool

    def chat(self, messages: list[ChatMessage], **kwargs: Any) -> ChatResult: ...

    def close(self) -> None: ...

    def note_response(self, result: ChatResult, event_id: str) -> None: ...

    def rotate_sessions(self, reason: str) -> int: ...

    def interrupt_current(self) -> None: ...

    def compact_session(self, session_key: str, observer: Observer | None = None) -> bool: ...

    def read_rate_limits(self) -> RateLimits | None: ...


@dataclass
class PricedBackend:
    client: OpenAICompatClient
    price_in: float
    price_out: float
    monthly_budget_usd: float | None = None  # None 表示不限（如本地模型）


@dataclass
class BackendStatus:
    name: str
    available: bool
    detail: str


@dataclass
class _SubSlot:
    name: str
    backend: SubscriptionBackend | None
    error: str | None = None
    paused_until: datetime | None = None
    limits_checked_at: datetime | None = None


class ModelGateway:
    def __init__(
        self,
        *,
        subscription: SubscriptionBackend | None = None,
        subscription_error: str | None = None,
        backup_subscription: SubscriptionBackend | None = None,
        backup_subscription_error: str | None = None,
        switch_at_used_percent: float = 99.0,
        fallback: PricedBackend | None = None,
        local: PricedBackend | None = None,
        ledger: UsageLedger | None = None,
    ) -> None:
        self.subscription = subscription
        self.subscription_error = subscription_error
        self.backup_subscription = backup_subscription
        self.backup_subscription_error = backup_subscription_error
        self.switch_at = switch_at_used_percent
        self.fallback = fallback
        self.local = local
        self.ledger = ledger
        self.prefer: Prefer = "auto"
        self._primary = _SubSlot("subscription", subscription, subscription_error)
        self._backup = _SubSlot(
            "backup_subscription", backup_subscription, backup_subscription_error
        )
        self._lock = threading.Lock()

    @property
    def _paused_until(self) -> datetime | None:
        return self._primary.paused_until

    @_paused_until.setter
    def _paused_until(self, value: datetime | None) -> None:
        self._primary.paused_until = value

    @property
    def _limits_checked_at(self) -> datetime | None:
        return self._primary.limits_checked_at

    @_limits_checked_at.setter
    def _limits_checked_at(self, value: datetime | None) -> None:
        self._primary.limits_checked_at = value

    def _sync_slots(self) -> None:
        """保持槽位引用与外部直接赋值（测试常见）同步。"""
        with self._lock:
            self._primary.backend = self.subscription
            self._primary.error = self.subscription_error
            self._backup.backend = self.backup_subscription
            self._backup.error = self.backup_subscription_error

    def _sub_slots(self) -> list[_SubSlot]:
        self._sync_slots()
        return [self._primary, self._backup]

    def close(self) -> None:
        self._sync_slots()
        closed_sessions: set[int] = set()
        for slot in (self._primary, self._backup):
            if slot.backend is not None:
                sessions = getattr(slot.backend, "sessions", None)
                try:
                    slot.backend.close()
                except Exception:
                    log.exception("关闭 %s 后端失败", slot.name)
                if sessions is not None and id(sessions) not in closed_sessions:
                    closed_sessions.add(id(sessions))
                    try:
                        sessions.close()
                    except Exception:
                        log.exception("关闭 %s 会话库失败", slot.name)
        for b in (self.fallback, self.local):
            if b is not None:
                try:
                    b.client.close()
                except Exception:
                    log.exception("关闭 %s 客户端失败", b.client.name)

    # ---- 调用 ----

    def chat(
        self,
        messages: list[ChatMessage],
        *,
        purpose: str = "chat",
        json_schema: dict[str, Any] | None = None,
        max_tokens: int | None = None,
        now: datetime | None = None,
        session_key: str | None = None,
        session_messages: list[ChatMessage] | None = None,
        session_bootstrap: list[ChatMessage] | None = None,
        tools: ToolSet | None = None,
        observer: Observer | None = None,
        control: RunControl | None = None,
        prefer: Prefer | None = None,
    ) -> ChatResult:
        self._sync_slots()
        errors: list[str] = []
        active_prefer = prefer or self.prefer
        for name in self._order(prefer):
            if control and (control.stopped.is_set()
                            or (control.deadline and time.monotonic() > control.deadline)):
                raise ModelError("任务已停止或达到运行时限，不再发起新的模型调用")
            try:
                if name in ("subscription", "backup_subscription"):
                    slot = self._primary if name == "subscription" else self._backup
                    if not self._slot_ready(slot, now):
                        continue
                    assert slot.backend is not None
                    if observer is not None:
                        observer("backend/changed", {"backend": name})
                    result = slot.backend.chat(
                        messages, json_schema=json_schema, max_tokens=max_tokens,
                        **({"tools": tools, "observer": observer, "control": control}
                           if getattr(slot.backend, "supports_runtime_hooks", False) else {}),
                        **({"session_key": session_key, "session_messages": session_messages,
                            "session_bootstrap": session_bootstrap}
                           if session_key and getattr(slot.backend, "sessions", None)
                           is not None else {}),
                    )
                else:
                    priced = self.fallback if name == "fallback" else self.local
                    if priced is None or not self._within_budget(name, priced, now):
                        continue
                    if observer is not None:
                        observer("backend/changed", {"backend": name})
                    known = {(m.role, m.content, m.images) for m in messages}
                    extra = [m for m in (tools.history if tools else [])
                             if (m.role, m.content, m.images) not in known]
                    extra_kwargs: dict[str, Any] = {}
                    if getattr(priced.client, "supports_tools", False):
                        if json_schema is None and tools is not None:
                            extra_kwargs["tools"] = tools
                        if json_schema is not None:
                            extra_kwargs["json_schema"] = json_schema
                        if control is not None:
                            extra_kwargs["control"] = control
                    result = priced.client.chat(
                        [*messages, *extra],
                        json_mode=json_schema is not None,
                        max_tokens=max_tokens,
                        **extra_kwargs,
                    )
                    self._record(name, priced, result, purpose, now)
            except ModelError as e:
                errors.append(f"{name}：{e}")
                log.warning("%s 调用失败：%s", name, e)
                if name in ("subscription", "backup_subscription") and e.retryable:
                    self._pause_slot(self._primary if name == "subscription" else self._backup, now)
                if control and control.stopped.is_set():
                    raise ModelError("任务已停止或达到运行时限，不再发起新的模型调用") from e
                if not e.retryable:
                    msg_lower = str(e).lower()
                    if "已取消" in msg_lower or "interrupted" in msg_lower:
                        break
                    if active_prefer == name and not (
                        name == "subscription" and self.backup_subscription is not None
                    ):
                        break
                continue
            if json_schema is not None:
                result.text = _extract_json_text(result.text)
            return result
        raise ModelError("所有模型后端都不可用：" + ("；".join(errors) or "没有可用的后端"))

    def note_response(self, result: ChatResult, event_id: str) -> None:
        for slot in self._sub_slots():
            backend = slot.backend
            if backend is None:
                continue
            note = getattr(backend, "note_response", None)
            if note is not None and result.backend == backend.name:
                note(result, event_id)
                return

    def rotate_chat_sessions(self, reason: str) -> int:
        total = 0
        for slot in self._sub_slots():
            rotate = getattr(slot.backend, "rotate_sessions", None)
            if rotate is not None:
                total += rotate(reason)
        return total

    def interrupt_current(self) -> None:
        for slot in self._sub_slots():
            interrupt = getattr(slot.backend, "interrupt_current", None)
            if interrupt is not None:
                interrupt()

    def compact_session(self, key: str, observer: Observer | None = None) -> bool:
        for slot in self._sub_slots():
            compact = getattr(slot.backend, "compact_session", None)
            if compact and compact(key, observer):
                return True
        return False

    def chat_json(
        self,
        messages: list[ChatMessage],
        schema: dict[str, Any],
        *,
        purpose: str = "extract",
        now: datetime | None = None,
    ) -> tuple[dict[str, Any], ChatResult]:
        result = self.chat(messages, purpose=purpose, json_schema=schema, now=now)
        try:
            data = json.loads(result.text)
        except json.JSONDecodeError as e:
            raise ModelError(f"{result.backend} 没有返回合法 JSON：{result.text[:200]}") from e
        if not isinstance(data, dict):
            raise ModelError(f"{result.backend} 返回的 JSON 不是对象")
        return data, result

    # ---- 状态 ----

    def _slot_status(self, slot: _SubSlot, now: datetime) -> BackendStatus:
        with self._lock:
            backend = slot.backend
            error = slot.error
            paused_until = slot.paused_until
        if backend is None:
            return BackendStatus(slot.name, False, error or "未启用")
        limits = backend.last_rate_limits
        used = f"，额度已用 {limits.max_used_percent():.0f}%" if limits else ""
        if paused_until and now < paused_until:
            detail = f"暂停至 {paused_until.astimezone():%m-%d %H:%M}{used}"
            return BackendStatus(slot.name, False, detail)
        return BackendStatus(slot.name, True, "可用" + used)

    def status(self, now: datetime | None = None) -> list[BackendStatus]:
        self._sync_slots()
        now = now or datetime.now(UTC)
        out: list[BackendStatus] = [self._slot_status(self._primary, now)]
        if self._backup.backend is not None or self._backup.error:
            out.append(self._slot_status(self._backup, now))
        for name, priced in (("fallback", self.fallback), ("local", self.local)):
            if priced is None:
                out.append(BackendStatus(name, False, "未配置"))
                continue
            spent = self.ledger.month_cost(name, now) if self.ledger else 0.0
            budget = priced.monthly_budget_usd
            within = budget is None or spent < budget
            detail = f"{priced.client.model}，本月 ${spent:.4f}" + (
                f" / ${budget:.2f}" if budget is not None else ""
            )
            out.append(BackendStatus(name, within, detail))
        return out

    # ---- 内部 ----

    def _order(self, prefer: Prefer | None = None) -> list[str]:
        default = ["subscription"]
        if self.backup_subscription is not None:
            default.append("backup_subscription")
        default.extend(["fallback", "local"])
        chosen = prefer or self.prefer
        if chosen == "auto":
            return default
        if chosen == "subscription":
            return default
        return [chosen] + [n for n in default if n != chosen]

    def primary_subscription_available(self, now: datetime | None = None) -> bool:
        """主订阅现在能用（已配置、额度没到切换阈值且未冷却）。"""
        self._sync_slots()
        return self._slot_ready(self._primary, now)

    def backup_subscription_available(self, now: datetime | None = None) -> bool:
        """备用订阅现在能用（已配置、额度没到切换阈值且未冷却）。"""
        self._sync_slots()
        return self._slot_ready(self._backup, now)

    def active_subscription(self, now: datetime | None = None) -> SubscriptionBackend | None:
        """返回当前可用的订阅后端（优先主订阅，主不可用时返回备用订阅）。"""
        self._sync_slots()
        if self._slot_ready(self._primary, now):
            return self._primary.backend
        if self._slot_ready(self._backup, now):
            return self._backup.backend
        return None

    def subscription_available(self, now: datetime | None = None) -> bool:
        """主订阅或备用订阅任一可用即返回 True。"""
        return self.active_subscription(now) is not None

    def _subscription_ready(self, now: datetime | None) -> bool:
        self._sync_slots()
        return self._slot_ready(self._primary, now)

    def _slot_ready(self, slot: _SubSlot, now: datetime | None) -> bool:
        backend = slot.backend
        if backend is None:
            return False
        now = now or datetime.now(UTC)
        need_check = False
        with self._lock:
            if slot.paused_until and now < slot.paused_until:
                return False
            if not getattr(backend, "supports_rate_limits", True):
                return True
            if slot.limits_checked_at is None or now - slot.limits_checked_at > RATE_LIMIT_CACHE:
                slot.limits_checked_at = now
                need_check = True
        if not need_check:
            return True
        try:
            limits = backend.read_rate_limits()
        except ModelError as e:
            log.warning("读取订阅额度失败（%s）：%s", slot.name, e)
            return True  # 读不到额度也先试着用，失败会触发暂停
        if limits is not None and limits.max_used_percent() >= self.switch_at:
            reset = limits.reset_time(self.switch_at)
            paused_until = reset if reset and reset > now else now + DEFAULT_COOLDOWN
            with self._lock:
                slot.paused_until = paused_until
            log.info("订阅额度已用到阈值（%s），暂停至 %s", slot.name, paused_until)
            return False
        return True

    def _pause_subscription(self, now: datetime | None) -> None:
        self._pause_slot(self._primary, now)

    def _pause_slot(self, slot: _SubSlot, now: datetime | None) -> None:
        now = now or datetime.now(UTC)
        limits = slot.backend.last_rate_limits if slot.backend else None
        reset = limits.reset_time(self.switch_at) if limits else None
        with self._lock:
            slot.paused_until = reset if reset and reset > now else now + DEFAULT_COOLDOWN

    def _within_budget(self, name: str, priced: PricedBackend, now: datetime | None) -> bool:
        if priced.monthly_budget_usd is None or self.ledger is None:
            return True
        spent = self.ledger.month_cost(name, now)
        if spent >= priced.monthly_budget_usd:
            log.warning("%s 本月已花 $%.2f，达到预算，停止使用", name, spent)
            return False
        if spent >= 0.8 * priced.monthly_budget_usd:
            log.warning("%s 本月已花 $%.2f，超过预算的 80%%", name, spent)
        return True

    def _record(
        self,
        name: str,
        priced: PricedBackend,
        result: ChatResult,
        purpose: str,
        now: datetime | None,
    ) -> None:
        if self.ledger is None:
            return
        self.ledger.record(
            backend=name,
            model=result.model,
            input_tokens=result.input_tokens,
            output_tokens=result.output_tokens,
            cost_usd=estimate_cost(
                result.input_tokens, result.output_tokens, priced.price_in, priced.price_out
            ),
            purpose=purpose,
            now=now,
        )


_FENCE_RE = re.compile(r"```(?:json)?\s*\n?(.*?)```", re.DOTALL | re.IGNORECASE)


def _extract_json_text(text: str) -> str:
    """去掉模型偶尔包在 JSON 外面的说明文字或 ``` 代码块。"""
    stripped = text.strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        return stripped
    m = _FENCE_RE.search(stripped)
    if m:
        return m.group(1).strip()
    if stripped.startswith("```"):
        stripped = stripped.split("\n", 1)[1] if "\n" in stripped else ""
        stripped = stripped.rsplit("```", 1)[0]
        return stripped.strip()
    start = stripped.find("{")
    end = stripped.rfind("}")
    if start != -1 and end > start:
        return stripped[start : end + 1].strip()
    return stripped
