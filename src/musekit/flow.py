"""musekit — 主流程（注册 / 登录 / 可用性复核）。

License: CC BY-NC-SA 4.0 (non-commercial, share-alike); see LICENSE.

流程刻意做成"能证明可用才算成功"：
    填邮箱 -> 收码 -> 填码 ->（可能要填资料）-> 同意条款 -> **进到能聊天的 App**
前四步任何一步过了都不代表账号能用；最后一关要有输入框、且没有报错才算 usable。

风控意识：页面出现 `Something went wrong` / `Connection error` 时，不重试硬刚，
直接返回 risk，由 CLI 做熔断（默认连续 2 轮就停）。
"""

from __future__ import annotations

import random
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from playwright.sync_api import Locator, Page

from . import pageops as ops
from .config import Settings
from .mailer import Inbox
from .pageops import Scope
from .store import log_failure

GIVEN_NAMES = (
    "Daniel",
    "Emily",
    "Michael",
    "Sarah",
    "James",
    "Olivia",
    "Ethan",
    "Chloe",
    "Ryan",
    "Grace",
    "Kevin",
    "Alice",
)
FAMILY_NAMES = (
    "Hayes",
    "Carter",
    "Miller",
    "Bennett",
    "Collins",
    "Foster",
    "Reed",
    "Walker",
    "Brooks",
    "Turner",
    "Parker",
)
MONTHS = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
)

MUSE_URL = "https://muse.ai/"
ACCESS_URL = "https://muse.ai/access"

SELECT_OPTION_JS = """(want) => {
    const options = [...document.querySelectorAll('[role="option"],[role="menuitem"],li')];
    const hit = options.find(el => (el.innerText || '').trim() === want);
    if (hit) { hit.scrollIntoView({block: 'center'}); hit.click(); return 'clicked'; }
    const lists = [...document.querySelectorAll('[role="listbox"],ul,div')];
    const list = lists.find(el => el.scrollHeight > el.clientHeight + 30
        && el.querySelector('[role="option"]'));
    if (list) {
        list.scrollTop += Math.max(140, list.clientHeight * 0.8);
        return 'scrolled';
    }
    return 'none';
}"""

READ_BIRTHDAY_JS = """() => ['Month','Day','Year'].map(label => {
    const el = document.querySelector(`[aria-label="${label}"]`);
    return el ? (el.innerText || '').trim() : null;
})"""


@dataclass(slots=True)
class Outcome:
    state: str  # usable | waitlist | risk | failed | timeout
    email: str = ""
    detail: str = ""
    profile: str = ""
    screenshot: str = ""
    steps: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.state == "usable"


class MuseFlow:
    """一次完整交互。构造时不联网，run() 才动浏览器。"""

    def __init__(
        self,
        settings: Settings,
        *,
        email: str = "",
        login: bool = False,
        log: Callable[[str], None] = print,
        keep: bool = False,
        code_timeout: int = 180,
    ) -> None:
        self.settings = settings
        self.email = email or settings.random_address()
        self.login = login
        self.log = log
        self.keep = keep
        self.code_timeout = code_timeout
        self._steps: list[str] = []

    # ---- 小工具 -----------------------------------------------------------
    def _say(self, message: str) -> None:
        self._steps.append(message)
        self.log(message)

    def _scope(self, page: Page) -> Scope:
        return ops.current_scope(page)

    def _text(self, page: Page) -> str:
        return ops.text_of(self._scope(page))

    def _inbox(self) -> Inbox:
        self.settings.ensure_mail()
        return Inbox(
            self.settings.gmail_user,
            self.settings.gmail_password,
            host=self.settings.imap_host,
            port=self.settings.imap_port,
            proxy=self.settings.local_proxy,
        )

    # ---- 各步骤 -----------------------------------------------------------
    def open_target(self, page: Page) -> bool:
        self._say(f"[open] {MUSE_URL}")
        page.goto(MUSE_URL, wait_until="domcontentloaded", timeout=90_000)
        page.wait_for_timeout(3000)
        return ops.wait_until(
            page,
            lambda: ops.has_any(self._scope(page), ops.EMAIL_INPUTS),
            timeout=60,
            log=self.log,
            label="登录表单",
        )

    def submit_email(self, page: Page, inbox: Inbox) -> tuple[bool, int]:
        """填邮箱并提交；返回 (是否进入验证码页, 提交前的水位 UID)。"""
        scope = self._scope(page)
        field = ops.first_visible(scope, ops.EMAIL_INPUTS)
        if field is None:
            return False, 0
        watermark = inbox.max_uid()  # 只认这之后的邮件，避免拿到旧码
        if not ops.type_verified(page, field, self.email, log=self.log):
            return False, watermark
        self._say(f"[email] 已填 {field.input_value()}（水位 uid={watermark}）")
        page.wait_for_timeout(400)

        def code_page_ready() -> bool:
            return ops.has_any(self._scope(page), ops.CODE_INPUTS)

        if ops.wait_until(page, code_page_ready, timeout=6, log=self.log, label="提交前检查"):
            return True, watermark

        # 回车优先：表单原生 submit，最不容易被浮层/动画干扰
        field.press("Enter")
        self._say("[email] 已回车提交")
        if ops.wait_until(page, code_page_ready, timeout=15, log=self.log, label="验证码页"):
            return True, watermark

        button = ops.button_matching(scope, ops.CONTINUE_RE)
        if button is not None and ops.click_human(page, button):
            self._say("[email] 回车没反应，改点 Continue")
            if ops.wait_until(page, code_page_ready, timeout=20, log=self.log, label="验证码页"):
                return True, watermark
        return False, watermark

    def submit_code(self, page: Page, inbox: Inbox, watermark: int) -> bool:
        code = inbox.wait_code(
            self.email, since_uid=watermark, timeout=self.code_timeout, log=self.log
        )
        if not code:
            return False
        scope = self._scope(page)
        field = ops.first_visible(scope, ops.CODE_INPUTS)
        if field is None:
            self._say("[code] 找不到验证码输入框")
            return False
        if not ops.type_verified(page, field, code, rounds=3, delay_ms=40, log=self.log):
            self._say("[code] 验证码填入失败")
            return False
        self._say(f"[code] 已填 {code}")
        page.wait_for_timeout(600)
        button = ops.button_matching(scope, ops.CONFIRM_RE)
        if button is not None:
            ops.click_human(page, button)
            self._say("[code] 已点确认")
        else:
            self._say("[code] 没有确认按钮（填满即自动提交）")
        page.wait_for_timeout(4000)
        return True

    def handle_profile(self, page: Page) -> str:
        """新账号要填姓名/生日；老账号没有这一步。返回 profile / skipped / failed。"""

        def profile_ready() -> bool:
            scope = self._scope(page)
            text = ops.text_of(scope).lower()
            return (
                ops.has_any(scope, ops.FIRST_NAME)
                and ops.CONSENT_RE.search(text) is None
                and "finish creating your account" in text
            )

        if not ops.wait_until(page, profile_ready, timeout=30, log=self.log, label="资料页"):
            return "skipped"
        scope = self._scope(page)
        first, last = self._pick_name()
        field_first = ops.first_visible(scope, ops.FIRST_NAME)
        field_last = ops.first_visible(scope, ops.LAST_NAME)
        if field_first is None or field_last is None:
            return "skipped"
        ops.type_verified(page, field_first, first, rounds=2, log=self.log)
        ops.type_verified(page, field_last, last, rounds=2, log=self.log)
        month, day, year = self._pick_birthday()
        for _ in range(3):
            for index, value in enumerate((month, day, year)):
                combos = scope.locator(", ".join(ops.BIRTH))
                if index < combos.count():
                    self._select_option(page, combos.nth(index), value)
            page.wait_for_timeout(600)
            if self._read_birthday(scope) == [month, day, year]:
                break
        else:
            self._say("[profile] 生日没选对，放弃本轮")
            return "failed"
        button = ops.button_matching(scope, ops.CONFIRM_RE)
        if button is None or not button.is_enabled():
            self._say("[profile] 确认按钮不可用")
            return "failed"
        ops.click_human(page, button)
        self._say(f"[profile] 已提交 {first} {last} / {year}-{month}-{day}")
        page.wait_for_timeout(4000)
        if ops.RISK_RE.search(self._text(page)):
            self._say("[profile] 提交后出现风控提示（拒绝新建账号）")
            return "risk"
        return "profile"

    def _pick_name(self) -> tuple[str, str]:
        return random.choice(GIVEN_NAMES), random.choice(FAMILY_NAMES)

    def _pick_birthday(self) -> tuple[str, str, str]:
        return (
            random.choice(MONTHS),
            str(random.randint(3, 27)),
            str(random.randint(1988, 2003)),
        )

    def _select_option(self, page: Page, combo: Locator, value: str) -> bool:
        """点开下拉，滚动查找并点精确选项。"""
        try:
            combo.click()
            page.wait_for_timeout(250)
        except Exception:  # noqa: BLE001
            return False
        scope = self._scope(page)
        for _ in range(24):
            try:
                result = scope.evaluate(SELECT_OPTION_JS, value)
            except Exception:  # noqa: BLE001
                result = "none"
            if result == "clicked":
                page.wait_for_timeout(250)
                return True
            page.wait_for_timeout(150)
        page.keyboard.press("Escape")
        return False

    def _read_birthday(self, scope: Scope) -> list[str]:
        try:
            result: Any = scope.evaluate(READ_BIRTHDAY_JS)
        except Exception:  # noqa: BLE001
            return []
        if not isinstance(result, list):
            return []
        return [str(item) if item is not None else "" for item in result]

    # ---- 同意条款 / 可用性判定 --------------------------------------------
    def accept_consent(self, page: Page, timeout: float = 90) -> bool:
        """反复处理"同意条款 / 继续使用 Meta 账号"这类中间页。"""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            scope = self._scope(page)
            text = ops.text_of(scope)
            if ops.WAITLIST_RE.search(text):
                return False
            if ops.has_any(scope, ops.COMPOSER):
                return True
            if ops.CONSENT_RE.search(text):
                button = ops.button_matching(scope, ops.CONTINUE_RE)
                if button is not None and ops.click_human(page, button):
                    self._say("[consent] 已点继续")
                    page.wait_for_timeout(3500)
                    continue
            page.wait_for_timeout(1500)
        return False

    def verify_app(self, page: Page, *, settle: float = 25, timeout: float = 150) -> Outcome:
        """真正的可用性判定：有输入框、无报错、非候补名单，才算 usable。"""
        deadline = time.monotonic() + timeout
        risk_since: float | None = None
        text = ""
        while time.monotonic() < deadline:
            scope = self._scope(page)
            text = ops.text_of(scope) or text
            if ops.WAITLIST_RE.search(text):
                return self._outcome("waitlist", text)
            composer = ops.has_any(scope, ops.COMPOSER)
            if composer and ops.RISK_RE.search(text):
                risk_since = risk_since or time.monotonic()
                if time.monotonic() - risk_since > settle:
                    return self._outcome("risk", text)
            elif composer:
                return self._outcome("usable", text)
            page.wait_for_timeout(2000)
        return self._outcome("timeout", text)

    def _outcome(self, state: str, detail: str, screenshot: str = "") -> Outcome:
        return Outcome(
            state=state,
            email=self.email,
            detail=detail[:300],
            screenshot=screenshot,
            steps=list(self._steps),
        )

    # ---- 主流程 -----------------------------------------------------------
    def run(self, page: Page) -> Outcome:
        started = time.monotonic()
        inbox = self._inbox()
        try:
            inbox.connect()
        except Exception as exc:  # noqa: BLE001
            self._say(f"[mail] 连接失败：{exc}")
            log_failure("mail", "connect", email=self.email, detail=str(exc))
            return self._outcome("failed", str(exc))

        try:
            if not self.open_target(page):
                shot = ops.screenshot(page, "no_form")
                log_failure("open", "no_login_form", email=self.email)
                return self._outcome("failed", "登录表单没出来", str(shot) if shot else "")

            ok, watermark = self.submit_email(page, inbox)
            if not ok:
                shot = ops.screenshot(page, "no_code_page")
                log_failure("email", "code_page", email=self.email)
                return self._outcome("failed", "没进验证码页", str(shot) if shot else "")

            if not self.submit_code(page, inbox, watermark):
                shot = ops.screenshot(page, "no_code")
                log_failure("code", "code_missing", email=self.email)
                return self._outcome("timeout", "没收到/填不进验证码", str(shot) if shot else "")

            stage = self.handle_profile(page)
            if stage == "failed":
                shot = ops.screenshot(page, "profile_fail")
                return self._outcome("failed", "资料页没填成", str(shot) if shot else "")
            if stage == "risk":
                shot = ops.screenshot(page, "risk_new_account")
                log_failure("profile", "risk_control", email=self.email)
                return self._outcome(
                    "risk", "服务端拒绝新建账号（风控）", str(shot) if shot else ""
                )

            self.accept_consent(page)
            try:
                outcome = self.verify_app(page)
            except Exception as exc:  # noqa: BLE001 - 页面崩溃不该抛栈
                self._say(f"[verify] 页面异常：{type(exc).__name__}: {exc}"[:160])
                shot = ops.screenshot(page, "page_crashed")
                log_failure("verify", "page_crashed", email=self.email, detail=str(exc))
                return self._outcome("failed", "页面崩溃", str(shot) if shot else "")
            shot = ops.screenshot(page, f"app_{outcome.state}")
            outcome.screenshot = str(shot) if shot else ""
            self._say(f"[result] {outcome.state}（{time.monotonic() - started:.0f}s）")
            if outcome.state == "risk":
                log_failure("app", "risk_control", email=self.email, detail=outcome.detail)
            return outcome
        finally:
            inbox.close()


def verify_existing(page: Page, log: Callable[[str], None] = print) -> Outcome:
    """只复核现有会话：打开 /access，看是能聊天、候补名单，还是报错。"""
    log(f"[verify] 打开 {ACCESS_URL}")
    page.goto(ACCESS_URL, wait_until="domcontentloaded", timeout=90_000)
    page.wait_for_timeout(4000)
    deadline = time.monotonic() + 120
    text = ""
    risk_since: float | None = None
    while time.monotonic() < deadline:
        scope = ops.current_scope(page)
        text = ops.text_of(scope) or text
        if ops.WAITLIST_RE.search(text):
            return Outcome(state="waitlist", detail=text[:300], steps=["verify"])
        if "log in or create an account" in text.lower():
            return Outcome(state="logged_out", detail=text[:300], steps=["verify"])
        composer = ops.has_any(scope, ops.COMPOSER)
        if composer and ops.RISK_RE.search(text):
            risk_since = risk_since or time.monotonic()
            if time.monotonic() - risk_since > 20:
                return Outcome(state="risk", detail=text[:300], steps=["verify"])
        elif composer:
            return Outcome(state="usable", detail=text[:300], steps=["verify"])
        page.wait_for_timeout(2000)
    return Outcome(state="timeout", detail=text[:300], steps=["verify"])
