"""musekit — 收码邮箱（Gmail IMAP + 应用专用密码）。

License: CC BY-NC-SA 4.0 (non-commercial, share-alike); see LICENSE.

这个模块解决四个真实会踩的坑：
 1. `SEARCH` 返回的是**序号**，`UID FETCH` 只认 **UID**；混用会取到完全无关的邮件，
    表现就是"邮件明明到了，脚本却说没收到"。
 2. Gmail 对已 SELECT 的会话不会自动刷新，新邮件要 `NOOP` 或重新 `SELECT` 才可见。
 3. 转发邮件常被改写 `To`，真实收件人留在 `Delivered-To` / `X-Original-To` 里。
 4. 并发跑多个账号时，必须只接受"提交邮箱之后"的新邮件，否则会拿到上一个号的码。
"""

from __future__ import annotations

import contextlib
import imaplib
import re
import socket
import ssl
import time
from collections.abc import Callable
from email import message_from_bytes
from email.header import decode_header, make_header
from email.message import Message
from typing import TypeAlias, cast

from .netip import detect_proxy

HEADER_FIELDS = ("to", "cc", "delivered-to", "x-original-to", "x-forwarded-to", "envelope-to")
CODE_PATTERNS = (
    r"(?:code|验证码|verification|confirmation)[^0-9]{0,24}(\d{4,8})",
    r"\b(\d{6})\b",
    r"\b(\d{4,8})\b",
)
MessageDict: TypeAlias = dict[str, str]


class InboxError(RuntimeError):
    """连不上 / 登录失败时抛出，附带尝试过的通道，方便排障。"""


class _TunnelIMAP(imaplib.IMAP4_SSL):
    """经本机 HTTP 代理（CONNECT 隧道）连 IMAP，用于直连被阻断时。"""

    def __init__(self, host: str, port: int, proxy: str) -> None:
        self._proxy = proxy.split("://", 1)[-1].rstrip("/")
        super().__init__(host, port)

    def _create_socket(self, timeout: float | None = None) -> ssl.SSLSocket:
        host, _, port = self._proxy.partition(":")
        sock = socket.create_connection((host, int(port)), timeout or 25)
        request = (
            f"CONNECT {self.host}:{self.port} HTTP/1.1\r\nHost: {self.host}:{self.port}\r\n\r\n"
        )
        sock.sendall(request.encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = sock.recv(1024)
            if not chunk:
                break
            head += chunk
        status = head.split(b"\r\n", 1)[0]
        if b" 200 " not in status:
            sock.close()
            raise OSError(f"代理 CONNECT 失败: {status[:60]!r}")
        return ssl.create_default_context().wrap_socket(sock, server_hostname=self.host)


def _decode(value: str | None) -> str:
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value)))
    except Exception:  # noqa: BLE001 - 坏编码的邮件不该让整轮失败
        return value


def extract_code(text: str) -> str | None:
    """从正文里挖验证码；先剥 HTML 标签，再按"带 code 字样"优先匹配。"""
    plain = re.sub(r"<[^>]+>", " ", text or "")
    for pattern in CODE_PATTERNS:
        match = re.search(pattern, plain, re.I)
        if match:
            return match.group(1)
    return None


class Inbox:
    """一次会话 = 一条 IMAP 连接；用完调用 close()。"""

    def __init__(
        self,
        user: str,
        password: str,
        *,
        host: str = "imap.gmail.com",
        port: int = 993,
        proxy: str | None = None,
        mailbox: str = "INBOX",
    ) -> None:
        self.user = user
        self.password = password
        self.host = host
        self.port = port
        self.proxy = detect_proxy(proxy) if proxy is not None else detect_proxy()
        self.mailbox = mailbox
        self.conn: imaplib.IMAP4_SSL | None = None
        self._ticks = 0

    # ---- 连接 -------------------------------------------------------------
    def connect(self, attempts: int = 3) -> Inbox:
        """连不上就退避重试：经代理时 SSL 握手偶发中断很常见。"""
        last: Exception | None = None
        for index in range(attempts):
            try:
                return self._connect_once()
            except InboxError as exc:
                last = exc
                if index + 1 < attempts:
                    time.sleep(1.5 * (index + 1))
        raise last if last else InboxError("邮箱连接失败")

    def _connect_once(self) -> Inbox:
        if not self.user or not self.password:
            raise InboxError("缺少邮箱账号或应用专用密码")
        channels: list[str] = []
        if self.proxy:
            channels.append(self.proxy)
        channels.append("")  # 最后再试一次直连
        errors: list[str] = []
        for addr in channels:
            conn: imaplib.IMAP4_SSL | None = None
            try:
                conn = (
                    _TunnelIMAP(self.host, self.port, addr)
                    if addr
                    else imaplib.IMAP4_SSL(self.host, self.port, timeout=25)
                )
                conn.login(self.user, self.password)
                conn.select(self.mailbox, readonly=True)
                self.conn = conn
                return self
            except Exception as exc:  # noqa: BLE001 - 依次尝试，最后统一报错
                errors.append(f"{addr or '直连'}: {type(exc).__name__}: {exc}"[:100])
                if conn is not None:
                    with contextlib.suppress(Exception):
                        conn.logout()
        raise InboxError("邮箱连接失败 -> " + " | ".join(errors))

    def close(self) -> None:
        if self.conn is None:
            return
        with contextlib.suppress(Exception):
            self.conn.logout()
        self.conn = None

    def __enter__(self) -> Inbox:
        return self.connect()

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def _require(self) -> imaplib.IMAP4_SSL:
        if self.conn is None:
            raise InboxError("IMAP 未连接")
        return self.conn

    # ---- 基础操作 ---------------------------------------------------------
    def refresh(self) -> None:
        """让会话看到新邮件：每 5 次重选一次目录，其余用 NOOP。"""
        conn = self.conn
        if conn is None:
            return
        self._ticks += 1
        try:
            if self._ticks % 5 == 0:
                conn.select(self.mailbox, readonly=True)
            else:
                conn.noop()
        except Exception:  # noqa: BLE001 - 刷新失败下一轮会重连
            pass

    def max_uid(self) -> int:
        """当前最大 UID。提交邮箱前记一下，之后只认更大的邮件。"""
        if self.conn is None:
            return 0
        try:
            _, data = self.conn.uid("SEARCH", "ALL")
            uids = cast(bytes, data[0] or b"").split()
            return max((int(u) for u in uids), default=0)
        except Exception:  # noqa: BLE001
            return 0

    def _uid_search(self, *criteria: str) -> list[bytes]:
        # typeshed 把 UID 命令的 charset 参数标成 str，但 imaplib 运行时接受 None
        _, data = self._require().uid("SEARCH", None, *criteria)  # type: ignore[arg-type]
        return cast(bytes, data[0] or b"").split()

    def fetch(self, uid: bytes) -> MessageDict:
        """取一封信，返回正文与收件人相关头（用于精确匹配随机地址）。"""
        # 同上：typeshed 把 UID 的参数标成 str，运行时接受 bytes
        _, data = self._require().uid("FETCH", uid, "(RFC822)")  # type: ignore[arg-type]
        raw = b""
        for part in data or []:
            if isinstance(part, tuple) and len(part) > 1:
                raw = cast(bytes, part[1])
                break
        message = message_from_bytes(raw)
        body = ""
        parts: list[Message] = list(message.walk()) if message.is_multipart() else [message]
        for part in parts:
            if part.get_content_type() not in ("text/plain", "text/html"):
                continue
            payload = part.get_payload(decode=True)
            if not isinstance(payload, bytes):
                continue
            body += payload.decode(part.get_content_charset() or "utf-8", "ignore")
        recipients = " ".join(_decode(message.get(header)) for header in HEADER_FIELDS)
        return {
            "uid": uid.decode(),
            "to": _decode(message.get("To")),
            "recipients": recipients,
            "subject": _decode(message.get("Subject")),
            "date": str(message.get("Date") or ""),
            "body": body,
        }

    # ---- 业务：等某个地址的验证码 -----------------------------------------
    def wait_code(
        self,
        address: str,
        *,
        since_uid: int = 0,
        timeout: int = 180,
        interval: float = 2.5,
        log: Callable[[str], None] = print,
    ) -> str | None:
        """只接受 uid > since_uid 且收件人包含 address 的邮件，返回验证码。"""
        address = address.lower()
        if self.conn is None:
            raise InboxError("IMAP 未连接")
        deadline = time.monotonic() + timeout
        log(f"[mail] 等 {address} 的验证码（≤{timeout}s，只认 uid>{since_uid}）")
        while time.monotonic() < deadline:
            self.refresh()
            try:
                uids = [u for u in self._uid_search("TO", f'"{address}"') if int(u) > since_uid][
                    -6:
                ]
                if not uids and since_uid:
                    uids = [u for u in self._uid_search("ALL") if int(u) > since_uid][-10:]
            except (imaplib.IMAP4.abort, imaplib.IMAP4.error) as exc:
                log(f"[mail] 搜索异常，重连：{type(exc).__name__}: {exc}")
                self.close()
                self.connect()
                continue
            for uid in reversed(uids):
                try:
                    message = self.fetch(uid)
                except Exception:  # noqa: BLE001
                    continue
                if address not in message["recipients"].lower():
                    continue
                code = extract_code(message["body"])
                if code:
                    log(f"[mail] 收到验证码 {code}（{message['subject'][:40]}）")
                    return code
            time.sleep(interval)
        log("[mail] 收码超时")
        return None

    def recent(self, limit: int = 5) -> list[MessageDict]:
        """最近的邮件（排障用：`musekit mail`）。"""
        uids = self._uid_search("ALL")[-limit:]
        return [self.fetch(uid) for uid in reversed(uids)]
