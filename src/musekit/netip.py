"""musekit — 网络与代理探测。

License: CC BY-NC-SA 4.0 (non-commercial, share-alike); see LICENSE.

为什么要有这个模块：本机常驻 Clash/V2Ray（默认 7890）并开了虚拟网卡(TUN)。
这类环境的坑是：
  * Chrome 走 TUN 时不需要显式代理，加了 `--proxy-server` 也不会坏，但不加更稳；
  * 而 Python 的 urllib 会读取 HTTP_PROXY/HTTPS_PROXY 环境变量，
    去访问 127.0.0.1:<调试端口> 的请求会被丢给代理，导致"本地端口探不到"；
  * IMAP 直连容易被掐，需要一个可回退的 HTTP CONNECT 通道。
"""

from __future__ import annotations

import json
import socket
import urllib.request
from typing import Any

DEFAULT_PROXY_CANDIDATES = ("127.0.0.1:7890", "127.0.0.1:7897", "127.0.0.1:1080")


def _port_open(host: str, port: int, timeout: float = 0.6) -> bool:
    with socket.socket() as sock:
        sock.settimeout(timeout)
        return sock.connect_ex((host, port)) == 0


def detect_proxy(configured: str | None = None) -> str:
    """返回可用的代理地址（host:port）；空字符串表示"不要显式代理"。

    configured 为 None 时自动探测常见端口；为 "" 时表示使用者明确要求不用代理。
    """
    if configured is not None:
        return configured.strip()
    for addr in DEFAULT_PROXY_CANDIDATES:
        host, _, port = addr.partition(":")
        if _port_open(host, int(port)):
            return addr
    return ""


def free_port(start: int = 9400, span: int = 300) -> int:
    """找一个本机空闲端口。别写死端口：本机 9333 被远程桌面软件占着。"""
    for port in range(start, start + span):
        if not _port_open("127.0.0.1", port, timeout=0.2):
            return port
    raise RuntimeError(f"{start}-{start + span} 之间没有空闲端口")


def _opener(proxy: str = "") -> urllib.request.OpenerDirector:
    # 关键：ProxyHandler({}) 能屏蔽环境变量里的代理，保证本地端口探测不被劫持
    if proxy:
        handler = urllib.request.ProxyHandler(
            {"http": f"http://{proxy}", "https": f"http://{proxy}"}
        )
    else:
        handler = urllib.request.ProxyHandler({})
    return urllib.request.build_opener(handler)


def public_ip(proxy: str = "", timeout: int = 20) -> dict[str, Any]:
    """查出口 IP（不抛异常，失败时返回 {'error': ...}）。"""
    try:
        raw = _opener(proxy).open("https://ipinfo.io/json", timeout=timeout).read()
    except Exception as exc:  # noqa: BLE001 - 诊断用，不掩盖细节
        return {"error": f"{type(exc).__name__}: {exc}"}
    try:
        payload = json.loads(raw)
    except ValueError as exc:
        return {"error": f"ipinfo 返回的不是 JSON: {exc}"}
    if not isinstance(payload, dict):
        return {"error": "ipinfo 返回结构异常"}
    return {str(key): value for key, value in payload.items()}


def local_probe(port: int, timeout: float = 1.0) -> bool:
    """探测本地 HTTP 端口是否在监听（绕过环境代理）。"""
    return _port_open("127.0.0.1", port, timeout)
