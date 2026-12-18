"""musekit — Vmail（自建收件服务）客户端。

License: CC BY-NC-SA 4.0 (non-commercial, share-share); see LICENSE.

接口只有三个（见 https://mail.rechicy.ccwu.cc/api-docs）：
    POST /api/v1/mailboxes                          新建邮箱
    GET  /api/v1/mailboxes/:id/messages             邮件列表
    GET  /api/v1/mailboxes/:id/messages/:messageId  单封邮件

设计要点：
  * API Key 只从配置/环境变量读，不写进日志、不打印；
  * 轮询按"已知邮件 id 集合"做增量，避免把上一封的验证码当成新的；
  * 网络错误不抛栈，交给上层决定是否重试。
"""

from __future__ import annotations

import json
import secrets
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .mailer import extract_code
from .netip import detect_proxy

DEFAULT_BASE = "https://mail.rechicy.ccwu.cc"
# Cloudflare 会按 UA 拦（Error 1010），默认 urllib UA 一定被拒
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class VmailError(RuntimeError):
    """接口返回错误或网络不可用。"""


@dataclass(slots=True)
class VmailMailbox:
    id: str
    address: str
    expires_at: str = ""


class VmailClient:
    def __init__(
        self, api_key: str, base: str = DEFAULT_BASE, *, proxy: str | None = None, timeout: int = 25
    ) -> None:
        self.api_key = api_key.strip()
        self.base = (base or DEFAULT_BASE).rstrip("/")
        self.proxy = detect_proxy(proxy) if proxy is not None else detect_proxy()
        self.timeout = timeout

    # ---- 底层请求 ---------------------------------------------------------
    def _opener(self) -> urllib.request.OpenerDirector:
        if self.proxy:
            handler = urllib.request.ProxyHandler(
                {"http": f"http://{self.proxy}", "https": f"http://{self.proxy}"}
            )
        else:
            handler = urllib.request.ProxyHandler({})
        return urllib.request.build_opener(handler)

    def _call(
        self, method: str, path: str, payload: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        if not self.api_key:
            raise VmailError("缺少 VMAIL_API_KEY")
        body = json.dumps(payload).encode() if payload is not None else None
        request = urllib.request.Request(
            f"{self.base}{path}",
            data=body,
            method=method,
            headers={
                "X-API-Key": self.api_key,
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": USER_AGENT,
            },
        )
        raw = b""
        last_err: Exception | None = None
        for attempt in range(3):
            try:
                raw = self._opener().open(request, timeout=self.timeout).read()
                last_err = None
                break
            except urllib.error.HTTPError as exc:
                last_err = exc
                if exc.code < 500:
                    break
            except Exception as exc:  # noqa: BLE001 - SSL 抖动重试
                last_err = exc
            time.sleep(1.2 * (attempt + 1))
        if last_err is not None:
            if isinstance(last_err, urllib.error.HTTPError):
                detail = last_err.read().decode("utf-8", "replace")[:200]
                raise VmailError(f"{method} {path} -> HTTP {last_err.code}: {detail}") from last_err
            raise VmailError(
                f"{method} {path} 失败: {type(last_err).__name__}: {last_err}"
            ) from last_err
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise VmailError(f"{method} {path} 返回的不是 JSON") from exc
        if isinstance(data, dict) and data.get("error"):
            raise VmailError(f"{method} {path} 返回错误: {data['error']}")
        return data if isinstance(data, dict) else {"data": data}

    # ---- 业务接口 ---------------------------------------------------------
    def create(
        self,
        *,
        local_part: str = "",
        domain: str = "",
        expires_in: int | None = None,
        attempts: int = 4,
    ) -> VmailMailbox:
        """新建邮箱；名字撞了就换随机前缀重试（服务端会返回 409 CONFLICT）。"""
        last: VmailError | None = None
        for index in range(attempts):
            payload: dict[str, Any] = {}
            # 首轮用调用方给的前缀（若有），失败后换随机前缀，避免地址重复
            candidate = (
                local_part
                if (local_part and index == 0)
                else (f"mk{secrets.token_hex(4)}" if index else local_part)
            )
            if candidate:
                payload["localPart"] = candidate
            if domain:
                payload["domain"] = domain
            if expires_in:
                payload["expiresIn"] = expires_in
            try:
                data = self._call("POST", "/api/v1/mailboxes", payload).get("data") or {}
            except VmailError as exc:
                last = exc
                if "409" in str(exc) or "already exists" in str(exc).lower():
                    continue
                raise
            if not data.get("id") or not data.get("address"):
                raise VmailError(f"新建邮箱返回异常: {str(data)[:160]}")
            return VmailMailbox(
                id=str(data["id"]),
                address=str(data["address"]),
                expires_at=str(data.get("expiresAt", "")),
            )
        raise last or VmailError("新建邮箱失败")

    def list_messages(self, mailbox_id: str, *, limit: int = 20) -> list[dict[str, Any]]:
        query = f"?page=1&limit={max(1, min(limit, 100))}&sort=desc"
        data = self._call("GET", f"/api/v1/mailboxes/{mailbox_id}/messages{query}")
        rows = data.get("data")
        return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []

    def get_message(self, mailbox_id: str, message_id: str) -> dict[str, Any]:
        data = self._call("GET", f"/api/v1/mailboxes/{mailbox_id}/messages/{message_id}")
        body = data.get("data")
        return body if isinstance(body, dict) else {}

    def snapshot(self, mailbox_id: str) -> set[str]:
        """当前已有邮件 id 集合，用作"只看新邮件"的水位。"""
        return {str(row.get("id", "")) for row in self.list_messages(mailbox_id)}

    def wait_for_code(
        self,
        mailbox_id: str,
        *,
        seen: set[str] | None = None,
        timeout: int = 180,
        interval: float = 6.0,
        log: Callable[[str], None] = print,
    ) -> str | None:
        """轮询新邮件并抽出验证码。seen 为提交邮箱前的快照。"""

        seen = set(seen or ())
        deadline = time.monotonic() + timeout
        log(f"[vmail] 等 {mailbox_id[:10]}… 的新邮件（≤{timeout}s，跳过 {len(seen)} 封旧信）")
        while time.monotonic() < deadline:
            try:
                rows = self.list_messages(mailbox_id)
            except VmailError as exc:
                log(f"[vmail] 列表读取失败，继续重试：{exc}"[:140])
                time.sleep(interval)
                continue
            for row in rows:
                message_id = str(row.get("id", ""))
                if not message_id or message_id in seen:
                    continue
                seen.add(message_id)
                try:
                    full = self.get_message(mailbox_id, message_id)
                except VmailError as exc:
                    log(f"[vmail] 取信失败：{exc}"[:120])
                    continue
                text = f"{full.get('subject', '')}\n{full.get('text', '')}\n{full.get('html', '')}"
                code = extract_code(text)
                if code:
                    log(f"[vmail] 收到验证码 {code}（{str(full.get('subject', ''))[:40]}）")
                    return code
            time.sleep(interval)
        log("[vmail] 收码超时")
        return None
