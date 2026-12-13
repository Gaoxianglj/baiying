"""OpenAI 兼容接口的客户端：DeepSeek、Ollama 等都走这里。"""

from __future__ import annotations

import base64
import json
import logging
import mimetypes
import time
from dataclasses import dataclass, field
from ipaddress import ip_address
from pathlib import Path
from typing import Any

import httpx
import numpy as np

log = logging.getLogger(__name__)

_TOOL_UNSUPPORTED_HINTS = (
    "tool",
    "function",
    "unsupported",
    "not support",
    "invalid_request",
    "unknown field",
)


class ModelError(RuntimeError):
    """模型调用失败。`retryable` 表示换一个后端重试有意义（限流、额度、网络）。"""

    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


@dataclass(frozen=True)
class ChatMessage:
    role: str  # system / user / assistant / skill（技能返回的结果，发给 API 时按 user 处理）
    content: str
    images: tuple[Path, ...] = ()  # 本地图片（已转成 JPEG），只在 user 消息里使用
    event_id: str | None = None  # 稳定事件编号，仅用于本地持久会话去重，不发给 API

    def to_openai(self) -> dict[str, Any]:
        role = "user" if self.role == "skill" else self.role
        if not self.images:
            return {"role": role, "content": self.content}
        parts: list[dict[str, Any]] = [{"type": "text", "text": self.content}]
        for path in self.images:
            try:
                raw = path.read_bytes()
            except OSError as e:
                raise ModelError(f"读取图片失败：{path.name}（{e}）") from e
            mime = mimetypes.guess_type(path.name)[0] or "image/jpeg"
            b64 = base64.b64encode(raw).decode()
            parts.append(
                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}}
            )
        return {"role": role, "content": parts}


@dataclass
class ChatResult:
    text: str
    backend: str
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    seconds: float = 0.0
    raw: dict[str, Any] = field(default_factory=dict, repr=False)


class OpenAICompatClient:
    supports_tools = True

    def __init__(
        self,
        *,
        name: str,
        base_url: str,
        model: str | None,
        api_key: str | None = None,
        timeout: float = 120.0,
        extra_body: dict[str, Any] | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.name = name
        self.model = model
        self.extra_body = extra_body or {}
        self._tools_supported = True
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        host = httpx.URL(base_url).host or ""
        try:
            local = ip_address(host).is_loopback
        except ValueError:
            local = host.rstrip(".").lower() == "localhost"
        client_timeout = httpx.Timeout(timeout, connect=min(15.0, timeout))
        self._http = httpx.Client(
            base_url=base_url.rstrip("/"), headers=headers, timeout=client_timeout,
            transport=transport,
            trust_env=not local,  # 本地 Ollama 直连；远端 API 仍沿用用户代理与证书设置。
        )

    def close(self) -> None:
        self._http.close()

    @staticmethod
    def _openai_tools(specs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for s in specs:
            out.append(
                {
                    "type": "function",
                    "function": {
                        "name": s["name"],
                        "description": s.get("description", ""),
                        "parameters": s.get("inputSchema")
                        or {"type": "object", "properties": {}},
                    },
                }
            )
        return out

    @staticmethod
    def _tool_result_text(result: dict[str, Any]) -> str:
        parts = [
            str(item.get("text", ""))
            for item in result.get("contentItems") or []
            if item.get("type") == "inputText" and item.get("text")
        ]
        return "\n".join(parts) or ("完成" if result.get("success") else "执行失败")

    def chat(
        self,
        messages: list[ChatMessage],
        *,
        json_mode: bool = False,
        json_schema: dict[str, Any] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        tools: Any | None = None,
        control: Any | None = None,
    ) -> ChatResult:
        if not self.model:
            raise ModelError(f"{self.name} 没有配置模型名")
        payload_messages = [m.to_openai() for m in messages]
        if json_mode and json_schema is not None:
            schema_note = (
                "只输出严格符合以下 JSON Schema 的 JSON 对象：\n"
                + json.dumps(json_schema, ensure_ascii=False)
            )
            payload_messages.append({"role": "system", "content": schema_note})

        use_tools = bool(
            tools is not None
            and getattr(tools, "specs", None)
            and not json_mode
            and self._tools_supported
        )
        openai_tools = self._openai_tools(tools.specs) if use_tools else None

        start = time.perf_counter()
        total_in = 0
        total_out = 0
        last_data: dict[str, Any] = {}
        max_hops = 12 if use_tools else 1

        for _ in range(max_hops):
            if control is not None and (
                control.stopped.is_set()
                or (control.deadline and time.monotonic() > control.deadline)
            ):
                raise ModelError("任务已停止或达到运行时限，不再发起新的模型调用")
            body: dict[str, Any] = {
                **self.extra_body,
                "model": self.model,
                "messages": payload_messages,
            }
            if json_mode:
                body["response_format"] = {"type": "json_object"}
            if temperature is not None:
                body["temperature"] = temperature
            if max_tokens is not None:
                body["max_tokens"] = max_tokens
            if openai_tools:
                body["tools"] = openai_tools
                body["tool_choice"] = "auto"

            try:
                data = self._post("/chat/completions", body)
            except ModelError as e:
                if (
                    openai_tools
                    and not e.retryable
                    and ("HTTP 400" in str(e) or "HTTP 422" in str(e))
                    and any(h in str(e).lower() for h in _TOOL_UNSUPPORTED_HINTS)
                ):
                    log.warning("%s 不支持标准 tools 协议，自动回退文本标记模式：%s", self.name, e)
                    self._tools_supported = False
                    openai_tools = None
                    body.pop("tools", None)
                    body.pop("tool_choice", None)
                    data = self._post("/chat/completions", body)
                else:
                    raise

            last_data = data
            usage = data.get("usage") or {}
            total_in += int(usage.get("prompt_tokens") or 0)
            total_out += int(usage.get("completion_tokens") or 0)
            try:
                msg = data["choices"][0]["message"]
            except (KeyError, IndexError, TypeError) as e:
                raise ModelError(f"{self.name} 返回格式异常：{str(data)[:200]}") from e

            tool_calls = msg.get("tool_calls") if openai_tools else None
            if not tool_calls:
                text = msg.get("content") or ""
                return ChatResult(
                    text=text,
                    backend=self.name,
                    model=data.get("model") or self.model,
                    input_tokens=total_in,
                    output_tokens=total_out,
                    seconds=time.perf_counter() - start,
                    raw=last_data,
                )

            payload_messages.append(
                {
                    "role": "assistant",
                    "content": msg.get("content") or "",
                    "tool_calls": tool_calls,
                }
            )
            for tc in tool_calls:
                cid = str(tc.get("id") or f"tc_{len(payload_messages)}")
                fn = tc.get("function") or {}
                tname = str(fn.get("name") or "")
                raw_args = fn.get("arguments")
                try:
                    parsed = (
                        json.loads(raw_args)
                        if isinstance(raw_args, str) and raw_args.strip()
                        else (raw_args if isinstance(raw_args, dict) else {})
                    )
                except json.JSONDecodeError:
                    parsed = {}
                res = tools.call(tname, parsed, cid)
                payload_messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": cid,
                        "content": self._tool_result_text(res),
                    }
                )

        # 达到多跳工具上限后，不带 tools 再请求一次收尾回复
        final_body: dict[str, Any] = {
            **self.extra_body,
            "model": self.model,
            "messages": payload_messages,
        }
        if temperature is not None:
            final_body["temperature"] = temperature
        if max_tokens is not None:
            final_body["max_tokens"] = max_tokens
        data = self._post("/chat/completions", final_body)
        usage = data.get("usage") or {}
        total_in += int(usage.get("prompt_tokens") or 0)
        total_out += int(usage.get("completion_tokens") or 0)
        try:
            text = data["choices"][0]["message"]["content"] or ""
        except (KeyError, IndexError, TypeError) as e:
            raise ModelError(f"{self.name} 返回格式异常：{str(data)[:200]}") from e
        return ChatResult(
            text=text,
            backend=self.name,
            model=data.get("model") or self.model,
            input_tokens=total_in,
            output_tokens=total_out,
            seconds=time.perf_counter() - start,
            raw=data,
        )

    def embed(self, texts: list[str]) -> np.ndarray:
        """返回 L2 归一化后的向量矩阵（行 = 文本）。"""
        if not texts:
            return np.zeros((0, 0), dtype=np.float32)
        if not self.model:
            raise ModelError(f"{self.name} 没有配置模型名")
        data = self._post("/embeddings", {"model": self.model, "input": texts})
        try:
            rows = sorted(data["data"], key=lambda d: d["index"])
            matrix = np.asarray([r["embedding"] for r in rows], dtype=np.float32)
        except (KeyError, TypeError, ValueError) as e:
            raise ModelError(f"{self.name} 向量返回格式异常：{str(data)[:200]}") from e
        if matrix.ndim != 2 or len(matrix) != len(texts):
            raise ModelError(f"{self.name} 向量条数或维度异常：{matrix.shape}")
        norms = np.linalg.norm(matrix, axis=1, keepdims=True)
        return matrix / np.where(norms == 0, 1, norms)

    def _post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        try:
            resp = self._http.post(path, json=body)
        except httpx.HTTPError as e:
            raise ModelError(f"{self.name} 连接失败：{e}", retryable=True) from e
        if resp.status_code >= 400:
            # 401/403 是配置问题，换后端重试也没用；429 与 5xx 可以换后端
            retryable = resp.status_code == 429 or resp.status_code >= 500
            raise ModelError(
                f"{self.name} 返回 HTTP {resp.status_code}：{resp.text[:200]}", retryable=retryable
            )
        try:
            data = resp.json()
        except ValueError as e:
            raise ModelError(
                f"{self.name} 返回了非 JSON 响应：{resp.text[:200]}", retryable=True
            ) from e
        if not isinstance(data, dict):
            raise ModelError(
                f"{self.name} 返回了异常 JSON 结构：{str(data)[:200]}", retryable=True
            )
        return data
