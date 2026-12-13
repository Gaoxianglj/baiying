"""轻量后台守护：替代 PowerShell 常驻看门狗，崩溃后 5 秒自动重启。"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

_PORT_RE = re.compile(r"^\s*CONSOLE_PORT\s*=\s*(\d+)")


def _read_console_port(env_file: Path) -> str | None:
    if os.environ.get("CONSOLE_PORT"):
        return os.environ["CONSOLE_PORT"]
    if not env_file.exists():
        return None
    for line in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
        m = _PORT_RE.match(line)
        if m:
            return m.group(1)
    return None


def _write_log(log_path: Path, message: str) -> None:
    stamp = datetime.now().strftime("%m-%d %H:%M:%S")
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(f"{stamp} 守护：{message}\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="白璎轻量后台守护")
    parser.add_argument("--name", required=True, choices=("qq", "web"))
    parser.add_argument("--with-web", action="store_true")
    args = parser.parse_args(argv)

    root = Path(__file__).resolve().parents[2]
    run_dir = root / "data" / "run"
    logs_dir = root / "data" / "logs"
    run_dir.mkdir(parents=True, exist_ok=True)
    logs_dir.mkdir(parents=True, exist_ok=True)

    flag = run_dir / f"{args.name}.stop"
    service_pid = run_dir / f"{args.name}.pid"
    watchdog_pid = run_dir / f"{args.name}.watchdog.pid"
    watchdog_pid.write_text(str(os.getpid()), encoding="utf-8")

    port = _read_console_port(root / ".env")
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env.setdefault("OPENBLAS_NUM_THREADS", "1")
    env.setdefault("OMP_NUM_THREADS", "1")
    if port:
        env["CONSOLE_PORT"] = port

    python_exe = root / ".venv" / "Scripts" / "python.exe"
    if not python_exe.exists():
        python_exe = Path(sys.executable)

    create_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    try:
        while not flag.exists():
            day = datetime.now().strftime("%Y%m%d")
            daily_log = logs_dir / f"{args.name}-{day}.log"
            cmd = [str(python_exe), "-m", "companion", "--log-file", str(daily_log), args.name]
            if args.name == "qq" and args.with_web:
                cmd.append("--with-web")
                if port:
                    cmd.extend(["--web-port", port])
            elif args.name == "web":
                cmd.append("--no-browser")
                if port:
                    cmd.extend(["--port", port])

            stdout_path = logs_dir / f"{args.name}.stdout.log"
            stderr_path = logs_dir / f"{args.name}.stderr.log"
            with (
                stdout_path.open("w", encoding="utf-8") as out_fh,
                stderr_path.open("w", encoding="utf-8") as err_fh,
            ):
                proc = subprocess.Popen(
                    cmd,
                    cwd=str(root),
                    env=env,
                    stdout=out_fh,
                    stderr=err_fh,
                    creationflags=create_no_window,
                )
                service_pid.write_text(str(proc.pid), encoding="utf-8")
                code = proc.wait()

            if flag.exists():
                break
            if code == 3:
                _write_log(daily_log, "已经有一个实例在运行，守护退出")
                break
            _write_log(
                daily_log,
                f"进程退出（代码 {code}），5 秒后重启；错误输出见 {args.name}.stderr.log",
            )
            for _ in range(5):
                if flag.exists():
                    break
                time.sleep(1)
    finally:
        service_pid.unlink(missing_ok=True)
        watchdog_pid.unlink(missing_ok=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
