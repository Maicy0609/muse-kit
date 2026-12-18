"""musekit — 比特浏览器（BitBrowser）本地 API 客户端。

License: CC BY-NC-SA 4.0 (non-commercial, share-alike); see LICENSE.

本地 API 默认 http://127.0.0.1:54345（客户端设置里要打开"本地 API"，无需 key）。
用到的端点：
    /browser/list      列 profile
    /browser/update    新建/更新 profile（带上指纹配置）
    /browser/open      打开 profile -> 返回 ws（CDP 地址）
    /browser/close     关闭窗口
    /browser/delete    删除 profile（释放免费额度）

指纹要点（沿用旧版实测能过的参数）：
    ostype=PC / os=Win32 / timeZone + languages 跟随目标地区 /
    randomFingerprint=True / webRTC=disabled /
    启动前清 cookies、缓存、历史。
"""

from __future__ import annotations

import contextlib
import json
import time
import urllib.request
from dataclasses import dataclass
from typing import Any

API = "http://127.0.0.1:54345"

# 目标地区 -> (时区, 语言)
REGION_GEO: dict[str, tuple[str, str]] = {
    "hk": ("Asia/Hong_Kong", "zh-HK"),
    "jp": ("Asia/Tokyo", "ja-JP"),
    "tw": ("Asia/Taipei", "zh-TW"),
    "sg": ("Asia/Singapore", "en-SG"),
    "kr": ("Asia/Seoul", "ko-KR"),
    "us": ("America/New_York", "en-US"),
    "gb": ("Europe/London", "en-GB"),
    "uk": ("Europe/London", "en-GB"),
    "de": ("Europe/Berlin", "de-DE"),
    "mo": ("Asia/Macau", "zh-MO"),
}


class BitBrowserError(RuntimeError):
    """API 不可用、profile 创建/打开失败。"""


@dataclass(slots=True)
class BrowserInfo:
    id: str
    name: str
    ws: str


def _post(path: str, payload: dict[str, Any]) -> dict[str, Any]:
    # 绕过系统代理：本地 API 绝不能被丢给 Clash
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(
        API + path,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        raw = opener.open(request, timeout=60).read()
    except Exception as exc:
        raise BitBrowserError(f"{path} 失败: {type(exc).__name__}: {exc}") from exc
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise BitBrowserError(f"{path} 返回的不是 JSON") from exc
    if not isinstance(data, dict) or not data.get("success"):
        raise BitBrowserError(f"{path} 返回失败: {str(data)[:160]}")
    return data


def api_alive() -> bool:
    try:
        _post("/browser/list", {"page": 0, "pageSize": 1})
        return True
    except BitBrowserError:
        return False


def list_profiles() -> list[dict[str, Any]]:
    data = _post("/browser/list", {"page": 0, "pageSize": 100})
    rows = (data.get("data") or {}).get("list") or []
    return [row for row in rows if isinstance(row, dict)]


def _fingerprint(country: str) -> dict[str, Any]:
    timezone, locale = REGION_GEO.get(country.strip().lower(), ("Asia/Hong_Kong", "zh-HK"))
    return {
        "coreVersion": "124",
        "ostype": "PC",
        "os": "Win32",
        "isIpCreateTimeZone": False,
        "timeZone": timezone,
        "isIpCreateLanguage": False,
        "languages": locale,
        "isIpCreateDisplayLanguage": False,
        "displayLanguages": locale,
        "isIpCreatePosition": False,
        "webRTC": "disabled",
        "randomFingerprint": True,
        "clearCookiesBeforeLaunch": True,
        "clearCacheFilesBeforeLaunch": True,
        "clearHistoriesBeforeLaunch": True,
    }


def ensure_profile(name: str, country: str = "hk") -> str:
    """同名 profile 存在则复用（会话也在里面），否则新建；返回 profile id。"""
    for row in list_profiles():
        if str(row.get("name", "")) == name:
            return str(row["id"])
    data = _post(
        "/browser/update",
        {
            "name": name,
            "proxyMethod": 2,
            "proxyType": "noproxy",
            "browserFingerPrint": _fingerprint(country),
        },
    )
    pid = str((data.get("data") or {}).get("id") or "")
    if not pid:
        raise BitBrowserError(f"新建 profile 未返回 id: {str(data)[:160]}")
    return pid


def open_profile(pid: str, *, region: str = "") -> BrowserInfo:
    """打开 profile 并返回 CDP ws；region 非空时顺便校正时区/语言。"""
    if region:
        with contextlib.suppress(BitBrowserError):
            _post(
                "/browser/update",
                {"id": pid, "browserFingerPrint": _fingerprint(region)},
            )
    data = _post("/browser/open", {"id": pid})
    ws = str((data.get("data") or {}).get("ws") or "")
    if not ws:
        raise BitBrowserError(f"打开 profile 未返回 ws: {str(data)[:160]}")
    name = str((data.get("data") or {}).get("name") or pid)
    return BrowserInfo(id=pid, name=name, ws=ws)


def close_profile(pid: str) -> None:
    with contextlib.suppress(BitBrowserError):
        _post("/browser/close", {"id": pid})


def delete_profile(pid: str) -> None:
    close_profile(pid)
    with contextlib.suppress(BitBrowserError):
        _post("/browser/delete", {"id": pid})


def wait_ready(pid: str, timeout: float = 20.0) -> None:
    """打开后稍等页面就绪（API 本身会阻塞到窗口起来）。"""
    time.sleep(min(timeout, 2.0))
