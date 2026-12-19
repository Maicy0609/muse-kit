"""musekit — 命令行入口。

License: CC BY-NC-SA 4.0 (non-commercial, share-alike); see LICENSE.

子命令：
    musekit register            注册 / 激活账号（--mode 三种模式）
    musekit verify  --email X   只复核某个账号现在能不能用（不注册、不发新码）
    musekit forget  --email X   删除账号记录与浏览器 profile
    musekit open    --email X   打开带登录态的浏览器窗口
    musekit mail                看收件箱 / 等某地址的验证码
    musekit clean               清理比特浏览器里不再需要的窗口
    musekit doctor              环境自检（代理、出口 IP、邮箱、指纹模块）

register 的三种模式：
    --mode register   只注册：填邮箱→收码→资料页提交完就停，不追求进聊天页
    --mode activate   只激活：已有邮箱 OTP 登录→同意→进聊天页（需 --email）
    --mode full       注册并激活：注册成功后再切地区登录验证（默认）

风控保护：
    * 连续 --stop-after 轮不是 usable 就自动停（默认 2）；
    * 存在 data/STOP 文件时立刻退出（随时可按的急停开关）；
    * 每轮之间 --delay 秒间隔（默认 20），不要连点。
"""

from __future__ import annotations

import argparse
import contextlib
import pathlib
import sys
import time
from typing import Any

from playwright.sync_api import sync_playwright

from . import pageops as ops
from . import store
from .browser import delete_profile_files, ensure_fp_profile, open_session
from .config import DATA_DIR, LOG_DIR, PROJECT_ROOT, Settings, ensure_dirs
from .flow import MUSE_URL, MuseFlow, Outcome, proxy_url, verify_existing
from .mailbox import build_mailbox
from .mailer import Inbox, extract_code
from .netip import detect_proxy, public_ip

# 结果状态 → 落盘文件
BUCKET_BY_STATE = {
    "usable": "accounts",
    "waitlist": "waitlist",
    "created": "registered",
}


class RunLog:
    """同时写控制台和 logs/<时间>_<模式>.log。"""

    def __init__(self, mode: str) -> None:
        ensure_dirs()
        self.path = LOG_DIR / f"{time.strftime('%Y%m%d_%H%M%S')}_{mode}.log"
        self._handle = self.path.open("a", encoding="utf-8")

    def __call__(self, message: str) -> None:
        line = f"{time.strftime('%H:%M:%S')} {message}"
        print(line, flush=True)
        self._handle.write(line + "\n")
        self._handle.flush()

    def close(self) -> None:
        self._handle.close()


def _stop_file() -> pathlib.Path:
    return DATA_DIR / "STOP"


def _new_profile_name(prefix: str = "muse") -> str:
    return f"{prefix}-{time.strftime('%m%d%H%M%S')}-{int(time.time() * 1000) % 1000:03d}"


def _describe(
    outcome: Outcome,
    log: RunLog,
    email: str,
    profile: str,
    mailbox_meta: dict[str, Any] | None = None,
) -> str:
    bucket = BUCKET_BY_STATE.get(outcome.state)
    if bucket:
        path, count, created = store.save_record(
            bucket,
            {
                "email": email,
                "status": outcome.state,
                "profile": profile,
                "detail": outcome.detail[:160],
                "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                **(mailbox_meta or {}),
            },
        )
        action = "新增" if created else "更新"
        log(f"[store] {action} {path.name}（{count} 条）")
    else:
        store.log_failure("flow", outcome.state, email=email, detail=outcome.detail)
        log(f"[store] 记为失败（{outcome.state}），见 data/failures.jsonl")
    return outcome.state


# ---- register / activate / full -------------------------------------------
def _prepare_mailbox(
    settings: Settings, email: str, log: RunLog
) -> tuple[Any, dict[str, Any], str]:
    """准备收信邮箱，返回 (mailbox, meta, 实际地址)。email 为空则新建一个。"""
    if settings.mail_provider == "vmail":
        record = store.find_record(email) if email else None
        mailbox, meta = build_mailbox(
            settings,
            address=email,
            mailbox_id=str((record or {}).get("mailbox_id", "")),
            log=log,
        )
        # 新建邮箱立即落盘：即使后面注册失败/风控，也能靠这个 id 单独 activate
        if meta.get("mailbox_id"):
            store.save_record(
                "mailboxes",
                {
                    "email": mailbox.address,
                    "mailbox_id": meta["mailbox_id"],
                    "expires": meta.get("expires", ""),
                    "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                },
            )
        return mailbox, meta, mailbox.address
    address = email or settings.random_address()
    mailbox, meta = build_mailbox(settings, address=address, log=log)
    return mailbox, meta, address


def _run_one(
    pw: Any,
    settings: Settings,
    args: argparse.Namespace,
    log: RunLog,
    *,
    mode: str,
    email: str,
    profile: str,
    region: str,
    via: str,
    alt_via: str = "",
    mailbox: Any,
    mailbox_meta: dict[str, Any],
) -> Outcome:
    """开一个浏览器会话，跑一次流程（register / activate / full）。"""
    session = open_session(pw, profile, settings, headless=args.headless, region=region)
    flow = MuseFlow(
        settings,
        email=email,
        login=(mode == "activate"),
        log=log,
        code_timeout=args.code_timeout,
        via=via,
        alt_via=alt_via,
        mailbox=mailbox,
        mailbox_meta=mailbox_meta,
        proxy_site=args.proxy_site,
    )
    log(
        f"[session] profile={session.profile} 指纹={session.fingerprinted} "
        f"region={region or '默认'} via={via or '直连'}"
    )
    outcome = Outcome(state="failed", email=email, detail="未开始")
    try:
        try:
            outcome = flow.run(session.page, mode=mode)
        except Exception as exc:  # noqa: BLE001 - 浏览器被手动关闭/崩溃时不要抛栈
            log(f"[session] 浏览器异常：{type(exc).__name__}: {exc}"[:160])
            outcome = Outcome(state="failed", email=email, detail=str(exc)[:200])
    finally:
        if not args.keep:
            session.close()
            pid = str(session.meta.get("bitbrowser_id") or "")
            if pid and outcome.state != "usable":
                from . import bitbrowser  # noqa: PLC0415

                bitbrowser.delete_profile(pid)
                log(f"[session] 已清理比特浏览器窗口 profile={session.profile}")
    outcome.profile = session.profile
    return outcome


def _apply_browser_choice(args: argparse.Namespace, settings: Settings) -> None:
    if getattr(args, "browser", "") == "bitbrowser":
        settings.browser_backend = "bitbrowser"


def _ip_region(settings: Settings) -> str:
    """当前出口 IP 的国家代码（小写），拿不到就返回空串。"""
    info = public_ip(detect_proxy(settings.local_proxy))
    country = str(info.get("country") or "").strip().lower()
    return country if len(country) == 2 else ""


def cmd_register(args: argparse.Namespace) -> int:
    settings = Settings.from_env()
    settings.ensure_mail()
    _apply_browser_choice(args, settings)
    mode = args.mode
    if args.login and mode == "full":
        mode = "activate"
    log = RunLog(mode)
    net = public_ip(detect_proxy(settings.local_proxy))
    log(f"[net] 本机出口: {net.get('ip')} {net.get('city')} {net.get('country')}")
    ip_region = _ip_region(settings)
    reg_via = args.shifter or ""
    act_via = args.activate_shifter or ""
    reg_region = reg_via or ip_region
    act_region = act_via or ip_region
    log(
        f"[mode] {mode} | 注册地区={reg_via or '直连(' + (ip_region or '?') + ')'} | "
        f"激活地区={act_via or '直连'} | 代理站点={args.proxy_site}"
    )

    bad_streak = 0
    results: list[str] = []
    email_arg = args.email or args.login
    try:
        with sync_playwright() as pw:
            for round_index in range(1, args.rounds + 1):
                if _stop_file().exists():
                    log("[stop] 发现 data/STOP，立刻退出")
                    break
                if mode == "activate" and not email_arg:
                    log("[error] activate 模式必须给 --email")
                    break
                try:
                    mailbox, mailbox_meta, email = _prepare_mailbox(settings, email_arg, log)
                except Exception as exc:  # noqa: BLE001
                    log(f"[mail] 邮箱准备失败：{exc}")
                    store.log_failure("mail", "prepare", email=email_arg, detail=str(exc))
                    break
                record = store.find_record(email) or {}
                profile = (
                    args.profile
                    or str(record.get("profile") or "")
                    or (
                        f"login-{email.split('@')[0]}"
                        if mode == "activate"
                        else _new_profile_name()
                    )
                )
                log(f"===== 第 {round_index}/{args.rounds} 轮 | 模式={mode} | {email} =====")

                outcome = _run_one(
                    pw,
                    settings,
                    args,
                    log,
                    mode=mode,
                    email=email,
                    profile=profile,
                    region=act_region if mode == "activate" else reg_region,
                    via=act_via if mode == "activate" else reg_via,
                    alt_via=act_via,
                    mailbox=mailbox,
                    mailbox_meta=mailbox_meta,
                )
                state = _describe(outcome, log, email, outcome.profile, mailbox_meta)

                if mode == "full" and state not in ("usable", "risk", "kyc"):
                    log(f"[full] 注册阶段={state}，切到地区 {act_via or '直连'} 激活")
                    outcome = _run_one(
                        pw,
                        settings,
                        args,
                        log,
                        mode="activate",
                        email=email,
                        profile=outcome.profile or profile,
                        region=act_region,
                        via=act_via,
                        alt_via=act_via,
                        mailbox=mailbox,
                        mailbox_meta=mailbox_meta,
                    )
                    state = _describe(outcome, log, email, outcome.profile, mailbox_meta)

                results.append(state)
                log(f"[round {round_index}] {state} | {outcome.detail[:80]}")

                good = state in ("created", "usable") if mode == "register" else state == "usable"
                bad_streak = 0 if good else bad_streak + 1
                if bad_streak >= args.stop_after:
                    log(f"[stop] 连续 {bad_streak} 轮未成功，熔断退出（先别硬刚风控）")
                    break
                if round_index < args.rounds:
                    log(f"[wait] {args.delay}s 后再来一轮")
                    time.sleep(args.delay)
    finally:
        log.close()
    if mode == "register":
        return 0 if any(s in ("created", "usable") for s in results) else 1
    return 0 if "usable" in results else 1


# ---- verify ---------------------------------------------------------------
def cmd_verify(args: argparse.Namespace) -> int:
    settings = Settings.from_env()
    log = RunLog("verify")
    record = store.find_record(args.email) or {}
    profile = args.profile or record.get("profile") or f"login-{args.email.split('@')[0]}"
    try:
        with sync_playwright() as pw:
            session = open_session(
                pw,
                str(profile),
                settings,
                headless=args.headless,
                region=getattr(args, "shifter", "") or _ip_region(settings),
            )
            try:
                outcome = verify_existing(
                    session.page,
                    log=log,
                    via=getattr(args, "shifter", "") or "",
                    site=getattr(args, "proxy_site", "shifter"),
                )
            finally:
                if not args.keep:
                    session.close()
        outcome.email = args.email
        store.save_record(
            "verify",
            {
                "email": args.email,
                "state": outcome.state,
                "profile": session.profile,
                "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            },
        )
        log(f"[verify] {outcome.state} | {outcome.detail[:100]}")
        return 0 if outcome.state == "usable" else 1
    finally:
        log.close()


# ---- forget ---------------------------------------------------------------
def cmd_forget(args: argparse.Namespace) -> int:
    """把一个账号从库里删干净：记录 + profile 文件（浏览器数据）。"""
    settings = Settings.from_env()
    log = RunLog("forget")
    record = store.find_record(args.email) or {}
    profile = (
        args.profile or str(record.get("profile") or "") or f"login-{args.email.split('@')[0]}"
    )
    try:
        removed = store.forget_email(args.email)
        log("[forget] 记录删除: " + ", ".join(f"{k}={v}" for k, v in removed.items()))
        if not args.keep_files:
            for path in delete_profile_files(settings.fp_src, profile):
                log(f"[forget] 已删除 {path}")
        else:
            log(f"[forget] 保留 profile 文件: {profile}")
        return 0
    finally:
        log.close()


# ---- clean ----------------------------------------------------------------
def cmd_clean(args: argparse.Namespace) -> int:
    """清理比特浏览器里不再需要的窗口（释放额度）。"""
    log = RunLog("clean")
    try:
        from . import bitbrowser  # noqa: PLC0415

        active: set[str] = set()
        for bucket in ("accounts", "registered", "waitlist"):
            for row in store.load_records(bucket):
                name = str(row.get("profile") or "")
                if name:
                    active.add(name)
        rows = bitbrowser.list_profiles()
        removed = 0
        for row in rows:
            name = str(row.get("name") or "")
            if not name.startswith(("muse-", "login-", "probe-", "verify-")):
                continue
            if name in active and not args.all:
                log(f"[clean] 保留（账号还在）{name}")
                continue
            bitbrowser.delete_profile(str(row.get("id") or ""))
            log(f"[clean] 已删除 {name}")
            removed += 1
        log(f"[clean] 删除 {removed} 个，剩余 {len(bitbrowser.list_profiles())}")
        return 0
    finally:
        log.close()


# ---- open -----------------------------------------------------------------
def cmd_open(args: argparse.Namespace) -> int:
    """开一个带登录态的浏览器窗口，什么都不改。

    优先级：--data-dir > --profile > 记录里的 profile > login-<邮箱前缀>。
    未登录时可加 --login 走一次 OTP；成功后窗口一直留着，关窗口或 Ctrl+C 结束。
    """
    settings = Settings.from_env()
    log = RunLog("open")
    _apply_browser_choice(args, settings)
    record = store.find_record(args.email) or {}
    profile = (
        args.profile or str(record.get("profile") or "") or f"login-{args.email.split('@')[0]}"
    )
    data_dir = pathlib.Path(args.data_dir).expanduser() if args.data_dir else None
    via = getattr(args, "shifter", "") or ""
    log(
        f"[open] email={args.email} profile={profile}"
        + (f" data_dir={data_dir}" if data_dir else "")
    )

    with sync_playwright() as pw:
        session = open_session(
            pw,
            profile,
            settings,
            headless=args.headless,
            data_dir=data_dir,
            region=getattr(args, "shifter", "") or _ip_region(settings),
        )
        page = session.page
        try:
            entry = (
                proxy_url(MUSE_URL, via, getattr(args, "proxy_site", "shifter"))
                if via
                else MUSE_URL
            )
            log(f"[open] 打开 {entry[:100]}" + (f"（网页代理出口 {via}）" if via else ""))
            flow = MuseFlow(
                settings,
                email=args.email,
                login=False,
                log=log,
                via=via,
                proxy_site=getattr(args, "proxy_site", "shifter"),
            )
            page.goto(entry, wait_until="domcontentloaded", timeout=90_000)
            page.wait_for_timeout(3000)
            # 网页代理会先弹 Cap 验证，这里复用注册流程里的"等表单"逻辑
            flow.open_target(page)
            scope = ops.current_scope(page)
            text = ops.text_of(scope)
            if ops.WAITLIST_RE.search(text):
                log("[open] 这个号在候补名单里")
            elif ops.has_any(scope, ops.COMPOSER):
                log("[open] 已登录，可以开始用")
            elif ops.has_any(scope, ops.EMAIL_INPUTS):
                log("[open] 当前 profile 没有登录态")
                if args.login:
                    log("[open] --login：走一次 OTP 登录")
                    login_flow = MuseFlow(settings, email=args.email, login=True, log=log, via=via)
                    try:
                        outcome = login_flow.run(page, navigate=False)
                    except Exception as exc:  # noqa: BLE001 - 渲染进程崩溃不该抛栈
                        log(f"[open] 页面异常：{type(exc).__name__}: {exc}"[:140])
                        outcome = Outcome(state="crashed", email=args.email, detail=str(exc)[:200])
                    log(f"[open] 登录结果: {outcome.state} | {outcome.detail[:80]}")
            shot = ops.screenshot(page, "open")
            if shot:
                log(f"[open] 截图 {shot}")

            if args.hold:
                log(f"[open] 窗口保持 {args.hold}s")
                page.wait_for_timeout(args.hold * 1000)
            else:
                log("[open] 窗口已打开，关闭窗口或按 Ctrl+C 结束")
                with contextlib.suppress(Exception):
                    session.ctx.wait_for_event("close", timeout=0)
        except KeyboardInterrupt:
            log("[open] 收到 Ctrl+C，退出")
        finally:
            if not args.keep:
                session.close()
    log("[open] 已关闭")
    return 0


# ---- mail -----------------------------------------------------------------
def cmd_mail(args: argparse.Namespace) -> int:
    settings = Settings.from_env()
    settings.ensure_mail()
    log = RunLog("mail")
    try:
        with Inbox(
            settings.gmail_user,
            settings.gmail_password,
            host=settings.imap_host,
            port=settings.imap_port,
            proxy=settings.local_proxy,
        ) as inbox:
            if args.wait:
                code = inbox.wait_code(args.wait, timeout=args.timeout, log=log)
                log(f"[mail] 结果: {code or '无'}")
                return 0 if code else 4
            for message in inbox.recent(args.limit):
                log(f"--- uid={message['uid']} {message['date']}")
                log(f"    To  : {message['to'][:80]}")
                log(f"    Subj: {message['subject'][:80]}")
                code = extract_code(message["body"])
                if code:
                    log(f"    Code: {code}")
        return 0
    finally:
        log.close()


# ---- doctor ---------------------------------------------------------------
def cmd_doctor(args: argparse.Namespace) -> int:
    settings = Settings.from_env()
    log = RunLog("doctor")
    try:
        log(f"[cfg] 项目目录: {PROJECT_ROOT}")
        proxy = detect_proxy(settings.local_proxy)
        log(f"[net] 本机代理: {proxy or '未探测到（走 TUN / 直连）'}")
        info = public_ip(proxy)
        log(
            f"[net] 出口: {info.get('ip')} {info.get('city')} {info.get('country')} "
            f"{info.get('org', '')}"
        )
        log(
            f"[cfg] 收信后端: {settings.mail_provider} | "
            f"收信邮箱: {settings.gmail_user or '(未配置)'} | "
            f"IMAP: {settings.imap_host}:{settings.imap_port} | "
            f"转发域名: {settings.mail_domain or '(未配置)'}"
        )
        if settings.gmail_user and settings.gmail_password:
            try:
                with Inbox(
                    settings.gmail_user,
                    settings.gmail_password,
                    host=settings.imap_host,
                    port=settings.imap_port,
                    proxy=settings.local_proxy,
                ) as inbox:
                    recent = inbox.recent(1)
                    latest = recent[0]["subject"][:50] if recent else "空"
                    log(f"[mail] 连接成功，最新一封: {latest}")
            except Exception as exc:  # noqa: BLE001
                log(f"[mail] 连接失败: {exc}")
        profile = ensure_fp_profile(settings.fp_src, args.profile)
        if profile is None:
            log("[fp] 指纹模块: 不可用（将使用普通配置目录）")
        else:
            log(
                f"[fp] 指纹模块: 可用（profile {profile['name']}，"
                f"{profile['browser']['locale']} / {profile['browser']['timezone_id']}）"
            )
        log(f"[cfg] data/STOP 存在: {_stop_file().exists()}")
        return 0
    finally:
        log.close()


# ---- argparse -------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="musekit", description="Muse 账号工作流助手")
    sub = parser.add_subparsers(dest="command", required=True)

    reg = sub.add_parser("register", help="注册/激活账号（--mode 三种模式）")
    reg.add_argument("--rounds", type=int, default=1, help="轮次（默认 1）")
    reg.add_argument(
        "--mode",
        default="full",
        choices=["register", "activate", "full"],
        help="register=只注册；activate=只激活已有号；full=注册并激活（默认）",
    )
    reg.add_argument("--email", default="", help="activate 模式必填：要激活的邮箱")
    reg.add_argument(
        "--activate-shifter",
        nargs="?",
        const="jp",
        default="jp",
        help="full/activate 时激活用的网页代理地区（默认 jp；传空串 = 直连）",
    )
    reg.add_argument("--login", default="", help="兼容旧参数：等同于 --mode activate --email X")
    reg.add_argument("--profile", default="", help="指定 profile 名（默认自动生成）")
    reg.add_argument("--keep", action="store_true", help="跑完不关浏览器")
    reg.add_argument("--headless", action="store_true")
    reg.add_argument("--code-timeout", type=int, default=180)
    reg.add_argument("--delay", type=int, default=20, help="两轮之间的间隔秒数")
    reg.add_argument("--stop-after", type=int, default=2, help="连续多少轮不成功就熔断（默认 2）")
    reg.add_argument(
        "--shifter",
        nargs="?",
        const="us",
        default="",
        help="经网页代理（注册/激活用），值为出口国家（默认 us）",
    )
    reg.add_argument(
        "--proxy-site",
        default="shifter",
        choices=["shifter", "ipinfo"],
        help="网页代理站点：shifter（默认）或 ipinfo（ip-info.com）",
    )
    reg.add_argument(
        "--browser",
        default="",
        choices=["", "fp", "bitbrowser"],
        help="浏览器后端：fp（默认，tiny-py-fpbroser 指纹目录）或 bitbrowser（比特浏览器）",
    )
    reg.set_defaults(func=cmd_register)

    ver = sub.add_parser("verify", help="复核已有账号现在是否可用（不注册）")
    ver.add_argument("--email", required=True)
    ver.add_argument("--profile", default="")
    ver.add_argument("--keep", action="store_true")
    ver.add_argument("--headless", action="store_true")
    ver.add_argument(
        "--shifter",
        nargs="?",
        const="us",
        default="",
        help="经网页代理复核，值为出口国家（默认 us）",
    )
    ver.add_argument("--proxy-site", default="shifter", choices=["shifter", "ipinfo"])
    ver.set_defaults(func=cmd_verify)

    fg = sub.add_parser("forget", help="删除某个账号的记录与浏览器 profile")
    fg.add_argument("--email", required=True)
    fg.add_argument("--profile", default="", help="指定 profile 名")
    fg.add_argument("--keep-files", action="store_true", help="只删记录，保留 profile 文件")
    fg.set_defaults(func=cmd_forget)

    op = sub.add_parser("open", help="打开一个带登录态的浏览器窗口（不注册）")
    op.add_argument("--email", required=True, help="要打开哪个账号")
    op.add_argument("--profile", default="", help="指定 profile 名")
    op.add_argument("--data-dir", default="", help="直接指定 Chrome 用户数据目录")
    op.add_argument("--login", action="store_true", help="未登录时先走一次 OTP 登录")
    op.add_argument(
        "--shifter",
        nargs="?",
        const="us",
        default="",
        help="经网页代理打开，值为出口国家（默认 us）",
    )
    op.add_argument("--proxy-site", default="shifter", choices=["shifter", "ipinfo"])
    op.add_argument("--browser", default="", choices=["", "fp", "bitbrowser"])
    op.add_argument("--hold", type=int, default=0, help="保持多少秒（0=一直开着）")
    op.add_argument("--headless", action="store_true")
    op.add_argument("--keep", action="store_true")
    op.set_defaults(func=cmd_open)

    mail = sub.add_parser("mail", help="看收件箱 / 等验证码")
    mail.add_argument("--limit", type=int, default=5)
    mail.add_argument("--wait", default="", help="等这个地址的验证码")
    mail.add_argument("--timeout", type=int, default=120)
    mail.set_defaults(func=cmd_mail)

    cl = sub.add_parser("clean", help="清理比特浏览器里不再需要的窗口")
    cl.add_argument("--all", action="store_true", help="连账号记录引用的窗口也删")
    cl.set_defaults(func=cmd_clean)

    doc = sub.add_parser("doctor", help="环境自检")
    doc.add_argument("--profile", default="doctor-probe")
    doc.set_defaults(func=cmd_doctor)
    return parser


def main(argv: list[str] | None = None) -> int:
    args: argparse.Namespace = build_parser().parse_args(argv)
    handler: Any = args.func
    return int(handler(args))


if __name__ == "__main__":
    sys.exit(main())
