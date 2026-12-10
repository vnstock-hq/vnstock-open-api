"""What a source says about its rate limit, read from the response headers.

Hạn mức tần suất nguồn báo trong header phản hồi.

Each source writes it its own way, so a :class:`SourceSpec` names a reader (``rate_headers``):

- :func:`standard`: ``X-RateLimit-Limit``, ``X-RateLimit-Remaining``, ``X-RateLimit-Reset`` (any case).
  The reset may be an epoch in seconds or milliseconds, or seconds from now.
- :func:`fixed_window`: the same headers for a source that sends no reset but counts in a window of known
  length, such as SSI, which counts each endpoint per second.
- :func:`binance`: ``X-MBX-USED-WEIGHT-1M`` against the documented 6000 a minute per IP, reset at the
  next minute boundary.

Nothing here sends a request or sleeps: :class:`~vnstock_oapi.core.transport.Transport` keeps the last
reading per bucket and decides whether to wait.
"""

from __future__ import annotations

import math
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from vnstock_oapi.core.timeutil import VN_TZ

__all__ = ["SOURCE_WIDE", "RateLimit", "Reader", "binance", "fixed_window", "reset_epoch", "standard"]

# Bucket of a limit counted for the whole source (per IP or per key), not per endpoint path.
SOURCE_WIDE = "*"
# Below this share of the limit, a reading is ``low``.
LOW_SHARE = 0.1
BINANCE_WEIGHT_PER_MINUTE = 6000


@dataclass(frozen=True)
class RateLimit:
    """One reading of a source's limit. Một lần đọc hạn mức của nguồn.

    ``bucket`` is the endpoint path the limit applies to, or :data:`SOURCE_WIDE`. ``reset_at`` is an
    epoch in seconds, ``None`` when the source did not say. ``observed_at`` is when it was read.
    """

    bucket: str
    limit: int | None
    remaining: int | None
    reset_at: float | None
    observed_at: float

    @property
    def exhausted(self) -> bool:
        return self.remaining is not None and self.remaining <= 0

    @property
    def low(self) -> bool:
        if self.remaining is None or not self.limit:
            return False
        return self.remaining <= max(1, math.floor(self.limit * LOW_SHARE))

    def wait_seconds(self, now: float | None = None) -> float | None:
        """Seconds until the reset, ``None`` when unknown. Số giây tới lúc đặt lại."""
        if self.reset_at is None:
            return None
        return max(self.reset_at - (time.time() if now is None else now), 0.0)

    def as_dict(self, now: float | None = None) -> dict[str, Any]:
        """Plain values for JSON and the CLI; ``reset_at`` in Vietnam time (ISO 8601)."""
        reset = (
            datetime.fromtimestamp(self.reset_at, VN_TZ).isoformat(timespec="seconds")
            if self.reset_at is not None
            else None
        )
        wait = self.wait_seconds(now)
        return {
            "bucket": self.bucket,
            "limit": self.limit,
            "remaining": self.remaining,
            "reset_at": reset,
            "reset_in_s": None if wait is None else round(wait, 1),
            "low": self.low,
        }


class Reader(Protocol):
    def __call__(self, headers: Mapping[str, str], path: str, now: float) -> RateLimit | None: ...


def _header(headers: Mapping[str, str], name: str) -> str | None:
    """A header by name, any case (``httpx.Headers`` already is; a plain ``dict`` is not)."""
    value = headers.get(name)
    if value is not None:
        return value
    lowered = name.lower()
    for key, found in headers.items():
        if key.lower() == lowered:
            return found
    return None


def _integer(value: str | None) -> int | None:
    if value is None:
        return None
    try:
        return int(float(value.strip()))
    except ValueError:
        return None


def reset_epoch(value: str | None, now: float) -> float | None:
    """A reset header as an epoch in seconds: epoch ms, epoch s, or seconds from now.

    Mốc đặt lại theo epoch giây, từ epoch mili giây, epoch giây hoặc số giây tính từ lúc này.
    """
    if value is None:
        return None
    try:
        number = float(value.strip())
    except ValueError:
        return None
    if number < 0 or math.isnan(number) or math.isinf(number):
        return None
    if number > 1e12:
        return number / 1000.0
    if number > 1e9:
        return number
    return now + number


def standard(headers: Mapping[str, str], path: str, now: float) -> RateLimit | None:
    """``X-RateLimit-*``, one bucket per endpoint path. ``None`` when the response has none."""
    limit = _integer(_header(headers, "X-RateLimit-Limit"))
    remaining = _integer(_header(headers, "X-RateLimit-Remaining"))
    if limit is None and remaining is None:
        return None
    return RateLimit(
        bucket=path or SOURCE_WIDE,
        limit=limit,
        remaining=remaining,
        reset_at=reset_epoch(_header(headers, "X-RateLimit-Reset"), now),
        observed_at=now,
    )


def fixed_window(seconds: float) -> Reader:
    """``X-RateLimit-*`` of a source whose counter resets every ``seconds`` without saying when.

    Header ``X-RateLimit-*`` của nguồn đếm theo chu kỳ cố định mà không báo lúc đặt lại.

    A reading without a reset gets ``now + seconds``: the window the response was counted in has closed by
    then, so a used-up bucket waits at most one window instead of provoking a 429.
    """

    def read(headers: Mapping[str, str], path: str, now: float) -> RateLimit | None:
        reading = standard(headers, path, now)
        if reading is None or reading.reset_at is not None:
            return reading
        return RateLimit(reading.bucket, reading.limit, reading.remaining, now + seconds, reading.observed_at)

    return read


def binance(headers: Mapping[str, str], path: str, now: float) -> RateLimit | None:
    """``X-MBX-USED-WEIGHT-1M``: weight used this minute, for the whole IP."""
    used = _integer(_header(headers, "X-MBX-USED-WEIGHT-1M"))
    if used is None:
        return None
    return RateLimit(
        bucket=SOURCE_WIDE,
        limit=BINANCE_WEIGHT_PER_MINUTE,
        remaining=max(BINANCE_WEIGHT_PER_MINUTE - used, 0),
        reset_at=float(math.floor(now / 60.0) * 60 + 60),
        observed_at=now,
    )
