"""Name why a request never reached a source, and what the user can do about it.

Gọi tên lý do yêu cầu không tới được nguồn, và cách người dùng tự sửa.

httpx reports most failures as ``ConnectError`` whatever happened underneath; the real cause sits in the
exception chain (``socket.gaierror``, ``ConnectionRefusedError``, ``ssl.SSLEOFError``...). This module
walks that chain once and returns a stable ``reason``, a Vietnamese sentence with the fix, and a short
``detail`` taken from the innermost exception, so a user report alone tells DNS from a firewall.

httpx also reads proxies from the environment and, through :func:`urllib.request.getproxies`, from the
Windows registry and macOS network settings. A proxy left behind by a VPN or a debugging tool then breaks
every request in the same way, so a failed connection through a proxy is reported as ``proxy``.

Nothing here carries a key: operating-system error text holds none, and a proxy address is never
printed, because it may hold a user name and password. Only the name of the variable is shown.

Only :mod:`~vnstock_oapi.core.transport` imports an HTTP client, so httpx errors are recognised here by
class name. :mod:`urllib.request` is used only to read proxy settings, never to send.
"""

from __future__ import annotations

import errno
import os
import re
import socket
import ssl
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass
from urllib.parse import urlsplit

__all__ = ["REASONS", "Diagnosis", "explain", "proxy_in_use"]

# Stable values of ``NetworkError.reason``; callers may branch on them.
REASONS = (
    "dns",
    "proxy",
    "refused",
    "reset",
    "unreachable",
    "connect_timeout",
    "timeout",
    "tls_untrusted",
    "other",
)

DETAIL_MAX = 200
_PROXY_VARS = ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy")
# ENETUNREACH / EHOSTUNREACH, plus their Windows numbers (WSAENETUNREACH, WSAEHOSTUNREACH).
_UNREACHABLE = frozenset({errno.ENETUNREACH, errno.EHOSTUNREACH, 10051, 10065})
_DROPPED = (ConnectionResetError, ConnectionAbortedError, ssl.SSLEOFError, ssl.SSLZeroReturnError)
_EOF_TEXT = ("unexpected eof", "eof occurred in violation of protocol")
_CREDENTIALS_IN_URL = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^\s/@]+@")


@dataclass(frozen=True)
class Diagnosis:
    """What went wrong, in words a user can act on.

    Lỗi gì, nói bằng câu người dùng làm theo được.

    Attributes:
        reason: One of :data:`REASONS`.
        message: Vietnamese sentence for the user: what happened, then what to do.
        hint: The "what to do" part alone, for callers that show it apart (``e.action`` in vnstock).
        detail: ``Type: text`` of the innermost exception, at most 200 characters, or ``None``.
        chain: Every exception of the chain as ``Type: text``, outermost first, for debug logs.
    """

    reason: str
    message: str
    hint: str
    detail: str | None
    chain: tuple[str, ...]


def _is(exc: BaseException, name: str) -> bool:
    """Whether ``exc`` is an httpx error of class ``name`` or a subclass of it."""
    return any(cls.__name__ == name and cls.__module__.startswith("httpx") for cls in type(exc).__mro__)


def _walk(exc: BaseException) -> Iterator[BaseException]:
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def _describe(exc: BaseException) -> str:
    text = " ".join(str(exc).split())
    text = _CREDENTIALS_IN_URL.sub(r"\1***@", text)
    described = f"{type(exc).__name__}: {text}" if text else type(exc).__name__
    return described if len(described) <= DETAIL_MAX else described[: DETAIL_MAX - 1] + "…"


def proxy_in_use(url: str) -> str | None:
    """Where the proxy httpx would use for ``url`` comes from, or ``None`` when it goes direct.

    Proxy mà httpx dùng cho ``url`` lấy từ đâu; ``None`` khi đi thẳng.

    Returns:
        The name of the environment variable (``"HTTPS_PROXY"``...), ``"system"`` for the operating
        system's settings, or ``None``. Never the proxy address.
    """
    host = urlsplit(url).hostname or ""
    for name in _PROXY_VARS:
        if os.environ.get(name, "").strip():
            bypass = urllib.request.proxy_bypass_environment  # type: ignore[attr-defined]
            return None if bypass(host) else name
    try:
        proxies = urllib.request.getproxies()
        if not (proxies.get("https") or proxies.get("all")):
            return None
        return None if urllib.request.proxy_bypass(host) else "system"
    except (OSError, ValueError):
        return None


def _cert_refused(exc: BaseException) -> bool:
    return isinstance(exc, ssl.SSLCertVerificationError) or "certificate verify failed" in str(exc).lower()


def _reset(exc: BaseException) -> bool:
    if isinstance(exc, _DROPPED):
        return True
    eof = isinstance(exc, ssl.SSLError) or _is(exc, "RemoteProtocolError")
    return eof and any(marker in str(exc).lower() for marker in _EOF_TEXT)


def _reason(exc: BaseException, chain: list[BaseException], proxy: str | None) -> str:
    if _is(exc, "ConnectTimeout"):
        return "connect_timeout"
    if _is(exc, "TimeoutException"):
        return "timeout"
    if any(_cert_refused(e) for e in chain):
        return "tls_untrusted"
    if any(_is(e, "ProxyError") for e in chain):
        return "proxy"
    if proxy is not None and _is(exc, "ConnectError"):
        # Through a proxy, the socket is opened to the proxy: its DNS, refusal or reset is the proxy's.
        return "proxy"
    if any(isinstance(e, socket.gaierror) for e in chain):
        return "dns"
    if any(isinstance(e, ConnectionRefusedError) for e in chain):
        return "refused"
    if any(_reset(e) for e in chain):
        return "reset"
    if any(isinstance(e, OSError) and e.errno in _UNREACHABLE for e in chain):
        return "unreachable"
    return "other"


def _words(reason: str, host: str, proxy: str | None, connect_s: float, read_s: float) -> tuple[str, str]:
    """``(what happened, what to do)`` for ``reason``."""
    compare = "thử mạng khác (ví dụ 4G) để so sánh"
    if reason == "dns":
        return (
            f"Không tìm được địa chỉ của {host} (lỗi DNS)",
            "Kiểm tra kết nối mạng; tắt VPN, phần mềm chặn quảng cáo hoặc DNS lọc, hoặc đổi DNS của máy sang "
            "8.8.8.8 hay 1.1.1.1 rồi thử lại",
        )
    if reason == "proxy":
        if proxy and proxy != "system":
            return (
                f"Không đi qua được proxy đặt trong biến môi trường {proxy} để tới {host}",
                f"Bật lại proxy đó, hoặc xoá biến {proxy} (hay thêm {host} vào NO_PROXY), mở lại terminal "
                "hoặc kernel rồi thử lại",
            )
        return (
            f"Không đi qua được proxy trong cài đặt mạng của máy để tới {host}",
            "Mở phần Proxy trong cài đặt mạng (Windows: Cài đặt > Mạng và Internet > Proxy; macOS: Cài đặt "
            "hệ thống > Mạng > Chi tiết > Proxy), tắt proxy không còn dùng rồi thử lại",
        )
    if reason == "refused":
        return (
            f"Kết nối tới {host} bị từ chối, thường do tường lửa hoặc phần mềm diệt virus trên máy chặn",
            f"Cho phép Python ra mạng trong tường lửa và phần mềm diệt virus, thêm {host} vào danh sách "
            f"ngoại lệ; {compare}",
        )
    if reason == "reset":
        return (
            f"Kết nối tới {host} bị cắt giữa chừng, thường do phần mềm diệt virus hoặc mạng nơi làm việc "
            "kiểm tra HTTPS",
            f"Tắt tính năng quét HTTPS của phần mềm diệt virus hoặc thêm {host} vào ngoại lệ; {compare}",
        )
    if reason == "unreachable":
        return (
            f"Máy không có đường mạng tới {host}",
            "Kiểm tra kết nối Internet và VPN rồi thử lại",
        )
    if reason == "connect_timeout":
        return (
            f"Hết {connect_s:g} giây mà chưa mở được kết nối tới {host}",
            "Mạng chậm, tường lửa chặn, hoặc nguồn không trả lời kết nối từ IP này: có nguồn không trả lời "
            "IP nước ngoài, nên VPN, Google Colab, Kaggle hay máy chủ đặt ở nước ngoài có thể gặp lỗi này. "
            "Tắt VPN hoặc chạy trên máy ở Việt Nam rồi thử lại",
        )
    if reason == "timeout":
        return (
            f"{host} không trả lời trong {read_s:g} giây",
            "Nguồn đang chậm: gọi lại sau, hoặc lấy khoảng ngày ngắn hơn mỗi lần",
        )
    if reason == "tls_untrusted":
        return (
            "Máy này không tin chứng chỉ của nguồn dữ liệu. Thường do phần mềm diệt virus hoặc mạng nơi làm "
            "việc đang quét kết nối HTTPS",
            "Tắt tính năng quét HTTPS hoặc thêm máy chủ của nguồn vào danh sách ngoại lệ rồi thử lại",
        )
    return (
        f"Lỗi kết nối tới {host}",
        "Kiểm tra mạng rồi thử lại; nếu vẫn lỗi, gửi kèm phần detail của thông báo này khi báo lỗi",
    )


def explain(
    exc: BaseException,
    url: str,
    *,
    trust_env: bool = True,
    connect_timeout_s: float = 10.0,
    read_timeout_s: float = 30.0,
) -> Diagnosis:
    """Classify a failed request to ``url``.

    Phân loại một yêu cầu tới ``url`` không thành.

    Args:
        exc: The exception httpx raised (``httpx.TransportError`` or a subclass).
        url: The URL requested; only its host is shown.
        trust_env: Whether the client reads proxies from the environment and system settings.
        connect_timeout_s: The client's connect timeout, named in the message.
        read_timeout_s: The client's read timeout, named in the message.

    Returns:
        A :class:`Diagnosis`.
    """
    chain = list(_walk(exc))
    host = urlsplit(url).hostname or "nguồn"
    proxy = proxy_in_use(url) if trust_env else None
    reason = _reason(exc, chain, proxy)
    lead, hint = _words(reason, host, proxy, connect_timeout_s, read_timeout_s)
    detail = _describe(chain[-1]) if chain else None
    return Diagnosis(
        reason=reason,
        message=f"{lead}. {hint}",
        hint=hint,
        detail=detail,
        chain=tuple(_describe(e) for e in chain),
    )
