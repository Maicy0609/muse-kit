"""musekit — 收信抽象（IMAP 或自建 Vmail 接口）。

License: CC BY-NC-SA 4.0 (non-commercial, share-alike); see LICENSE.

两条后端提供同一组动作，流程层不关心具体实现：
    address            本账号的收件地址
    connect()/close()  建立与释放
    mark()             记水位（IMAP=最大 UID，Vmail=已知邮件 id 集合）
    wait_code(mark)    等"水位之后"的新邮件并抽验证码

这样 `register --mail vmail` 与老的 IMAP 走同一条注册流程。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Protocol, runtime_checkable

from .config import Settings
from .mailer import Inbox
from .vmail import VmailClient, VmailError, VmailMailbox


@runtime_checkable
class Mailbox(Protocol):
    address: str

    def connect(self) -> None: ...
    def close(self) -> None: ...
    def mark(self) -> Any: ...
    def wait_code(self, mark: Any, *, timeout: int, log: Callable[[str], None]) -> str | None: ...


class ImapMailbox:
    """Gmail/自建 IMAP：随机地址由本地生成，靠域名转发过来。"""

    def __init__(self, settings: Settings, address: str, log: Callable[[str], None]) -> None:
        self.address = address
        self._log = log
        self._inbox = Inbox(
            settings.gmail_user,
            settings.gmail_password,
            host=settings.imap_host,
            port=settings.imap_port,
            proxy=settings.local_proxy,
        )

    def connect(self) -> None:
        self._inbox.connect()

    def close(self) -> None:
        self._inbox.close()

    def mark(self) -> int:
        return self._inbox.max_uid()

    def wait_code(self, mark: Any, *, timeout: int, log: Callable[[str], None]) -> str | None:
        return self._inbox.wait_code(
            self.address, since_uid=int(mark or 0), timeout=timeout, log=log
        )


class VmailBox:
    """自建 Vmail：邮箱由服务端分配，轮询接口取码。"""

    def __init__(self, client: VmailClient, box: VmailMailbox, log: Callable[[str], None]) -> None:
        self._client = client
        self._box = box
        self.address = box.address
        self._log = log

    def connect(self) -> None:
        # 接口无状态，创建时已确认可用
        self._log(f"[vmail] 使用邮箱 {self.address}（id={self._box.id[:10]}…）")

    def close(self) -> None:
        return None

    def mark(self) -> set[str]:
        return self._client.snapshot(self._box.id)

    def wait_code(self, mark: Any, *, timeout: int, log: Callable[[str], None]) -> str | None:
        seen = mark if isinstance(mark, set) else set()
        return self._client.wait_for_code(self._box.id, seen=seen, timeout=timeout, log=log)


def build_mailbox(
    settings: Settings,
    *,
    address: str = "",
    mailbox_id: str = "",
    log: Callable[[str], None] = print,
) -> tuple[Mailbox, dict[str, Any]]:
    """按配置造一个收信后端；返回 (mailbox, 附加元信息)。"""
    provider = settings.mail_provider
    if provider != "vmail":
        target = address or settings.random_address()
        return ImapMailbox(settings, target, log), {"mail_provider": "imap"}

    client = VmailClient(
        settings.vmail_api_key,
        settings.vmail_base,
        proxy=settings.local_proxy,
    )
    if address and not mailbox_id:
        raise VmailError(f"Vmail 无法为 {address} 收码：缺少 mailbox_id（只有本工具建的号才有）")
    if mailbox_id:
        if not address:
            raise VmailError("给了 mailbox_id 但没有地址，无法复用 Vmail 邮箱")
        box = VmailMailbox(id=mailbox_id, address=address)
        return VmailBox(client, box, log), {"mail_provider": "vmail", "mailbox_id": mailbox_id}
    box = client.create(domain=_pick_domain(settings), local_part=settings.vmail_local_part)
    return VmailBox(client, box, log), {
        "mail_provider": "vmail",
        "mailbox_id": box.id,
        "expires": box.expires_at,
    }


def _pick_domain(settings: Settings) -> str:
    """从 VMAIL_DOMAINS 里随机挑一个域名（避免长期只用同一个域名被风控）。"""
    import random  # noqa: PLC0415

    domains = [d for d in settings.vmail_domains if d] or (
        [settings.vmail_domain] if settings.vmail_domain else []
    )
    return random.choice(domains) if domains else ""
