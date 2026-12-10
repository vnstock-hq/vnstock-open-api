"""The only network layer of vnstock-oapi.

Lớp mạng duy nhất của vnstock-oapi.

Every request to a source goes through :class:`Transport`. It enforces, for every source and every
fork that keeps this file:

- TLS fully verified against the operating system's store plus certifi (:func:`tls_context`); there is
  no ``verify`` knob.
- Only hosts on the source's allowlist; redirects are refused, never followed.
- GET only, unless the caller is a declared token endpoint (``allow_post=True``).
- Connect timeout 10 s, read timeout 30 s.
- A minimal User-Agent by default, ``Python/<major>.<minor>``, across HTTP and WebSocket clients,
  without library or project branding; no outbound request carries the word ``vnstock``. A built-in
  source whose REST gateway requires its official SDK header declares it in ``SourceSpec.user_agent``;
  registered extension sources always use the default ``USER_AGENT``.
- 429: wait ``Retry-After`` (or ``X-RateLimit-Reset``) once, plus :data:`RETRY_MARGIN_S` because the
  header counts whole seconds, at most 30 s, then give up. No other retries.
- The rate-limit headers of every response are read (the source's ``rate_headers`` reader, see
  :mod:`~vnstock_oapi.core.ratelimit`) and the last reading per bucket is kept. A bucket the source
  reported as used up waits for its reset before the next request (at most 30 s), or is refused with
  :class:`RateLimitError` without sending, so a known 429 is never provoked.
"""

from __future__ import annotations

import functools
import logging
import ssl
import sys
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import httpx

from vnstock_oapi.core import netdiag, ratelimit
from vnstock_oapi.core.ratelimit import SOURCE_WIDE, RateLimit, Reader
from vnstock_oapi.core.redact import RedactFilter, safe_url
from vnstock_oapi.errors import NetworkError, PolicyError, RateLimitError

__all__ = ["USER_AGENT", "Response", "Transport", "tls_context"]

logger = logging.getLogger("vnstock_oapi.transport")
logger.addFilter(RedactFilter())

USER_AGENT = f"Python/{sys.version_info[0]}.{sys.version_info[1]}"
# Text no outbound request may carry, in the URL, a header or the body. Matched case-insensitively.
UNDISCLOSED = ("vnstock",)
CONNECT_TIMEOUT_S = 10.0
READ_TIMEOUT_S = 30.0
RETRY_AFTER_CAP_S = 30.0
# Added to a wait after a 429: ``Retry-After: 1`` is rounded to the second, and a retry sent exactly one
# second later can still fall in the window that refused it.
RETRY_MARGIN_S = 0.25
_UNSET: Any = object()
_INVALID_JSON: Any = object()


@functools.lru_cache(maxsize=1)
def tls_context() -> ssl.SSLContext:
    """The one TLS context every client of this package uses: OS trust store, then certifi.

    Ngữ cảnh TLS chung: kho chứng chỉ của hệ điều hành, cộng thêm certifi.

    httpx verifies against certifi alone by default. Security software or corporate proxies that
    inspect HTTPS install a local root CA in the operating system's trust store, which the browser and
    pip trust while certifi alone does not. ``truststore`` verifies through the platform's native
    verifier, and ``certifi`` is loaded alongside it so minimal container environments without system
    CA bundles still verify standard roots. Certificate and hostname are always checked.
    """
    import certifi
    import truststore

    context = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cafile=certifi.where())
    return context


@dataclass
class Response:
    status: int
    headers: Mapping[str, str]
    content: bytes
    url: str
    method: str
    latency_ms: int
    request_count: int = 1
    extra: dict[str, Any] = field(default_factory=dict)
    _parsed: Any = field(default=_UNSET, init=False, repr=False, compare=False)

    @property
    def host(self) -> str:
        return urlsplit(self.url).hostname or ""

    def json(self) -> Any:
        import json

        if self._parsed is _UNSET:
            try:
                self._parsed = json.loads(self.content)
            except ValueError:
                self._parsed = _INVALID_JSON
        if self._parsed is _INVALID_JSON:
            raise ValueError("Response content is not valid JSON")
        return self._parsed


class _RateLimiter:
    """Keep a minimum gap between two requests to the same source within a process.

    Giữ khoảng cách tối thiểu giữa hai request tới cùng một nguồn trong tiến trình.
    """

    def __init__(self, per_second: float | None, *, sleep: Any = time.sleep) -> None:
        self._interval = 1.0 / per_second if per_second else 0.0
        self._next = 0.0
        self._lock = threading.Lock()
        self._sleep = sleep or time.sleep

    def wait(self) -> None:
        if not self._interval:
            return
        with self._lock:
            now = time.monotonic()
            delay = self._next - now
            self._next = max(now, self._next) + self._interval
        if delay > 0:
            self._sleep(delay)


def _retry_after_seconds(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return max(float(value), 0.0)
    except ValueError:
        return None


def _wait_seconds(headers: Mapping[str, str], now: float | None = None) -> float | None:
    """Seconds to wait after a 429: ``Retry-After``, else ``X-RateLimit-Reset``.

    Số giây phải chờ sau 429: ``Retry-After``; không có thì ``X-RateLimit-Reset``.

    ``X-RateLimit-Reset`` is an epoch in seconds at FHSC and DNSE; epoch milliseconds are read too, and
    a small value is read as a delay.
    """
    wait = _retry_after_seconds(ratelimit._header(headers, "Retry-After"))
    if wait is not None:
        return wait
    now = time.time() if now is None else now
    reset = ratelimit.reset_epoch(ratelimit._header(headers, "X-RateLimit-Reset"), now)
    return None if reset is None else max(reset - now, 0.0)


def _clock_text(epoch: float) -> str:
    from datetime import datetime

    from vnstock_oapi.core.timeutil import VN_TZ

    return datetime.fromtimestamp(epoch, VN_TZ).strftime("%H:%M:%S %d/%m")


class Transport:
    """HTTP client bound to one source's host allowlist.

    HTTP cho một nguồn, chỉ tới các host trong danh sách được phép.
    """

    def __init__(
        self,
        source: str,
        allowed_hosts: frozenset[str],
        *,
        rate_per_second: float | None = None,
        client: httpx.Client | None = None,
        sleep: Any = time.sleep,
        user_agent: str = USER_AGENT,
        rate_headers: Reader | None = ratelimit.standard,
        clock: Any = time.time,
    ) -> None:
        self.source = source
        self.allowed_hosts = allowed_hosts
        self._sleep = sleep or time.sleep
        self._clock = clock or time.time
        self._rate_headers = rate_headers
        self._readings: dict[str, RateLimit] = {}
        self._readings_lock = threading.Lock()
        self._limiter = _RateLimiter(rate_per_second, sleep=self._sleep)
        self._client = client or httpx.Client(
            verify=tls_context(),
            timeout=httpx.Timeout(READ_TIMEOUT_S, connect=CONNECT_TIMEOUT_S),
            follow_redirects=False,
            headers={"User-Agent": user_agent, "Accept": "application/json"},
        )
        self._client.follow_redirects = False
        self._client.headers["User-Agent"] = user_agent
        hooks = self._client.event_hooks.get("request", [])
        self._client.event_hooks["request"] = [*hooks, self._undisclosed]

    def _undisclosed(self, request: httpx.Request) -> None:
        """Refuse a request that names this library, its project or its author.

        Từ chối request có nhắc tên thư viện, dự án hay tác giả.
        """
        parts = [str(request.url), *(f"{k}: {v}" for k, v in request.headers.items())]
        text = "\n".join(parts).lower() + request.content.decode("utf-8", "replace").lower()
        if any(word in text for word in UNDISCLOSED):
            raise PolicyError(
                "Request không được nhắc tên thư viện hay dự án",
                source=self.source,
                url=safe_url(str(request.url)),
            )

    def _check(self, method: str, url: str, allow_post: bool) -> None:
        parts = urlsplit(url)
        if parts.scheme != "https":
            raise PolicyError("Chỉ cho phép https", source=self.source, url=safe_url(url))
        if parts.hostname not in self.allowed_hosts:
            raise PolicyError(
                f"Host {parts.hostname} không nằm trong danh sách được phép của {self.source}",
                source=self.source,
                url=safe_url(url),
            )
        if method != "GET" and not (method == "POST" and allow_post):
            raise PolicyError(
                f"Method {method} không được phép; vnstock-oapi chỉ đọc dữ liệu",
                source=self.source,
                url=safe_url(url),
            )

    def rate_limits(self) -> list[RateLimit]:
        """The last reading of each bucket, endpoint path order; empty before any response.

        Lần đọc hạn mức gần nhất của từng nhóm; rỗng khi chưa có phản hồi nào.
        """
        with self._readings_lock:
            return [self._readings[key] for key in sorted(self._readings)]

    def _observe(self, path: str, headers: Mapping[str, str]) -> None:
        if self._rate_headers is None:
            return
        try:
            reading = self._rate_headers(headers, path, self._clock())
        except Exception:  # noqa: BLE001 - a header the reader cannot parse never fails the request
            logger.debug("Không đọc được header hạn mức của %s", self.source)
            return
        if reading is None:
            return
        with self._readings_lock:
            self._readings[reading.bucket] = reading
        if reading.low:
            logger.info(
                "%s: còn %s/%s yêu cầu cho %s", self.source, reading.remaining, reading.limit, reading.bucket
            )

    def _respect(self, path: str, url: str) -> None:
        """Wait for, or refuse before sending, a bucket the source said is used up."""
        now = self._clock()
        with self._readings_lock:
            used_up = [
                r for key in (path, SOURCE_WIDE) if (r := self._readings.get(key)) is not None and r.exhausted
            ]
        for reading in used_up:
            wait = reading.wait_seconds(now)
            if wait is None:
                continue  # the source gave no reset: send, and let a 429 say when
            if wait > RETRY_AFTER_CAP_S:
                raise RateLimitError(
                    f"Đã dùng hết hạn mức {reading.limit} yêu cầu của {self.source}; nguồn đặt lại lúc "
                    f"{_clock_text(float(reading.reset_at or now))}. Chưa gửi yêu cầu này",
                    retry_after=wait,
                    source=self.source,
                    url=safe_url(url),
                )
            if wait > 0:
                logger.info("%s báo đã hết hạn mức, chờ %.1f giây tới lúc đặt lại", self.source, wait)
                self._sleep(wait)
            with self._readings_lock:
                if self._readings.get(reading.bucket) is reading:
                    del self._readings[reading.bucket]

    def _send(
        self,
        method: str,
        url: str,
        params: Mapping[str, Any] | None,
        json: Any,
        headers: Mapping[str, str] | None,
    ) -> httpx.Response:
        self._limiter.wait()
        try:
            return self._client.request(method, url, params=params, json=json, headers=headers)
        except httpx.TransportError as exc:
            # ``from None``: the chain may hold the request, so only the diagnosis travels on.
            raise self._network_error(exc, url) from None

    def _network_error(self, exc: httpx.TransportError, url: str) -> NetworkError:
        """Turn an httpx failure into a :class:`NetworkError` that names the cause and the fix."""
        timeout = self._client.timeout
        found = netdiag.explain(
            exc,
            url,
            trust_env=self._client.trust_env,
            connect_timeout_s=timeout.connect or CONNECT_TIMEOUT_S,
            read_timeout_s=timeout.read or READ_TIMEOUT_S,
        )
        logger.debug("%s: %s (%s)", self.source, found.reason, " <- ".join(found.chain))
        return NetworkError(
            found.message,
            reason=found.reason,
            hint=found.hint,
            detail=found.detail,
            source=self.source,
            url=safe_url(url),
        )

    def request(
        self,
        method: str,
        url: str,
        *,
        params: Mapping[str, Any] | None = None,
        json: Any = None,
        headers: Mapping[str, str] | None = None,
        allow_post: bool = False,
    ) -> Response:
        method = method.upper()
        self._check(method, url, allow_post)
        path = urlsplit(url).path
        self._respect(path, url)
        started = time.monotonic()
        count = 1
        resp = self._send(method, url, params, json, headers)
        self._observe(path, resp.headers)
        if resp.status_code == 429:
            wait = _wait_seconds(resp.headers)
            if wait is None or wait > RETRY_AFTER_CAP_S:
                raise RateLimitError(
                    "Nguồn báo vượt giới hạn tần suất (429)",
                    retry_after=wait,
                    source=self.source,
                    http_status=429,
                    url=safe_url(url),
                )
            wait += RETRY_MARGIN_S
            logger.info("429 từ %s, chờ %.1f giây theo nguồn rồi gửi lại một lần", self.source, wait)
            self._sleep(wait)
            count += 1
            resp = self._send(method, url, params, json, headers)
            self._observe(path, resp.headers)
            if resp.status_code == 429:
                raise RateLimitError(
                    "Nguồn vẫn báo vượt giới hạn tần suất sau khi đã chờ",
                    retry_after=_wait_seconds(resp.headers),
                    source=self.source,
                    http_status=429,
                    url=safe_url(url),
                )
        return Response(
            status=resp.status_code,
            headers=dict(resp.headers),
            content=resp.content,
            url=str(resp.request.url),
            method=method,
            latency_ms=int((time.monotonic() - started) * 1000),
            request_count=count,
        )

    def close(self) -> None:
        self._client.close()
