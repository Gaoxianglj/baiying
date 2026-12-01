"""模型网关：按顺序尝试 GPT 订阅 → 兜底 API → 本地模型。

- 订阅：任一额度窗口用到阈值（或调用报额度错误）就暂停使用，直到窗口重置。
- 兜底 API：按量计费，记账；本月花费达到预算后不再使用。
- 本地模型：可选，最后一道兜底。
"""

from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Protocol

from companion.models.codex_app_server import RateLimits
from companion.models.openai_compat import (
    ChatMessage,
    ChatResult,
    ModelError,
    OpenAICompatClient,
)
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


class ModelGateway:
    def __init__(
        self,
        *,
        subscription: SubscriptionBackend | None = None,
        subscription_error: str | None = None,
        switch_at_used_percent: float = 99.0,
        fallback: PricedBackend | None = None,
        local: PricedBackend | None = None,
        ledger: UsageLedger | None = None,
    ) -> None:
        self.subscription = subscription
        self.subscription_error = subscription_error
        self.switch_at = switch_at_used_percent
        self.fallback = fallback
        self.local = local
        self.ledger = ledger
        self.prefer: Prefer = "auto"
        self._paused_until: datetime | None = None
        self._limits_checked_at: datetime | None = None
        self._lock = threading.Lock()

    def close(self) -> None:
        if self.subscription is not None:
            self.subscription.close()
            sessions = getattr(self.subscription, "sessions", None)
            if sessions is not None:
                sessions.close()
        for b in (self.fallback, self.local):
            if b is not None:
                b.client.close()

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
        errors: list[str] = []
        active_prefer = prefer or self.prefer
        for name in self._order(prefer):
            if control and (control.stopped.is_set()
                            or (control.deadline and time.monotonic() > control.deadline)):
                raise ModelError("任务已停止或达到运行时限，不再发起新的模型调用")
            try:
                if observer is not None:
                    observer("backend/changed", {"backend": name})
                if name == "subscription":
                    if not self._subscription_ready(now):
                        continue
                    assert self.subscription is not None
                    result = self.subscription.chat(
                        messages, json_schema=json_schema, max_tokens=max_tokens,
                        **({"tools": tools, "observer": observer, "control": control}
                           if getattr(self.subscription, "supports_runtime_hooks", False) else {}),
                        **({"session_key": session_key, "session_messages": session_messages,
                            "session_bootstrap": session_bootstrap}
                           if session_key and getattr(self.subscription, "sessions", None)
                           is not None else {}),
                    )
                else:
                    priced = self.fallback if name == "fallback" else self.local
                    if priced is None or not self._within_budget(name, priced, now):
                        continue
                    known = {(m.role, m.content, m.images) for m in messages}
                    extra = [m for m in (tools.history if tools else [])
                             if (m.role, m.content, m.images) not in known]
                    result = priced.client.chat(
                        [*messages, *extra],
                        json_mode=json_schema is not None, max_tokens=max_tokens
                    )
                    self._record(name, priced, result, purpose, now)
            except ModelError as e:
                errors.append(f"{name}：{e}")
                log.warning("%s 调用失败：%s", name, e)
                if name == "subscription" and e.retryable:
                    self._pause_subscription(now)
                if not e.retryable and active_prefer == name:
                    break
                continue
            if json_schema is not None:
                result.text = _extract_json_text(result.text)
            return result
        raise ModelError("所有模型后端都不可用：" + ("；".join(errors) or "没有可用的后端"))

    def note_response(self, result: ChatResult, event_id: str) -> None:
        note = getattr(self.subscription, "note_response", None)
        if note is not None and result.backend == self.subscription.name:
            note(result, event_id)

    def rotate_chat_sessions(self, reason: str) -> int:
        rotate = getattr(self.subscription, "rotate_sessions", None)
        return rotate(reason) if rotate is not None else 0

    def interrupt_current(self) -> None:
        interrupt = getattr(self.subscription, "interrupt_current", None)
        if interrupt is not None:
            interrupt()

    def compact_session(self, key: str, observer: Observer | None = None) -> bool:
        compact = getattr(self.subscription, "compact_session", None)
        return compact(key, observer) if compact else False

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

    def status(self, now: datetime | None = None) -> list[BackendStatus]:
        now = now or datetime.now(UTC)
        out: list[BackendStatus] = []
        if self.subscription is None:
            out.append(BackendStatus("subscription", False, self.subscription_error or "未启用"))
        else:
            limits = self.subscription.last_rate_limits
            used = f"，额度已用 {limits.max_used_percent():.0f}%" if limits else ""
            if self._paused_until and now < self._paused_until:
                detail = f"暂停至 {self._paused_until.astimezone():%m-%d %H:%M}{used}"
                out.append(BackendStatus("subscription", False, detail))
            else:
                out.append(BackendStatus("subscription", True, "可用" + used))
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
        default = ["subscription", "fallback", "local"]
        chosen = prefer or self.prefer
        if chosen == "auto":
            return default
        return [chosen] + [n for n in default if n != chosen]

    def subscription_available(self, now: datetime | None = None) -> bool:
        """订阅现在能用（已配置、额度没到切换阈值）。"""
        return self._subscription_ready(now)

    def _subscription_ready(self, now: datetime | None) -> bool:
        if self.subscription is None:
            return False
        now = now or datetime.now(UTC)
        need_check = False
        with self._lock:
            if self._paused_until and now < self._paused_until:
                return False
            if not getattr(self.subscription, "supports_rate_limits", True):
                return True
            if self._limits_checked_at is None or now - self._limits_checked_at > RATE_LIMIT_CACHE:
                self._limits_checked_at = now
                need_check = True
        if not need_check:
            return True
        try:
            limits = self.subscription.read_rate_limits()
        except ModelError as e:
            log.warning("读取订阅额度失败：%s", e)
            return True  # 读不到额度也先试着用，失败会触发暂停
        if limits is not None and limits.max_used_percent() >= self.switch_at:
            reset = limits.reset_time(self.switch_at)
            paused_until = reset if reset and reset > now else now + DEFAULT_COOLDOWN
            with self._lock:
                self._paused_until = paused_until
            log.info("订阅额度已用到阈值，暂停至 %s", paused_until)
            return False
        return True

    def _pause_subscription(self, now: datetime | None) -> None:
        now = now or datetime.now(UTC)
        limits = self.subscription.last_rate_limits if self.subscription else None
        reset = limits.reset_time(self.switch_at) if limits else None
        with self._lock:
            self._paused_until = reset if reset and reset > now else now + DEFAULT_COOLDOWN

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


def _extract_json_text(text: str) -> str:
    """去掉模型偶尔包在 JSON 外面的 ``` 代码块。"""
    stripped = text.strip()
    if stripped.startswith("```"):
        stripped = stripped.split("\n", 1)[1] if "\n" in stripped else ""
        stripped = stripped.rsplit("```", 1)[0]
    return stripped.strip()
