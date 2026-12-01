"""AGY 订阅后端：通过官方 `agy acp`（Agent Client Protocol over stdio）调用 Antigravity 模型。

做法（基于 2026-12-01 阶段 0 实测）：
- 使用 `--disable-telemetry --include-default-customizations=false --app-data-dir <相对目录>`：
  隔离在 `~/.gemini/<app_data_dir>/`，不污染主人日常桌面端/CLI 会话与配置，同时复用系统凭据登录态。
- 写入官方 `permissions.deny` 规则与 `toolPermission="strict"`，彻底禁止读文件、写文件、执行命令、
  联网抓取及外部 MCP；若服务端仍请求 `session/request_permission`，一律拒绝。
- 聊天按频道保持持久会话（`session/resume`），`policy` 哈希包含 `"agy"` 与模型/思考强度，切换底座时
  自动退休旧线程并从事件日志重建；辅助调用使用临时会话并在完成后关闭。
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import mimetypes
import os
import queue
import shutil
import subprocess
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

from companion import __version__
from companion.models.codex_app_server import INSTRUCTIONS, render_prompt
from companion.models.openai_compat import ChatMessage, ChatResult, ModelError
from companion.models.runtime import Observer, RunControl, ToolSet
from companion.models.sessions import ChatSessions

log = logging.getLogger(__name__)

LOCKDOWN_SETTINGS: dict[str, Any] = {
    "agentMode": "",
    "toolPermission": "strict",
    "enableTerminalSandbox": False,
    "allowNonWorkspaceAccess": False,
    "disableSlashCommands": True,
    "permissions": {
        "deny": [
            "command(*)",
            "read_file(*)",
            "write_file(*)",
            "read_url(*)",
            "execute_url(*)",
            "download_url(*)",
            "mcp(*)",
        ]
    },
}

_RETRYABLE_HINTS = (
    "429",
    "resource_exhausted",
    "rate limit",
    "ratelimit",
    "usage limit",
    "quota",
    "limit reached",
    "too many requests",
    "overloaded",
    "unavailable",
    "timeout",
    "timed out",
    "unauthenticated",
    "not logged in",
    "login required",
    "auth",
    "oauth",
    "额度",
)
_MISSING_SESSION_HINTS = ("not found", "does not exist", "unknown session", "no session")


def validate_app_data_dir(app_data_dir: str) -> str:
    """`agy acp --app-data-dir` 仅接受相对 `~/.gemini` 的安全目录名。"""
    clean = app_data_dir.strip()
    if not clean or clean in {".", ".."}:
        raise ModelError("agy_app_data_dir 不能为空或当前/上级目录")
    p = Path(clean)
    if p.is_absolute() or ":" in clean or clean.startswith(("/", "\\")) or ".." in p.parts:
        raise ModelError(f"agy_app_data_dir 必须为相对目录名，不能是绝对路径：{app_data_dir}")
    return clean


def resolve_agy_command(agy_command: str) -> str:
    """定位 `agy` 可执行文件；Windows 下额外探测默认位置 `%LOCALAPPDATA%\\agy\\bin\\agy.exe`。"""
    candidate = Path(agy_command)
    if candidate.is_file():
        return str(candidate)
    found = shutil.which(agy_command)
    if found:
        return found
    if os.name == "nt" and agy_command.strip().lower() in {"agy", "agy.exe"}:
        local = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
        default_exe = local / "agy" / "bin" / "agy.exe"
        if default_exe.is_file():
            return str(default_exe)
    raise ModelError(f"找不到 {agy_command}：请先安装 AGY CLI 并登录 Google 账号")


def ensure_lockdown_settings(app_data_dir: str, *, gemini_home: Path | None = None) -> Path:
    """在隔离的 `~/.gemini/<app_data_dir>/settings.json` 写入全量工具禁用规则。"""
    clean = validate_app_data_dir(app_data_dir)
    root = (gemini_home or Path.home() / ".gemini") / clean
    root.mkdir(parents=True, exist_ok=True)
    path = root / "settings.json"
    path.write_text(json.dumps(LOCKDOWN_SETTINGS, indent=2, ensure_ascii=False), encoding="utf-8")
    return path


def _is_retryable(text: str) -> bool:
    lower = text.lower()
    return any(h in lower for h in _RETRYABLE_HINTS)


class AgyBackend:
    supports_runtime_hooks = True
    supports_rate_limits = False

    def __init__(
        self,
        *,
        command: list[str],
        workdir: Path,
        app_data_dir: str = "baiying-agy",
        model: str = "gemini-4-hydrogen",
        effort: str = "medium",
        timeout: float = 120.0,
        name: str = "subscription",
        env: dict[str, str] | None = None,
        instructions: str = INSTRUCTIONS,
        sessions: ChatSessions | None = None,
        persistent_chats: bool = True,
        recover_pending: bool = False,
    ) -> None:
        self.name = name
        self.instructions = instructions
        self._env = env
        self.app_data_dir = app_data_dir
        self.model = model
        self.effort = effort
        self.timeout = timeout
        self._command = command
        self._workdir = workdir
        self._proc: subprocess.Popen[str] | None = None
        self._inbox: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self._stderr: deque[str] = deque(maxlen=30)
        self._next_id = 0
        self._reader: threading.Thread | None = None
        self._stderr_reader: threading.Thread | None = None
        self._lock = threading.Lock()
        self._send_lock = threading.Lock()
        self.last_rate_limits = None
        self.sessions = sessions
        self.persistent_chats = persistent_chats
        self.recover_pending = recover_pending
        self.native_tools_supported = False
        self._loaded: set[str] = set()
        self._observer: Observer | None = None
        self._active_session: str | None = None
        self._control: RunControl | None = None
        self._control_sent: set[str] = set()
        self._interrupt_sent = False

    @classmethod
    def from_agy(
        cls,
        agy_command: str,
        workdir: Path,
        *,
        app_data_dir: str = "baiying-agy",
        model: str = "gemini-4-hydrogen",
        effort: str = "medium",
        gemini_home: Path | None = None,
        env: dict[str, str] | None = None,
        **kwargs: Any,
    ) -> AgyBackend:
        exe = resolve_agy_command(agy_command)
        clean_dir = validate_app_data_dir(app_data_dir)
        workdir.mkdir(parents=True, exist_ok=True)
        ensure_lockdown_settings(clean_dir, gemini_home=gemini_home)
        command = [
            exe,
            "acp",
            "--disable-telemetry",
            "--include-default-customizations=false",
            "--app-data-dir",
            clean_dir,
        ]
        return cls(
            command=command,
            workdir=workdir,
            app_data_dir=clean_dir,
            model=model,
            effort=effort,
            env=env,
            **kwargs,
        )

    # ---- 生命周期 ----

    def start(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            return
        self._loaded.clear()
        self._stderr.clear()
        try:
            self._proc = subprocess.Popen(
                self._command,
                cwd=self._workdir,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=self._env,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        except OSError as e:
            raise ModelError(f"无法启动 agy acp：{e}", retryable=True) from e
        self._inbox = queue.Queue()
        self._reader = threading.Thread(target=self._read_loop, args=(self._proc,), daemon=True)
        self._stderr_reader = threading.Thread(
            target=self._read_stderr, args=(self._proc,), daemon=True
        )
        self._reader.start()
        self._stderr_reader.start()
        try:
            self._request(
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientCapabilities": {},
                    "clientInfo": {"name": "companion", "title": "白璎", "version": __version__},
                },
            )
        except ModelError:
            self.close()
            raise

    def close(self) -> None:
        self._loaded.clear()
        self._active_session = None
        self._control = None
        proc, self._proc = self._proc, None
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.close()
            proc.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            proc.kill()
            proc.wait()
        for t in (self._reader, self._stderr_reader):
            if t is not None:
                t.join(timeout=5)

    # ---- 对外接口 ----

    def chat(
        self,
        messages: list[ChatMessage],
        *,
        json_schema: dict[str, Any] | None = None,
        max_tokens: int | None = None,
        session_key: str | None = None,
        session_messages: list[ChatMessage] | None = None,
        session_bootstrap: list[ChatMessage] | None = None,
        tools: ToolSet | None = None,
        observer: Observer | None = None,
        control: RunControl | None = None,
    ) -> ChatResult:
        del max_tokens, tools  # 阶段 1 原生工具由阶段 2 MCP 接入
        with self._lock:
            self.start()
            started = time.perf_counter()
            key = (
                session_key
                if self.sessions is not None and self.persistent_chats and json_schema is None
                else None
            )
            policy = hashlib.sha256(
                (
                    f"agy\n{self.model}\n{self.effort}\n{self.instructions}\n"
                    f"{self._workdir}\n{self.app_data_dir}\n"
                    + json.dumps(self._command, ensure_ascii=False)
                ).encode("utf-8")
            ).hexdigest()
            row = self.sessions.get(key) if key and self.sessions else None
            if row and (row[1] != policy or (row[2] and not self.recover_pending)):
                self.sessions.retire("policy-change" if row[1] != policy else "uncertain-turn", key)
                row = None
            session_id = row[0] if row else None
            need_configure = False
            if session_id and session_id not in self._loaded:
                try:
                    self._request(
                        "session/resume",
                        {"sessionId": session_id, "cwd": str(self._workdir), "mcpServers": []},
                    )
                    need_configure = True
                except ModelError as e:
                    if not any(s in str(e).lower() for s in _MISSING_SESSION_HINTS):
                        raise
                    assert self.sessions is not None and key is not None
                    self.sessions.retire("missing-thread", key)
                    session_id = None
                    row = None
            if session_id is None:
                created = self._request(
                    "session/new",
                    {
                        "cwd": str(self._workdir),
                        "mcpServers": [],
                        "_meta": {"antigravity": {"systemPrompt": {"append": self.instructions}}},
                    },
                )
                session_id = created.get("sessionId")
                if not session_id:
                    raise ModelError(f"session/new 返回异常：{str(created)[:200]}")
                if key and self.sessions is not None:
                    self.sessions.put(key, session_id, policy)
                need_configure = True
            if need_configure:
                self._apply_session_config(session_id)
            if key:
                self._loaded.add(session_id)

            selected = messages
            if key and self.sessions is not None:
                source = session_messages if row else session_bootstrap
                selected = [
                    m
                    for m in (source if source is not None else messages)
                    if m.event_id is None or self.sessions.unseen(key, m.event_id)
                ]

            prompt_blocks: list[dict[str, Any]] = [
                {"type": "text", "text": render_prompt(selected, json_schema)}
            ]
            for m in selected:
                for path in m.images:
                    mime = mimetypes.guess_type(path.name)[0] or "image/jpeg"
                    prompt_blocks.append(
                        {
                            "type": "image",
                            "data": base64.b64encode(path.read_bytes()).decode("ascii"),
                            "mimeType": mime,
                        }
                    )

            turn_started = False
            text = ""
            usage: dict[str, Any] = {}
            try:
                if key and self.sessions is not None:
                    self.sessions.pending(key)
                self._observer = observer
                self._active_session = session_id
                self._control = control
                self._control_sent.clear()
                self._interrupt_sent = False
                turn_started = True
                self._observe("turn/started", {"threadId": session_id, "turn": {}})
                text, usage = self._prompt_turn(session_id, prompt_blocks)
            except ModelError:
                if key and turn_started:
                    self.close()
                raise
            finally:
                if key is None and self._proc is not None and self._proc.poll() is None:
                    self._close_session_quietly(session_id)
                self._observer = None
                self._active_session = None
                self._control = None

            if key and self.sessions is not None:
                ids = [m.event_id for m in selected if m.event_id]
                self.sessions.complete(key, session_id, ids)

            in_tok = int(usage.get("inputTokens") or 0)
            out_tok = int(usage.get("outputTokens") or 0)
            return ChatResult(
                text=text,
                backend=self.name,
                model=f"{self.model}-{self.effort}" if self.effort else self.model,
                input_tokens=in_tok,
                output_tokens=out_tok,
                seconds=time.perf_counter() - started,
                raw={"session_key": key, "thread_id": session_id} if key else {},
            )

    def note_response(self, result: ChatResult, event_id: str) -> None:
        key, sid = result.raw.get("session_key"), result.raw.get("thread_id")
        if self.sessions and key and sid:
            self.sessions.complete(key, sid, [event_id])

    def rotate_sessions(self, reason: str) -> int:
        with self._lock:
            if self.sessions is None:
                return 0
            ids = self.sessions.retire(reason)
            if self._proc is not None and self._proc.poll() is None:
                for sid in ids:
                    if sid in self._loaded:
                        self._close_session_quietly(sid)
            self._loaded.difference_update(ids)
            return len(ids)

    def interrupt_current(self) -> None:
        if self._active_session and not self._interrupt_sent:
            self._interrupt_sent = True
            try:
                self._send(
                    {
                        "jsonrpc": "2.0",
                        "method": "session/cancel",
                        "params": {"sessionId": self._active_session},
                    }
                )
            except ModelError:
                pass

    def compact_session(self, session_key: str, observer: Observer | None = None) -> bool:
        del session_key, observer
        return False

    def read_rate_limits(self) -> None:
        return None

    # ---- 内部协议处理 ----

    def _apply_session_config(self, session_id: str) -> None:
        applied = False
        if self.model:
            try:
                self._request(
                    "session/set_config_option",
                    {"sessionId": session_id, "configId": "model", "value": self.model},
                )
                applied = True
            except ModelError as e:
                log.debug("session/set_config_option(model) 忽略：%s", e)
        if self.effort:
            try:
                self._request(
                    "session/set_config_option",
                    {"sessionId": session_id, "configId": "thought_level", "value": self.effort},
                )
            except ModelError as e:
                log.debug("session/set_config_option(thought_level) 忽略：%s", e)
        if not applied and self.model:
            model_id = f"{self.model}-{self.effort}" if self.effort else self.model
            try:
                self._request("session/set_model", {"sessionId": session_id, "modelId": model_id})
            except ModelError as e:
                log.debug("session/set_model 忽略：%s", e)

    def _close_session_quietly(self, session_id: str) -> None:
        try:
            self._request("session/close", {"sessionId": session_id})
        except ModelError as e:
            log.debug("关闭 AGY 临时会话失败（%s）：%s", session_id, e)

    def _prompt_turn(
        self, session_id: str, prompt_blocks: list[dict[str, Any]]
    ) -> tuple[str, dict[str, Any]]:
        self._next_id += 1
        request_id = self._next_id
        self._send(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": "session/prompt",
                "params": {"sessionId": session_id, "prompt": prompt_blocks},
            }
        )
        chunks: list[str] = []
        usage: dict[str, Any] = {}
        while True:
            msg = self._receive()
            if msg.get("id") == request_id and "method" not in msg:
                if "error" in msg:
                    err = msg["error"]
                    text = err.get("message", str(err)) if isinstance(err, dict) else str(err)
                    raise ModelError(f"AGY 对话失败：{text}", retryable=_is_retryable(text))
                result = msg.get("result") or {}
                if isinstance(result.get("usage"), dict):
                    usage = result["usage"]
                stop_reason = result.get("stopReason")
                if stop_reason == "cancelled":
                    raise ModelError("AGY 本轮已取消", retryable=False)
                if stop_reason not in (None, "end_turn"):
                    raise ModelError(
                        f"AGY 本轮异常结束（{stop_reason}）",
                        retryable=stop_reason in {"max_tokens", "rate_limited", "error"},
                    )
                reply = "".join(chunks).strip()
                if not reply:
                    raise ModelError("AGY 没有返回任何内容", retryable=True)
                if usage:
                    self._observe(
                        "usage/updated",
                        {
                            "threadId": session_id,
                            "inputTokens": usage.get("inputTokens"),
                            "outputTokens": usage.get("outputTokens"),
                            "cachedReadTokens": usage.get("cachedReadTokens"),
                            "thoughtTokens": usage.get("thoughtTokens"),
                        },
                    )
                return reply, usage

            method = msg.get("method")
            if method == "session/update":
                params = msg.get("params") or {}
                if params.get("sessionId") not in (None, session_id):
                    continue
                upd = params.get("update") or {}
                kind = upd.get("sessionUpdate")
                self._observe("session/update", upd)
                if kind == "agent_message_chunk":
                    content = upd.get("content") or {}
                    if content.get("type") == "text":
                        chunks.append(str(content.get("text", "")))
                elif kind == "usage_update" and isinstance(upd.get("usage"), dict):
                    usage = upd["usage"]
            else:
                self._handle_side_message(msg)

    def _send(self, message: dict[str, Any]) -> None:
        if self._proc is None or self._proc.stdin is None:
            raise ModelError("agy acp 进程未启动", retryable=True)
        try:
            with self._send_lock:
                self._proc.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
                self._proc.stdin.flush()
        except OSError as e:
            raise ModelError(f"agy acp 已退出：{e}", retryable=True) from e

    def _request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self._next_id += 1
        request_id = self._next_id
        self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        while True:
            msg = self._receive()
            if msg.get("id") == request_id and "method" not in msg:
                if "error" in msg:
                    err = msg["error"]
                    text = err.get("message", str(err)) if isinstance(err, dict) else str(err)
                    raise ModelError(f"{method} 失败：{text}", retryable=_is_retryable(text))
                return msg.get("result") or {}
            self._handle_side_message(msg)

    def _handle_side_message(self, msg: dict[str, Any]) -> None:
        method = msg.get("method")
        if "id" not in msg or method is None:
            return
        if method == "session/request_permission":
            opts = (msg.get("params") or {}).get("options") or []
            reject_opt = next(
                (o.get("optionId") for o in opts if "reject" in str(o.get("kind", "")).lower()),
                None,
            )
            outcome = (
                {"outcome": "selected", "optionId": reject_opt}
                if reject_opt
                else {"outcome": "cancelled"}
            )
            self._send({"jsonrpc": "2.0", "id": msg["id"], "result": {"outcome": outcome}})
            return
        self._send(
            {
                "jsonrpc": "2.0",
                "id": msg["id"],
                "error": {"code": -32601, "message": "本客户端不支持该请求"},
            }
        )

    def _observe(self, method: str, params: dict[str, Any]) -> None:
        if self._observer is not None:
            self._observer(method, params)

    def _pump_control(self) -> None:
        control = self._control
        if control is None or not self._active_session:
            return
        if control.stopped.is_set() or (control.deadline and time.monotonic() > control.deadline):
            self.interrupt_current()
            return
        for item in control.pending():
            if item["id"] in self._control_sent:
                continue
            self._control_sent.add(item["id"])
            control.receipt(
                item["id"],
                False,
                "当前 AGY 后端不支持运行中追加，将在下一轮投递",
            )

    def _receive(self) -> dict[str, Any]:
        deadline = time.monotonic() + self.timeout
        try:
            while True:
                self._pump_control()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise queue.Empty
                try:
                    msg = self._inbox.get(timeout=min(1.0, remaining))
                except queue.Empty:
                    continue
                break
        except queue.Empty as e:
            self.close()
            raise ModelError(f"agy acp {self.timeout:.0f} 秒没有响应", retryable=True) from e
        if msg is None:
            tail = " | ".join(self._stderr)[-200:]
            self._proc = None
            detail = f"（{tail}）" if tail else ""
            raise ModelError(f"agy acp 意外退出{detail}", retryable=True)
        return msg

    def _read_loop(self, proc: subprocess.Popen[str]) -> None:
        assert proc.stdout is not None
        inbox = self._inbox
        with proc.stdout:
            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    inbox.put(json.loads(line))
                except json.JSONDecodeError:
                    log.debug("忽略 agy 非 JSON 输出：%s", line[:200])
        inbox.put(None)

    def _read_stderr(self, proc: subprocess.Popen[str]) -> None:
        if proc.stderr is None:
            return
        with proc.stderr:
            for line in proc.stderr:
                clean = line.strip()
                if clean:
                    self._stderr.append(clean)
