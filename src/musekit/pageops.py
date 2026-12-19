"""musekit — 页面原子操作与状态判定。

License: CC BY-NC-SA 4.0 (non-commercial, share-alike); see LICENSE.

这些函数都刻意写成"语言无关 + 失败不抛"：
Muse 的页面会跟着账号地区切换语言，只认英文 `Continue` 或只认某个 class 都会翻车。
判定状态时优先看**控件是否存在**（输入框、输入区），而不是只看文案。
"""

from __future__ import annotations

import contextlib
import re
import time
from collections.abc import Callable
from pathlib import Path

from playwright.sync_api import Frame, Locator, Page

from .config import SHOT_DIR

EMAIL_INPUTS = (
    'input[placeholder*="Mobile number or email" i]',
    # 简体 / 繁体 / 港版文案
    'input[placeholder*="手机号或邮箱"]',
    'input[placeholder*="手機號碼或電郵地址"]',
    'input[placeholder*="手机号码或电邮"]',
    'input[placeholder*="郵箱"]',
    'input[placeholder*="邮箱"]',
    # 日本語
    'input[placeholder*="携帯電話番号"]',
    'input[placeholder*="メールアドレス"]',
    'input[autocomplete="username"]',
    'input[type="email"]',
)
CODE_INPUTS = (
    'input[autocomplete="one-time-code"]',
    'input[inputmode="numeric"]',
    'input[aria-label*="code" i]',
    'input[placeholder*="コード"]',
    # 繁体/简体文案（港版是 6 个 maxlength=1 的小格子）
    'input[aria-label*="驗證碼"]',
    'input[aria-label*="验证码"]',
    'input[aria-label*="代碼"]',
    'input[aria-label*="代码"]',
    'input[aria-label*="digit" i]',
    'input[maxlength="1"]',
)
CODE_PAGE_RE = re.compile(
    r"輸入代碼|输入代码|enter your code|enter the code|6\s*位數|6\s*位数|6-digit|"
    r"verification code|驗證碼以|验证码以",
    re.I,
)


def code_page_ready(scope: Scope) -> bool:
    """是否已到验证码页：控件存在或文案出现。"""
    return has_any(scope, CODE_INPUTS) or bool(CODE_PAGE_RE.search(text_of(scope)))


FIRST_NAME = (
    'input[aria-label="First name"]',
    'input[placeholder="First name" i]',
    'input[aria-label="名"]',
    'input[aria-label="名前"]',
    # 繁体港版：姓氏(姓)在左、名字(名)在右
    'input[placeholder="名字"]',
    'input[aria-label="名字"]',
    'input[placeholder="First name"]',
)
LAST_NAME = (
    'input[aria-label="Last name"]',
    'input[placeholder="Last name" i]',
    'input[aria-label="姓"]',
    'input[placeholder="姓氏"]',
    'input[aria-label="姓氏"]',
    'input[placeholder="Last name"]',
)
BIRTH = (
    '[aria-label="Month"]',
    '[aria-label="Day"]',
    '[aria-label="Year"]',
    '[aria-label="月"]',
    '[aria-label="日"]',
    '[aria-label="年"]',
)
# 按字段分开找（港版页面 DOM 顺序是 日/月/年，不能按下标硬排）
BIRTH_FIELDS: dict[str, tuple[str, ...]] = {
    "month": ('[aria-label="Month"]', '[aria-label="月"]', '[aria-label="月份"]'),
    "day": ('[aria-label="Day"]', '[aria-label="日"]'),
    "year": ('[aria-label="Year"]', '[aria-label="年"]'),
}
BIRTH_LABELS = {"month": ("Month", "月", "月份"), "day": ("Day", "日"), "year": ("Year", "年")}
COMPOSER = ("textarea", '[contenteditable="true"]', 'input[placeholder*="Message" i]')

CONTINUE_RE = re.compile(
    r"^(continue|继续|繼續|next|下一步|繼續下一步|続行|次へ|continuar|continuer|weiter)$", re.I
)
CONFIRM_RE = re.compile(r"^(confirm|确认|確認|continue|继续|繼續|submit|提交|確定|保存)$", re.I)
CONSENT_RE = re.compile(
    r"get started with muse|by continuing, you agree|found a meta account|"
    r"continue with your meta account|使用你的 Meta 帳戶繼續|使用您的 Meta 帳戶繼續|"
    r"發現與你資料相關聯|开始使用|開始使用|同意|Meta アカウントで続行|"
    r"はじめに|利用規約に同意",
    re.I,
)
WAITLIST_RE = re.compile(
    r"join the waitlist|waitlist|候补名单|候補名單|isn't available in your country|"
    r"not available in your country|地区暂不支持|地區暫不支援|尚未在您所在的國家|"
    r"待機リスト|お住まいの地域|ご利用いただけません",
    re.I,
)
ALREADY_RE = re.compile(
    r"this email is already connected to an account|already connected to an account|"
    r"此邮箱已关联|该邮箱已关联|此電郵已連結|此電子郵件已連結|已連結至帳戶|"
    r"既にアカウントに|このメールアドレスは既に",
    re.I,
)
RISK_RE = re.compile(
    r"something went wrong|connection error|try again|"
    r"can't create a new account right now|cannot create a new account right now|"
    r"出错了|出錯了|连接错误|連線錯誤|请重试|請重試|暂时无法创建账户|暫時無法建立帳戶|"
    r"發生錯誤|发生错误|發生問題|"
    r"we couldn't complete that request|couldn't complete that request|"
    r"無法完成該要求|无法完成该请求|无法完成此请求|"
    r"リクエストを完了できませんでした|エラーが発生しました|接続エラー|もう一度お試しください",
    re.I,
)
#  Meta 的真人检查点（“Confirm you're human” 文字验证码 / 上传自拍）：
#  到这里就等于要实名了，新号没照片基本过不了，直接弃号，不要浪费时间。
KYC_RE = re.compile(
    r"confirm you'?re human|confirm you’re human|confirm your identity|"
    r"upload a verification selfie|verification selfie|video selfie|"
    r"upload a photo that clearly shows your face|"
    r"confirm it'?s you|we need more info to make sure|"
    r"can'?t read this text|hear this code|get a new code|"
    r"确认你是真人|確認你是真人|确认您的身份|上载自拍|上傳自拍|验证自拍|驗證自拍|"
    r"本人確認|セルフィー",
    re.I,
)

Scope = Frame | Page


def text_of(scope: Scope) -> str:
    try:
        return " ".join((scope.inner_text("body") or "").split())
    except Exception:  # noqa: BLE001 - 页面可能在跳转中
        return ""


def has_any(scope: Scope, selectors: tuple[str, ...]) -> bool:
    for selector in selectors:
        try:
            locator = scope.locator(selector).first
            if locator.count() and locator.is_visible():
                return True
        except Exception:  # noqa: BLE001
            continue
    return False


def first_visible(scope: Scope, selectors: tuple[str, ...]) -> Locator | None:
    for selector in selectors:
        try:
            locator = scope.locator(selector).first
            if locator.count() and locator.is_visible():
                return locator
        except Exception:  # noqa: BLE001
            continue
    return None


def button_matching(scope: Scope, pattern: re.Pattern[str], limit: int = 30) -> Locator | None:
    """按文案找可点元素（button 或 role=button），返回第一个可见的。"""
    try:
        candidates = scope.locator("button, [role=button]")
        count = min(candidates.count(), limit)
    except Exception:  # noqa: BLE001
        return None
    for index in range(count):
        element = candidates.nth(index)
        try:
            label = (element.inner_text() or "").strip()
            if label and pattern.match(label) and element.is_visible():
                return element
        except Exception:  # noqa: BLE001
            continue
    return None


def click_human(page: Page, element: Locator) -> bool:
    """点击元素。

    先做 DOM 级点击：它会把事件直接派给元素，不会被浮层/提示条挡住
    （Muse 首页的 "Learn more" 提示就压过 Continue 的坐标点击）。
    DOM 点击失败时再退回鼠标坐标点击。
    """
    with contextlib.suppress(Exception):
        element.scroll_into_view_if_needed(timeout=2000)
    try:
        element.click(timeout=4000)
        return True
    except Exception:  # noqa: BLE001
        pass
    try:
        box = element.bounding_box()
        if box and box["width"]:
            center_x = box["x"] + box["width"] * 0.5
            center_y = box["y"] + box["height"] * 0.5
            page.mouse.move(center_x, center_y, steps=8)
            page.wait_for_timeout(80)
            page.mouse.click(center_x, center_y)
            return True
    except Exception:  # noqa: BLE001
        pass
    return False


def clear_field(page: Page, locator: Locator) -> None:
    try:
        locator.click()
        page.keyboard.press("Escape")
        page.keyboard.press("Control+A")
        page.keyboard.press("Delete")
        page.wait_for_timeout(80)
        for _ in range(3):
            if not locator.input_value():
                return
            page.keyboard.press("Backspace")
            page.wait_for_timeout(30)
        locator.fill("")
    except Exception:  # noqa: BLE001
        pass


def type_verified(
    page: Page,
    locator: Locator,
    value: str,
    *,
    rounds: int = 4,
    delay_ms: int = 60,
    log: Callable[[str], None] = lambda _m: None,
) -> bool:
    """逐字输入并逐字回读校验。

    这套页面上的 React 输入框会"吞字"或重排字符，一次性 fill/type 经常变成乱序，
    所以每个字符都读回来比对，不对就整段重来。
    """
    for attempt in range(1, rounds + 1):
        clear_field(page, locator)
        broken = False
        for index, char in enumerate(value):
            page.keyboard.type(char, delay=0)
            page.wait_for_timeout(delay_ms)
            if locator.input_value() != value[: index + 1]:
                broken = True
                break
        if not broken and locator.input_value() == value:
            return True
        log(f"[input] 第{attempt}轮校验失败，重来（当前 {locator.input_value()!r}）")
        page.wait_for_timeout(400)
    return False


def wait_until(
    page: Page,
    predicate: Callable[[], bool],
    timeout: float,
    *,
    interval: float = 1.5,
    log: Callable[[str], None] = lambda _m: None,
    label: str = "条件",
) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if predicate():
                return True
        except Exception:  # noqa: BLE001
            pass
        page.wait_for_timeout(interval * 1000)
    log(f"[wait] {label} 超时（{timeout:.0f}s）")
    return False


def screenshot(page: Page, name: str) -> Path | None:
    SHOT_DIR.mkdir(parents=True, exist_ok=True)
    path = SHOT_DIR / f"{time.strftime('%H%M%S')}_{name}.png"
    try:
        page.screenshot(path=str(path))
        return path
    except Exception:  # noqa: BLE001
        return None


def current_scope(page: Page) -> Scope:
    """Muse 要么是顶层页面（直连），要么嵌在网页代理的 iframe 里，两种都要认。"""
    for frame in page.frames:
        url = frame.url or ""
        if "/service/" in url and "muse.ai" in url:
            return frame
    return page.main_frame
