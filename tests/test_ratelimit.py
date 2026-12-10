"""Rate-limit headers: read per source, kept per bucket, respected before the next request.

Các header ở đây là dữ liệu dựng sẵn cho từng kiểu đọc: SSI đếm theo từng endpoint, không có reset; DNSE có
reset dạng epoch giây; Binance chỉ báo trọng số đã dùng trong phút.
"""

from __future__ import annotations

import socket

import httpx
import pytest

import vnstock_oapi as oapi
from vnstock_oapi.core import ratelimit
from vnstock_oapi.core.transport import Transport, _wait_seconds
from vnstock_oapi.errors import RateLimitError
from vnstock_oapi.sources import binance, dnse, ssi

NOW = 1_795_940_000.0


def _transport(spec, handler, *, rate_headers=ratelimit.standard):
    sleeps: list[float] = []
    clock = {"now": NOW}

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock["now"] += seconds

    t = Transport(
        spec.name,
        spec.hosts,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        sleep=sleep,
        rate_headers=rate_headers,
        clock=lambda: clock["now"],
    )
    return t, sleeps


def test_standard_reader_any_case_and_every_reset_form() -> None:
    read = ratelimit.standard({"x-ratelimit-limit": "20", "x-ratelimit-remaining": "19"}, "/a", NOW)
    assert read is not None
    assert (read.bucket, read.limit, read.remaining, read.reset_at) == ("/a", 20, 19, None)
    assert ratelimit.reset_epoch("1795940166", NOW) == 1795940166
    assert ratelimit.reset_epoch("1795940166000", NOW) == 1795940166
    assert ratelimit.reset_epoch("30", NOW) == NOW + 30
    assert ratelimit.reset_epoch("soon", NOW) is None
    assert ratelimit.standard({"Content-Type": "application/json"}, "/a", NOW) is None


def test_low_share_and_plain_values() -> None:
    reading = ratelimit.RateLimit("/a", 20, 2, NOW + 60, NOW)
    assert reading.low and not reading.exhausted
    row = reading.as_dict(now=NOW)
    assert row["reset_in_s"] == 60 and row["reset_at"].endswith("+07:00")
    assert not ratelimit.RateLimit("/a", 100000, 99997, None, NOW).low


def test_binance_reports_weight_used_this_minute() -> None:
    reading = ratelimit.binance({"X-MBX-USED-WEIGHT-1M": "5900"}, "/api/v3/klines", NOW)
    assert reading is not None
    assert (reading.bucket, reading.limit, reading.remaining) == (ratelimit.SOURCE_WIDE, 6000, 100)
    assert reading.reset_at is not None and reading.reset_at % 60 == 0 and 0 < reading.reset_at - NOW <= 60
    assert binance.SPEC.rate_headers is ratelimit.binance
    assert ssi.SPEC.rate_headers({"X-RateLimit-Remaining": "0"}, "/a", NOW).reset_at == NOW + 1.0


def test_ssi_keeps_one_reading_per_endpoint() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        limit = "200" if request.url.path.endswith("accessToken") else "20"
        return httpx.Response(
            200, json={}, headers={"X-RATELIMIT-LIMIT": limit, "X-RATELIMIT-REMAINING": "7"}
        )

    t, _ = _transport(ssi.SPEC, handler)
    t.request("GET", "https://api.ssi.com.vn/api/v3/data/indexList")
    t.request("GET", "https://api.ssi.com.vn/api/v3/accessToken")
    assert [(r.bucket, r.limit) for r in t.rate_limits()] == [
        ("/api/v3/accessToken", 200),
        ("/api/v3/data/indexList", 20),
    ]


def test_a_used_up_bucket_waits_for_its_reset_without_a_429() -> None:
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.path)
        remaining = "0" if len(sent) == 1 else "99"
        return httpx.Response(
            200,
            json={},
            headers={
                "X-RateLimit-Limit": "100",
                "X-RateLimit-Remaining": remaining,
                "X-RateLimit-Reset": str(int(NOW) + 12),
            },
        )

    t, sleeps = _transport(dnse.SPEC, handler)
    url = "https://openapi.dnse.com.vn/price/ohlc"
    t.request("GET", url)
    t.request("GET", url)
    assert sleeps == [12]
    assert len(sent) == 2
    assert t.rate_limits()[0].remaining == 99


def test_a_reset_beyond_the_cap_is_refused_before_sending() -> None:
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.path)
        return httpx.Response(
            200,
            json={},
            headers={
                "X-RateLimit-Limit": "100000",
                "X-RateLimit-Remaining": "0",
                "X-RateLimit-Reset": str(int(NOW) + 3600),
            },
        )

    t, sleeps = _transport(dnse.SPEC, handler)
    url = "https://openapi.dnse.com.vn/price/ohlc"
    t.request("GET", url)
    with pytest.raises(RateLimitError) as caught:
        t.request("GET", url)
    assert len(sent) == 1 and sleeps == []
    assert caught.value.retry_after == pytest.approx(3600)
    assert "Chưa gửi" in caught.value.message
    # Another endpoint of the same source has its own bucket.
    t.request("GET", "https://openapi.dnse.com.vn/price/trades")
    assert len(sent) == 2


def test_used_up_without_a_reset_still_sends() -> None:
    sent: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(1)
        return httpx.Response(200, json={}, headers={"X-RATELIMIT-LIMIT": "20", "X-RATELIMIT-REMAINING": "0"})

    t, sleeps = _transport(ssi.SPEC, handler)
    url = "https://api.ssi.com.vn/api/v3/data/indexList"
    t.request("GET", url)
    t.request("GET", url)
    assert len(sent) == 2 and sleeps == []


def test_a_broken_reader_never_fails_the_request() -> None:
    def broken(headers, path, now):
        raise ValueError("bad header")

    t, _ = _transport(ssi.SPEC, lambda r: httpx.Response(200, json={}), rate_headers=broken)
    assert t.request("GET", "https://api.ssi.com.vn/api/v3/data/indexList").status == 200
    assert t.rate_limits() == []


def test_429_reset_in_milliseconds_is_read() -> None:
    assert _wait_seconds(httpx.Headers({"X-RateLimit-Reset": str(int((NOW + 5) * 1000))}), NOW) == 5


def test_source_rate_limits_and_check_row(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[], headers={"X-MBX-USED-WEIGHT-1M": "20"})

    t, _ = _transport(binance.SPEC, handler, rate_headers=ratelimit.binance)
    src = oapi.Source(binance.SPEC, transport=t)
    assert oapi.Source(binance.SPEC).rate_limits() == []  # nothing read, nothing sent
    row = src.check()
    assert row["ok"], row
    assert row["rate_limit"][0]["remaining"] == 5980
    assert row["rate_limit"][0]["bucket"] == "*"


def test_check_row_names_why_the_source_was_not_reached(monkeypatch: pytest.MonkeyPatch) -> None:
    from vnstock_oapi.core import netdiag

    monkeypatch.setattr(netdiag, "proxy_in_use", lambda url: None)

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("failed", request=request) from socket.gaierror(11001, "getaddrinfo failed")

    t, _ = _transport(binance.SPEC, handler)
    row = oapi.Source(binance.SPEC, transport=t).check()
    assert not row["ok"] and row["error"].startswith("NetworkError: Không tìm được địa chỉ")
    assert row["error_reason"] == "dns" and row["error"].split(" (source=")[0].endswith(row["error_hint"])
    assert row["error_detail"] == "gaierror: [Errno 11001] getaddrinfo failed"


def test_ssi_waits_out_its_one_second_window_instead_of_meeting_a_429() -> None:
    # An endpoint allowing one request a second: remaining 0 on every 200, no reset header.
    sent: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(1)
        return httpx.Response(200, json={}, headers={"X-RateLimit-Limit": "1", "X-RateLimit-Remaining": "0"})

    t, sleeps = _transport(ssi.SPEC, handler, rate_headers=ssi.SPEC.rate_headers)
    url = "https://api.ssi.com.vn/api/v3/data/corporateActions"
    for _ in range(3):
        t.request("GET", url)
    assert len(sent) == 3 and sleeps == [1.0, 1.0]
    # A bucket with requests left never waits.
    t.request("GET", "https://api.ssi.com.vn/api/v3/data/indexList")
    assert sleeps == [1.0, 1.0]


def test_fixed_window_keeps_a_reset_the_source_sent() -> None:
    read = ratelimit.fixed_window(1.0)
    assert read({"X-RateLimit-Remaining": "0"}, "/a", NOW).reset_at == NOW + 1.0
    sent = read({"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(int(NOW) + 9)}, "/a", NOW)
    assert sent.reset_at == int(NOW) + 9
    assert read({"Content-Type": "application/json"}, "/a", NOW) is None
