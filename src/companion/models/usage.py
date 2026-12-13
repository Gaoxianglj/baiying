"""按量计费后端的用量账本：每次调用一行 JSON，按自然月汇总花费。"""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime
from pathlib import Path


class UsageLedger:
    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._cache_stamp: tuple[int, int] | None = None
        self._cache_totals: dict[tuple[str, str], float] = {}

    def record(
        self,
        *,
        backend: str,
        model: str,
        input_tokens: int,
        output_tokens: int,
        cost_usd: float,
        purpose: str,
        now: datetime | None = None,
    ) -> None:
        now = now or datetime.now(UTC)
        month = now.astimezone(UTC).strftime("%Y-%m")
        rounded = round(cost_usd, 6)
        line = json.dumps(
            {
                "ts": now.astimezone(UTC).isoformat(timespec="seconds"),
                "backend": backend,
                "model": model,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "cost_usd": rounded,
                "purpose": purpose,
            },
            ensure_ascii=False,
        )
        with self._lock:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with self._path.open("a", encoding="utf-8", newline="\n") as f:
                f.write(line + "\n")
            if self._cache_stamp is not None:
                try:
                    st = self._path.stat()
                    key = (backend, month)
                    self._cache_totals[key] = self._cache_totals.get(key, 0.0) + rounded
                    self._cache_stamp = (st.st_mtime_ns, st.st_size)
                except OSError:
                    self._cache_stamp = None

    def month_cost(self, backend: str, now: datetime | None = None) -> float:
        month = (now or datetime.now(UTC)).astimezone(UTC).strftime("%Y-%m")
        with self._lock:
            try:
                st = self._path.stat()
            except FileNotFoundError:
                self._cache_stamp = None
                self._cache_totals.clear()
                return 0.0
            stamp = (st.st_mtime_ns, st.st_size)
            if self._cache_stamp != stamp:
                totals: dict[tuple[str, str], float] = {}
                with self._path.open(encoding="utf-8") as f:
                    for line in f:
                        try:
                            row = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if not isinstance(row, dict):
                            continue
                        b = row.get("backend")
                        ts = str(row.get("ts", ""))[:7]
                        if not b or not ts:
                            continue
                        raw_cost = row.get("cost_usd", 0)
                        try:
                            val = float(raw_cost if raw_cost is not None else 0)
                        except (TypeError, ValueError):
                            continue
                        totals[(str(b), ts)] = totals.get((str(b), ts), 0.0) + val
                self._cache_totals = totals
                self._cache_stamp = stamp
            return self._cache_totals.get((backend, month), 0.0)


def estimate_cost(
    input_tokens: int, output_tokens: int, price_in: float, price_out: float
) -> float:
    """价格单位：美元 / 百万 token。"""
    return input_tokens / 1e6 * price_in + output_tokens / 1e6 * price_out
