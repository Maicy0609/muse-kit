#!/usr/bin/env python3
"""muse_manager.py — Muse 账户管理器（交互式 CLI）。

列出 data/accounts.json 里的账号，输入编号一键打开对应指纹浏览器窗口：
    python muse_manager.py          # 交互菜单
    python muse_manager.py 2        # 直接启动第 2 个账号

账号的登录态来自各自指纹 profile（E:\\0\\tiny-py-fpbroser）或 data_dir（如 .pw-direct）。
"""

from __future__ import annotations

import contextlib
import json
import pathlib
import sys
import time
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))

from playwright.sync_api import sync_playwright  # noqa: E402

from musekit import pageops as ops  # noqa: E402
from musekit import store  # noqa: E402
from musekit.browser import open_session  # noqa: E402
from musekit.config import Settings  # noqa: E402
from musekit.flow import MUSE_URL, MuseFlow  # noqa: E402
from musekit.netip import detect_proxy, public_ip  # noqa: E402


def _ip_region(settings: Settings) -> str:
    """当前出口 IP 的国家代码（小写）；拿不到时退回 us。"""
    info = public_ip(detect_proxy(settings.local_proxy))
    country = str(info.get("country") or "").strip().lower()
    return country if len(country) == 2 else "us"


def _launch_desc(record: dict[str, Any]) -> str:
    if record.get("data_dir"):
        return f"data-dir: {record['data_dir']}"
    email = str(record.get("email") or "")
    profile = record.get("profile") or f"login-{email.split('@', maxsplit=1)[0]}"
    return f"profile: {profile}"


def _wait_state(page: Any, timeout: float = 45.0) -> str:
    """等页面稳定，返回 logged_in / login / waitlist / kyc / unknown。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        scope = ops.current_scope(page)
        text = ops.text_of(scope)
        if ops.has_any(scope, ops.COMPOSER):
            return "logged_in"
        if ops.KYC_RE.search(text):
            return "kyc"
        if ops.WAITLIST_RE.search(text):
            return "waitlist"
        if ops.has_any(scope, ops.EMAIL_INPUTS):
            return "login"
        page.wait_for_timeout(1500)
    return "unknown"


def launch(record: dict[str, Any], *, otp: bool = False) -> None:
    """启动某个账号的浏览器窗口，开着直到用户关闭。"""
    settings = Settings.from_env()
    email = str(record.get("email") or "")
    profile = str(record.get("profile") or f"login-{email.split('@', maxsplit=1)[0]}")
    data_dir = ROOT / str(record["data_dir"]) if record.get("data_dir") else None
    region = _ip_region(settings)
    print(f"[launch] {email} | {profile} | region={region}", flush=True)
    with sync_playwright() as pw:
        session = open_session(
            pw, profile, settings, headless=False, data_dir=data_dir, region=region
        )
        page = session.page
        try:
            page.goto(MUSE_URL, wait_until="domcontentloaded", timeout=90_000)
            page.wait_for_timeout(3000)
            state = _wait_state(page)
            print(f"[state] {state}", flush=True)
            if otp and state == "login":
                flow = MuseFlow(settings, email=email, login=True, log=print)
                outcome = flow.run(page, navigate=False)
                print(f"[login] {outcome.state} | {outcome.detail[:80]}", flush=True)
            print("[open] 窗口已打开，关掉窗口或按 Ctrl+C 结束", flush=True)
            try:
                session.ctx.wait_for_event("close", timeout=0)
            except KeyboardInterrupt:
                print("\n[open] 收到 Ctrl+C")
        finally:
            with contextlib.suppress(Exception):
                session.close()


def _print_list(records: list[dict[str, Any]]) -> None:
    print("\n===== Muse 账户管理器 =====")
    if not records:
        print("  （还没有账号记录）")
    for i, r in enumerate(records, 1):
        status = str(r.get("status") or "")
        mark = "√" if status in ("usable", "registered") else "·"
        print(f" {i:>2}) {mark} {r.get('email', '')!s:<30} {status:<10} {_launch_desc(r)}")
    print("--------------------------------")
    print(" 编号 = 启动        o编号 = OTP登录后启动     d编号 = 详情")
    print(" a = 添加账号       q = 退出")


def _add_account(records: list[dict[str, Any]]) -> None:
    email = input("邮箱: ").strip()
    if not email or "@" not in email:
        print("邮箱格式不对")
        return
    if any(str(r.get("email", "")).lower() == email.lower() for r in records):
        print("这个邮箱已经在列表里了")
        return
    profile = input("指纹 profile 名（回车 = login-<前缀>）: ").strip()
    data_dir = input("Chrome 数据目录（可空）: ").strip()
    rec: dict[str, Any] = {
        "email": email,
        "status": "unknown",
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    if profile:
        rec["profile"] = profile
    if data_dir:
        rec["data_dir"] = data_dir
    store.save_record("accounts", rec)
    print(f"已添加 {email}")


def _pick(records: list[dict[str, Any]], num: str) -> dict[str, Any] | None:
    if num.isdigit():
        idx = int(num)
        if 1 <= idx <= len(records):
            return records[idx - 1]
    print(f"没有第 {num} 个账号（当前 {len(records)} 个）")
    return None


def main() -> int:
    records = store.load_records("accounts")
    if len(sys.argv) > 1 and sys.argv[1].isdigit():
        rec = _pick(records, sys.argv[1])
        if rec is None:
            return 1
        launch(rec)
        return 0

    while True:
        records = store.load_records("accounts")
        _print_list(records)
        choice = input(">>> ").strip().lower()
        if choice in ("q", "quit", "exit"):
            return 0
        if not choice:
            continue
        if choice == "a":
            _add_account(records)
            continue
        if choice.startswith("d"):
            rec = _pick(records, choice[1:].strip())
            if rec is not None:
                print(json.dumps(rec, ensure_ascii=False, indent=2))
            continue
        if choice.startswith("o"):
            rec = _pick(records, choice[1:].strip())
            if rec is not None:
                launch(rec, otp=True)
            continue
        if choice.isdigit():
            rec = _pick(records, choice)
            if rec is not None:
                launch(rec)
            continue
        print("没这个命令")


if __name__ == "__main__":
    sys.exit(main())
