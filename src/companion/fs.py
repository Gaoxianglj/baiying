"""文件原子读写与 Windows 重试工具：消除多线程并发替换时的半写与 PermissionError。"""

from __future__ import annotations

import time
from pathlib import Path
from uuid import uuid4


def _replace_with_retry(src: Path, dst: Path, *, retries: int = 5, delay: float = 0.03) -> None:
    for attempt in range(retries):
        try:
            src.replace(dst)
            return
        except PermissionError:
            if attempt == retries - 1:
                raise
            time.sleep(delay * (attempt + 1))


def atomic_write_bytes(path: Path, data: bytes, *, retries: int = 5) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        tmp.write_bytes(data)
        _replace_with_retry(tmp, path, retries=retries)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def atomic_write_text(
    path: Path,
    text: str,
    *,
    encoding: str = "utf-8",
    newline: str | None = "\n",
    retries: int = 5,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        tmp.write_text(text, encoding=encoding, newline=newline)
        _replace_with_retry(tmp, path, retries=retries)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def read_text_retry(
    path: Path, *, encoding: str = "utf-8", retries: int = 3, delay: float = 0.03
) -> str | None:
    """读取文本文件；不存在返回 None，Windows 瞬时占用自动重试。"""
    for attempt in range(retries):
        try:
            return path.read_text(encoding=encoding)
        except FileNotFoundError:
            return None
        except PermissionError:
            if attempt == retries - 1:
                raise
            time.sleep(delay * (attempt + 1))
    return None
