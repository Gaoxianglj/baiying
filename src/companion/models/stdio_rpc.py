"""基于 stdio JSON-RPC 的长驻子进程公共基类（供 Codex / AGY 订阅后端复用）。"""

from __future__ import annotations

import json
import logging
import os
import queue
import subprocess
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

from companion.models.openai_compat import ModelError
from companion.models.runtime import Observer, RunControl

log = logging.getLogger(__name__)


class StdioJsonRpcProcess:
    """封装 JSON-RPC over stdio 子进程的启动、收发、超时、stderr 采集与优雅关闭。"""

    _rpc_label: str = "json-rpc"
    _capture_stderr: bool = False
    _include_jsonrpc_version: bool = False

    def _init_rpc(
        self,
        *,
        command: list[str],
        workdir: Path,
        timeout: float,
        env: dict[str, str] | None,
    ) -> None:
        self._command = command
        self._workdir = workdir
        self.timeout = timeout
        self._env = env
        self._proc: subprocess.Popen[str] | None = None
        self._inbox: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self._stderr: deque[str] = deque(maxlen=30)
        self._stderr_lock = threading.Lock()
        self._next_id = 0
        self._reader: threading.Thread | None = None
        self._stderr_reader: threading.Thread | None = None
        self._lock = threading.Lock()
        self._send_lock = threading.Lock()
        self._observer: Observer | None = None
        self._control: RunControl | None = None
        self._control_sent: set[str] = set()
        self._interrupt_sent = False

    def _spawn_process(self) -> None:
        with self._stderr_lock:
            self._stderr.clear()
        stderr_target = subprocess.PIPE if self._capture_stderr else subprocess.DEVNULL
        try:
            self._proc = subprocess.Popen(
                self._command,
                cwd=self._workdir,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=stderr_target,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=self._env,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        except OSError as e:
            raise ModelError(f"无法启动 {self._rpc_label}：{e}", retryable=True) from e
        self._inbox = queue.Queue()
        self._reader = threading.Thread(target=self._read_loop, args=(self._proc,), daemon=True)
        self._reader.start()
        if self._capture_stderr:
            self._stderr_reader = threading.Thread(
                target=self._read_stderr, args=(self._proc,), daemon=True
            )
            self._stderr_reader.start()
        else:
            self._stderr_reader = None

    def _close_process(self) -> None:
        proc, self._proc = self._proc, None
        if proc is not None:
            try:
                if proc.stdin is not None:
                    proc.stdin.close()
                proc.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                proc.kill()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
        for t in (self._reader, self._stderr_reader):
            if t is not None:
                t.join(timeout=5)

    def close(self) -> None:
        self._close_process()

    def _send(self, message: dict[str, Any]) -> None:
        try:
            with self._send_lock:
                proc = self._proc
                if proc is None or proc.stdin is None:
                    raise ModelError(f"{self._rpc_label} 进程未启动", retryable=True)
                proc.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
                proc.stdin.flush()
        except (OSError, ValueError) as e:
            raise ModelError(f"{self._rpc_label} 已退出：{e}", retryable=True) from e

    def _request(
        self, method: str, params: dict[str, Any], *, timeout: float | None = None
    ) -> dict[str, Any]:
        self._next_id += 1
        request_id = self._next_id
        deadline = time.monotonic() + (self.timeout if timeout is None else timeout)
        payload: dict[str, Any] = {"id": request_id, "method": method, "params": params}
        if self._include_jsonrpc_version:
            payload = {"jsonrpc": "2.0", **payload}
        self._send(payload)
        while True:
            msg = self._receive(deadline=deadline)
            if msg.get("id") == request_id and "method" not in msg:
                if "error" in msg:
                    err = msg["error"]
                    text = err.get("message", str(err)) if isinstance(err, dict) else str(err)
                    raise ModelError(
                        f"{method} 失败：{text}",
                        retryable=self._is_retryable_error(text),
                    )
                return msg.get("result") or {}
            self._handle_side_message(msg)

    def _is_retryable_error(self, text: str) -> bool:
        del text
        return False

    def _handle_side_message(self, msg: dict[str, Any]) -> None:
        del msg

    def _pump_control(self) -> None:
        return None

    def _consume_control_message(self, msg: dict[str, Any]) -> bool:
        del msg
        return False

    def _observe(self, method: str, params: dict[str, Any]) -> None:
        if self._observer is not None:
            self._observer(method, params)

    def _stderr_tail(self) -> str:
        with self._stderr_lock:
            return " | ".join(self._stderr)[-200:]

    def _receive(self, *, deadline: float | None = None) -> dict[str, Any]:
        limit = time.monotonic() + self.timeout if deadline is None else deadline
        try:
            while True:
                self._pump_control()
                remaining = limit - time.monotonic()
                if remaining <= 0:
                    raise queue.Empty
                try:
                    msg = self._inbox.get(timeout=min(1.0, remaining))
                except queue.Empty:
                    continue
                if isinstance(msg, dict) and self._consume_control_message(msg):
                    continue
                break
        except queue.Empty as e:
            self.close()
            raise ModelError(
                f"{self._rpc_label} {self.timeout:.0f} 秒没有响应", retryable=True
            ) from e
        if msg is None:
            tail = self._stderr_tail() if self._capture_stderr else ""
            if self._capture_stderr:
                self.close()
            else:
                self._proc = None
            detail = f"（{tail}）" if tail else ""
            raise ModelError(f"{self._rpc_label} 意外退出{detail}", retryable=True)
        return msg

    def _read_loop(self, proc: subprocess.Popen[str]) -> None:
        assert proc.stdout is not None
        inbox = self._inbox
        try:
            with proc.stdout:
                for line in proc.stdout:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        inbox.put(json.loads(line))
                    except json.JSONDecodeError:
                        log.debug("忽略 %s 非 JSON 输出：%s", self._rpc_label, line[:200])
        except Exception:
            log.debug("%s stdout 读取线程异常结束", self._rpc_label, exc_info=True)
        finally:
            inbox.put(None)

    def _read_stderr(self, proc: subprocess.Popen[str]) -> None:
        if proc.stderr is None:
            return
        try:
            with proc.stderr:
                for line in proc.stderr:
                    clean = line.strip()
                    if clean:
                        with self._stderr_lock:
                            self._stderr.append(clean)
        except Exception:
            log.debug("%s stderr 读取线程异常结束", self._rpc_label, exc_info=True)
