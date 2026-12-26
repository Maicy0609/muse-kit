"""musekit — 主流程（注册 / 登录 / 可用性复核）。

License: CC BY-NC-SA 4.0 (non-commercial, share-alike); see LICENSE.

流程刻意做成"能证明可用才算成功"：
    填邮箱 -> 收码 -> 填码 ->（可能要填资料）-> 同意条款 -> **进到能聊天的 App**
前四步任何一步过了都不代表账号能用；最后一关要有输入框、且没有报错才算 usable。

风控意识：页面出现 `Something went wrong` / `Connection error` 时，不重试硬刚，
直接返回 risk，由 CLI 做熔断（默认连续 2 轮就停）。
"""

from __future__ import annotations

import contextlib
import json
import random
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from playwright.sync_api import Locator, Page

from . import pageops as ops
from .config import Settings
from .mailbox import Mailbox, build_mailbox
from .pageops import Scope
from .store import log_failure

GIVEN_NAMES = (
    "Aaron",
    "Abigail",
    "Adam",
    "Alexis",
    "Alice",
    "Amelia",
    "Andrew",
    "Anna",
    "Anthony",
    "Arthur",
    "Audrey",
    "Austin",
    "Benjamin",
    "Bella",
    "Brandon",
    "Brian",
    "Caleb",
    "Camila",
    "Carol",
    "Charlotte",
    "Chloe",
    "Christian",
    "Claire",
    "Connor",
    "Daniel",
    "David",
    "Diana",
    "Dylan",
    "Eleanor",
    "Elena",
    "Elijah",
    "Elizabeth",
    "Ella",
    "Emily",
    "Emma",
    "Ethan",
    "Eva",
    "Evan",
    "Gabriel",
    "Grace",
    "Hannah",
    "Harper",
    "Henry",
    "Isaac",
    "Isabella",
    "Jack",
    "Jacob",
    "James",
    "Jason",
    "Jasmine",
    "Julia",
    "Julian",
    "Justin",
    "Katherine",
    "Kayla",
    "Kevin",
    "Laura",
    "Leah",
    "Leo",
    "Liam",
    "Lily",
    "Logan",
    "Lucas",
    "Lucy",
    "Madison",
    "Marcus",
    "Maria",
    "Mason",
    "Matthew",
    "Maya",
    "Mia",
    "Michael",
    "Nathan",
    "Nicholas",
    "Nora",
    "Olivia",
    "Owen",
    "Patrick",
    "Penelope",
    "Peter",
    "Rachel",
    "Rebecca",
    "Ryan",
    "Samantha",
    "Samuel",
    "Sarah",
    "Scarlett",
    "Sean",
    "Sebastian",
    "Sophia",
    "Steven",
    "Thomas",
    "Tyler",
    "Valentina",
    "Victoria",
    "William",
    "Zoe",
)
FAMILY_NAMES = (
    "Adams",
    "Allen",
    "Anderson",
    "Bailey",
    "Baker",
    "Barnes",
    "Bell",
    "Bennett",
    "Brooks",
    "Brown",
    "Bryant",
    "Butler",
    "Campbell",
    "Carter",
    "Castillo",
    "Clark",
    "Coleman",
    "Collins",
    "Cook",
    "Cooper",
    "Cox",
    "Crawford",
    "Davis",
    "Diaz",
    "Dixon",
    "Edwards",
    "Ellis",
    "Evans",
    "Fisher",
    "Fleming",
    "Foster",
    "Fowler",
    "Fox",
    "Freeman",
    "Gardner",
    "Gibson",
    "Gomez",
    "Gordon",
    "Graham",
    "Grant",
    "Gray",
    "Green",
    "Griffin",
    "Hall",
    "Hamilton",
    "Harper",
    "Harris",
    "Harrison",
    "Hart",
    "Hayes",
    "Henderson",
    "Henry",
    "Hernandez",
    "Howard",
    "Hudson",
    "Hughes",
    "Hunt",
    "Jackson",
    "James",
    "Jenkins",
    "Johnson",
    "Johnston",
    "Jones",
    "Jordan",
    "Kelly",
    "Kennedy",
    "King",
    "Knight",
    "Lambert",
    "Lane",
    "Lawrence",
    "Lee",
    "Lewis",
    "Long",
    "Lopez",
    "Marshall",
    "Martin",
    "Martinez",
    "Mason",
    "Matthews",
    "McCarthy",
    "McDonald",
    "Mendoza",
    "Miller",
    "Mitchell",
    "Moore",
    "Morales",
    "Morgan",
    "Morris",
    "Murphy",
    "Murray",
    "Nelson",
    "Newman",
    "Nichols",
    "Oliver",
    "Olson",
    "Owen",
    "Palmer",
    "Parker",
    "Parsons",
    "Patterson",
    "Payne",
    "Pearson",
    "Perry",
    "Peterson",
    "Phillips",
    "Porter",
    "Powell",
    "Price",
    "Quinn",
    "Ramirez",
    "Reed",
    "Reid",
    "Reynolds",
    "Rhodes",
    "Rice",
    "Richards",
    "Richardson",
    "Riley",
    "Roberts",
    "Robertson",
    "Robinson",
    "Rodriguez",
    "Rogers",
    "Ross",
    "Russell",
    "Ryan",
    "Sanchez",
    "Sanders",
    "Scott",
    "Shaw",
    "Simmons",
    "Simpson",
    "Sims",
    "Smith",
    "Snyder",
    "Spencer",
    "Stevens",
    "Stewart",
    "Stone",
    "Sullivan",
    "Taylor",
    "Thomas",
    "Thompson",
    "Torres",
    "Tucker",
    "Turner",
    "Wade",
    "Walker",
    "Wallace",
    "Walsh",
    "Ward",
    "Warren",
    "Washington",
    "Watson",
    "Weaver",
    "Webb",
    "Wells",
    "West",
    "White",
    "Williams",
    "Willis",
    "Wilson",
    "Wong",
    "Wood",
    "Woods",
    "Wright",
    "Young",
)
CN_MONTHS = (
    "一月",
    "二月",
    "三月",
    "四月",
    "五月",
    "六月",
    "七月",
    "八月",
    "九月",
    "十月",
    "十一月",
    "十二月",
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
    "December",
)

CAPTCHA_LABELS = (
    "Verify you're human",
    "确认你是真人",
    "Verify you’re human",
    "私は人間です",
    "Je suis humain",
    "Ich bin ein Mensch",
    "Soy humano",
)
LOADING_RE = re.compile(r"正在加载您的网站|正在通过Shifter|Loading your site", re.I)
PROXY_FAIL_RE = re.compile(
    r"网页代理加载失败|Failed to load|Proxy failed|连接中断|連線中斷|"
    r"could not be established|无法建立|無法建立",
    re.I,
)
RETRY_RE = re.compile(r"^(重试|重试一次|Retry|Try again)$", re.I)
SOFTRETRY_RE = re.compile(r"^(重新加载|重新载入|Reload|Refresh|重新尝试|再试一次)$", re.I)

MUSE_URL = "https://muse.ai/"
IPCHECK_URL = "https://my.ippure.com/v1/info"  # 经网页代理查出口风控值（JSON）
ACCESS_URL = "https://muse.ai/access"
# 网页代理入口：country 决定出口地区，例如 us / hk
# 两个网页代理站点，拼接方式一致，只是入口路径不同
PROXY_SITES = {
    "shifter": "https://shifter.io/cn/web-proxy/browse",
    "ipinfo": "https://ip-info.com/web-proxy",
}
PROXY_BASE = PROXY_SITES["shifter"]


def proxy_url(target: str, country: str, site: str = "shifter") -> str:
    """把目标站包进网页代理，让注册走指定国家的出口。"""
    from urllib.parse import quote  # noqa: PLC0415

    base = PROXY_SITES.get((site or "shifter").strip().lower(), PROXY_BASE)
    return f"{base}?url={quote(target, safe='')}&country={quote(country)}"


FIND_OPTION_JS = r"""(want) => {
    const wants = new Set((Array.isArray(want) ? want : [want])
        .map(s => String(s).replace(/\s+/g, '').trim()));
    const norm = s => (s || '').replace(/\s+/g, '').trim();
    const vis = el => { const r = el.getBoundingClientRect(); return r.width > 6 && r.height > 6; };
    // 1) 精确文本匹配（港版月份是“4月/六月”这种，且不一定是 role=option）
    const SEL = 'li,[role="option"],[role="menuitem"],div,span,button';
    const cands = [...document.querySelectorAll(SEL)];
    const hits = cands
        .filter(el => vis(el) && el.childElementCount <= 2 && wants.has(norm(el.textContent)))
        .sort((a, b) => (a.textContent || '').length - (b.textContent || '').length);
    if (hits.length) {
        const r = hits[0].getBoundingClientRect();
        return {x: r.x + r.width / 2, y: r.y + r.height / 2};
    }
    // 2) 滚动可见的列表容器（没有 role 属性的自定义下拉）
    const lists = [...document.querySelectorAll('ul,[role="listbox"],div')]
        .filter(el => vis(el) && el.scrollHeight > el.clientHeight + 20
                      && el.clientHeight < 900);
    for (const list of lists) {
        const before = list.scrollTop;
        list.scrollTop = before + Math.max(100, list.clientHeight * 0.8);
        if (list.scrollTop !== before) return {scrolled: true};
    }
    return null;
}"""

SCROLL_TOP_JS = r"""() => {
    for (const el of document.querySelectorAll('ul,[role="listbox"],div')) {
        if (el.scrollHeight > el.clientHeight + 20 && el.clientHeight < 900) el.scrollTop = 0;
    }
}"""

READ_BIRTHDAY_JS = r"""(selectors) => ['month', 'day', 'year'].map(key => {
    const pick = (list) => {
        for (const sel of (list || [])) {
            const el = document.querySelector(sel);
            if (el) return el;
        }
        return null;
    };
    const el = pick(selectors[key]);
    if (!el) return '';
    if (el.tagName === 'INPUT' && el.value) return el.value;
    const lines = (el.innerText || '').split(String.fromCharCode(10))
        .map(t => t.trim())
        .filter(t => t && !/^(Month|Day|Year|日|月|年)$/i.test(t));
    if (!lines.length) return '';
    // 无换行时（或第一行带标签）把开头的标签词去掉
    return lines[0].replace(/^(Month|Day|Year|月份|月|日|年)\s*/i, '').trim();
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
        via: str = "",
        alt_via: str = "",
        mailbox: Mailbox | None = None,
        mailbox_meta: dict[str, Any] | None = None,
        proxy_site: str = "shifter",
    ) -> None:
        self.settings = settings
        self.email = email or settings.random_address()
        self.login = login
        self.log = log
        self.keep = keep
        self.code_timeout = code_timeout
        self.via = via.strip().lower()  # 非空则走网页代理（shifter）的该国家出口
        self.alt_via = alt_via.strip().lower()  # 风控后恢复用的地区（通常是激活地区 jp）
        self.mailbox = mailbox  # 不给则按配置现造（IMAP 走随机地址）
        self.mailbox_meta: dict[str, Any] = dict(mailbox_meta or {})
        self.proxy_site = (proxy_site or "shifter").strip().lower()
        self.target_url = proxy_url(MUSE_URL, self.via, self.proxy_site) if self.via else MUSE_URL
        self._proxy_retries = 1
        self._used_names: set[tuple[str, str]] = set()
        self._steps: list[str] = []
        self._t0 = time.monotonic()
        self._stage_no = 0

    # ---- 小工具 -----------------------------------------------------------
    def _say(self, message: str) -> None:
        self._steps.append(message)
        self.log(message)

    def _stage(self, title: str) -> None:
        """打印当前阶段与累计耗时，便于对照日志定位卡点。"""
        self._stage_no += 1
        elapsed = time.monotonic() - self._t0
        self._say(f"[stage {self._stage_no}] {title}（累计 {elapsed:.1f}s）")

    def _scope(self, page: Page) -> Scope:
        return ops.current_scope(page)

    def _text(self, page: Page) -> str:
        return ops.text_of(self._scope(page))

    def _mailbox(self) -> Mailbox:
        self.settings.ensure_mail()
        if self.mailbox is not None:
            return self.mailbox
        mailbox, meta = build_mailbox(self.settings, address=self.email, log=self.log)
        self.email = mailbox.address
        self.mailbox_meta.update(meta)
        return mailbox

    # ---- 各步骤 -----------------------------------------------------------
    def _click_turnstile(self, page: Page, scope: Scope) -> bool:
        """点一下 Cloudflare 的「确认你是真人」；网页代理入口常见。"""
        clicked = False
        for frame in page.frames:
            if "challenges.cloudflare.com" not in (frame.url or ""):
                continue
            for selector in ('input[type="checkbox"]', "label", "body"):
                try:
                    element = frame.locator(selector).first
                    if not element.count():
                        continue
                    box = element.bounding_box()
                    if box and box["width"]:
                        # 复选框在 Turnstile 组件左侧
                        page.mouse.click(
                            box["x"] + max(12.0, box["width"] * 0.12),
                            box["y"] + box["height"] * 0.5,
                        )
                    else:
                        element.click(force=True, timeout=2500)
                    clicked = True
                    break
                except Exception:  # noqa: BLE001
                    continue
        if clicked:
            self._say("[gate] 已点击 Cloudflare 验证")
            return True

        # shifter 用的是 Cap 验证：复选框是空的方块，只能按文案位置反推
        for label in CAPTCHA_LABELS:
            try:
                target = scope.get_by_text(label, exact=True).first
                if not target.count():
                    continue
                box = target.bounding_box()
                if not box or not box["width"]:
                    continue
                page.mouse.move(box["x"] - 40, box["y"] + box["height"] / 2, steps=6)
                page.wait_for_timeout(120)
                page.mouse.click(
                    box["x"] - max(24.0, box["height"] * 0.95), box["y"] + box["height"] / 2
                )
                self._say(f"[gate] 已点击验证复选框（{label}）")
                return True
            except Exception:  # noqa: BLE001
                continue
        return False

    def _read_exit_json(self, page: Page) -> dict[str, Any] | None:
        """从经网页代理打开的 ippure JSON 里读出口信息（风控值 / 是否住宅）。"""
        for frame in page.frames:
            try:
                text = frame.inner_text("body")
            except Exception:  # noqa: BLE001
                continue
            if "fraudScore" not in text:
                continue
            match = re.search(r"\{.*\}", text, re.S)
            if not match:
                continue
            try:
                data = json.loads(match.group(0))
            except ValueError:
                continue
            if isinstance(data, dict):
                return data
        return None

    def _shifter_set_url(self, page: Page, target_url: str) -> bool:
        """在 shifter 同一会话里改网址（国家不动 → 出口 IP 不变）。"""
        try:
            box = page.locator('input[placeholder="输入网站地址"]').first
            if not box.count():
                return False
            box.click()
            box.fill(target_url)
            box.press("Enter")
            return True
        except Exception:  # noqa: BLE001
            return False

    def ensure_clean_exit(self, page: Page, max_tries: int = 3, max_score: int = 25) -> bool:
        """先经 shifter 查出口风控值；不合格就换国家再换回来刷新节点，合格则同出口切 muse.ai。

        查不到（网页代理抽风/加载失败）时直接返回 False——不阻塞注册，照旧打开 muse.ai。
        """
        if not self.via or self.proxy_site != "shifter":
            return False
        via = self.via
        other = "us" if via != "us" else "jp"
        for attempt in range(1, max_tries + 1):
            page.goto(
                proxy_url(IPCHECK_URL, via, self.proxy_site),
                wait_until="domcontentloaded",
                timeout=90_000,
            )
            page.wait_for_timeout(4000)
            info: dict[str, Any] | None = None
            deadline = time.monotonic() + 45
            last_click = 0.0
            reloads = 0
            while time.monotonic() < deadline:
                info = self._read_exit_json(page)
                if info is not None:
                    break
                text = ops.text_of(self._scope(page))
                if PROXY_FAIL_RE.search(text):
                    reloads += 1
                    if reloads > 2:
                        break
                    retry = ops.button_matching(self._scope(page), SOFTRETRY_RE)
                    if retry is not None and ops.click_human(page, retry):
                        self._say("[node] 连接中断，点「重新加载」")
                    page.wait_for_timeout(4000)
                    continue
                now = time.monotonic()
                if now - last_click > 6:
                    last_click = now
                    self._click_turnstile(page, self._scope(page))
                page.wait_for_timeout(2000)
            if info is None:
                self._say(f"[node] 第{attempt}次没读到出口信息，跳过节点筛选")
                return False
            score = int(info.get("fraudScore") or 0)
            residential = bool(info.get("isResidential", True))
            self._say(
                f"[node] 第{attempt}次 出口 {info.get('ip')} 风控值 {score}% 住宅={residential}"
            )
            if score <= max_score and residential and self._shifter_set_url(page, MUSE_URL):
                self._say("[node] 合格：同一出口切到 muse.ai")
                return True
            self._say("[node] 节点不合格，换国家刷新")
            page.goto(
                proxy_url(IPCHECK_URL, other, self.proxy_site),
                wait_until="domcontentloaded",
                timeout=90_000,
            )
            page.wait_for_timeout(5000)
        return False

    def open_target(self, page: Page) -> bool:
        self._say(
            f"[open] {self.target_url[:96]}" + (f"（网页代理出口 {self.via}）" if self.via else "")
        )
        moved = False
        try:
            moved = self.ensure_clean_exit(page)
        except Exception as exc:  # noqa: BLE001
            self._say(f"[node] 出口检查异常：{type(exc).__name__}: {exc}"[:120])
        if not moved:
            page.goto(self.target_url, wait_until="domcontentloaded", timeout=90_000)
            page.wait_for_timeout(3000)

        deadline = time.monotonic() + 150
        last_click = 0.0
        while time.monotonic() < deadline:
            scope = self._scope(page)
            if ops.has_any(scope, ops.EMAIL_INPUTS):
                self._say(f"[open] 登录表单已就绪（{150 - (deadline - time.monotonic()):.0f}s）")
                return True
            text = ops.text_of(scope)
            if PROXY_FAIL_RE.search(text):
                # 先点页面上的「重试」；连续两次无效就整页重开（重试按钮不会重建代理会话）
                if not self._proxy_retries % 3:
                    self._say("[gate] 网页代理加载失败，整页重开")
                    page.goto(self.target_url, wait_until="domcontentloaded", timeout=90_000)
                    self._proxy_retries += 1
                    page.wait_for_timeout(6000)
                    continue
                retry = ops.button_matching(scope, RETRY_RE)
                if retry is not None and ops.click_human(page, retry):
                    self._say("[gate] 网页代理加载失败，点重试")
                    self._proxy_retries += 1
                    page.wait_for_timeout(4000)
                    continue
            now = time.monotonic()
            if now - last_click > 6:
                last_click = now
                if self._click_turnstile(page, scope):
                    pass
                else:
                    # 验证组件首次没加载出来时，页面常给一个 Retry/重新加载
                    for pattern in (RETRY_RE, SOFTRETRY_RE):
                        btn = ops.button_matching(scope, pattern)
                        if btn is not None and ops.click_human(page, btn):
                            self._say(f"[gate] 点了「{btn.inner_text().strip()[:12]}」重试")
                            page.wait_for_timeout(2500)
                            break
            page.wait_for_timeout(2000)
        self._say("[open] 登录表单 150s 内没出现")
        return False

    def submit_email(self, page: Page, mailbox: Mailbox) -> tuple[bool, Any]:
        """填邮箱并提交；返回 (是否进入验证码页, 提交前的水位)。

        网页代理会在提交前后重载页面，frame 被替换，所以每轮都要重新定位输入框，
        回车与点按钮交替尝试，任何一次跳到验证码页就算成功。
        """
        watermark = mailbox.mark()

        def code_page_ready() -> bool:
            return ops.code_page_ready(self._scope(page))

        for attempt in range(1, 4):
            if code_page_ready():
                self._say("[email] 已是验证码页")
                return True, watermark
            scope = self._scope(page)
            field = ops.first_visible(scope, ops.EMAIL_INPUTS)
            if field is None:
                # 网页代理慢：验证码页可能刚出来，别当失败
                if ops.wait_until(page, code_page_ready, timeout=8, label="验证码页"):
                    return True, watermark
                page.wait_for_timeout(2000)
                continue
            if field.input_value() != self.email and not ops.type_verified(
                page, field, self.email, log=self.log
            ):
                page.wait_for_timeout(1500)
                continue
            self._say(f"[email] 已填 {field.input_value()}（水位 {watermark}）")
            page.wait_for_timeout(300)

            with contextlib.suppress(Exception):  # frame 可能已失效
                field.press("Enter")
            self._say(f"[email] 第{attempt}次提交：回车")
            if ops.wait_until(page, code_page_ready, timeout=15, log=self.log, label="验证码页"):
                return True, watermark

            button = ops.button_matching(self._scope(page), ops.CONTINUE_RE)
            if button is not None and ops.click_human(page, button):
                self._say(f"[email] 第{attempt}次提交：点继续")
                if ops.wait_until(
                    page, code_page_ready, timeout=12, log=self.log, label="验证码页"
                ):
                    return True, watermark
            page.wait_for_timeout(2000)
        return False, watermark

    def submit_code(self, page: Page, mailbox: Mailbox, watermark: Any) -> bool:
        code = mailbox.wait_code(watermark, timeout=self.code_timeout, log=self.log)
        if not code:
            return False
        scope = self._scope(page)
        boxes = scope.locator('input[maxlength="1"]')
        if boxes.count() >= 6:
            # 港版是 6 个独立小格子：逐字键入，靠键盘自动推进
            boxes.first.click()
            page.wait_for_timeout(250)
            page.keyboard.type(code, delay=90)
            page.wait_for_timeout(700)
            joined = "".join(boxes.nth(i).input_value() for i in range(6))
            self._say(f"[code] 已填 {joined}（6 格）")
            if joined != code:
                self._say("[code] 6 格填值不一致，重填一次")
                boxes.first.click()
                page.keyboard.press("Control+A")
                page.keyboard.press("Backspace")
                page.wait_for_timeout(200)
                page.keyboard.type(code, delay=120)
                page.wait_for_timeout(600)
        else:
            field = ops.first_visible(scope, ops.CODE_INPUTS)
            if field is None:
                self._say("[code] 找不到验证码输入框")
                return False
            if not ops.type_verified(page, field, code, rounds=3, delay_ms=40, log=self.log):
                self._say("[code] 验证码填入失败")
                return False
            self._say(f"[code] 已填 {code}")
        page.wait_for_timeout(600)
        button = ops.button_matching(self._scope(page), ops.CONFIRM_RE)
        if button is not None:
            ops.click_human(page, button)
            self._say("[code] 已点确认")
        else:
            self._say("[code] 没有确认按钮（填满即自动提交）")
        page.wait_for_timeout(4000)
        return True

    def _wait_stable(self, page: Page, timeout: float = 90) -> str:
        """等页面离开过渡态（网页代理重新代理、OIDC 跳转都会出现加载页）。"""
        deadline = time.monotonic() + timeout
        text = ""
        while time.monotonic() < deadline:
            scope = self._scope(page)
            current = ops.text_of(scope)
            if current and not LOADING_RE.search(current):
                return current
            if current:
                text = current
            page.wait_for_timeout(1500)
        return text

    @staticmethod
    def _birthday_locators(scope: Scope) -> list[Locator | None]:
        """按字段找生日控件（月/日/年分别找，不靠 DOM 顺序）。"""
        return [ops.first_visible(scope, ops.BIRTH_FIELDS[key]) for key in ("month", "day", "year")]

    @staticmethod
    def _step_of(scope: Scope, text: str) -> str:
        """当前处于注册的哪一步，用来判断"点了之后有没有往前走"。"""
        if ops.has_any(scope, ops.COMPOSER):
            return "app"
        # 姓名页可能同时带生日（"Finish creating your account"），优先按姓名走
        if ops.first_visible(scope, ops.FIRST_NAME) is not None:
            return "profile"
        if all(
            ops.first_visible(scope, ops.BIRTH_FIELDS[key]) is not None
            for key in ("month", "day", "year")
        ):
            return "birthday"
        if ops.CONSENT_RE.search(text):
            return "consent"
        return "unknown"

    def _advance(self, page: Page, step: str, timeout: float = 90) -> None:
        """提交后等这一步真的过去（页面重载期间不会误判）。"""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            text = self._wait_stable(page, timeout=timeout)
            scope = self._scope(page)
            if self._step_of(scope, text) != step:
                return
            page.wait_for_timeout(1500)

    def handle_profile(self, page: Page, rounds: int = 10) -> str:
        """走完注册的资料环节。

        Muse 的顺序不固定（2026-12 实测：先生日、再姓名），网页代理还会在
        提交后重载页面。所以这里按"步骤签名"推进：每步提交后必须等到签名变化，
        同一签名重复超过 3 次就判定失败。
        """
        seen: dict[str, int] = {}
        for _ in range(rounds):
            text = self._wait_stable(page)
            if not text:
                continue
            scope = self._scope(page)
            if ops.KYC_RE.search(text):
                self._say("[profile] 出现真人检查点（Confirm you're human/自拍）——弃号")
                return "kyc"
            if ops.WAITLIST_RE.search(text):
                return "waitlist"
            if ops.ALREADY_RE.search(text):
                self._say("[profile] 服务端已建好账号（提示邮箱已关联）")
                return "created"
            if ops.RISK_RE.search(text):
                return "risk"

            step = self._step_of(scope, text)
            if step == "app":
                return "usable"
            if step == "unknown" and ops.ALREADY_RE.search(text):
                return "created"
            if step == "unknown":
                page.wait_for_timeout(2000)
                continue

            seen[step] = seen.get(step, 0) + 1
            if seen[step] > 3:
                self._say(f"[profile] 「{step}」这一步反复过不去")
                return "failed"

            if step in ("profile", "birthday"):
                ok = True
                scope = self._scope(page)
                if ops.first_visible(scope, ops.FIRST_NAME) is not None:
                    ok = self._fill_name(page)
                if ok and all(self._birthday_locators(self._scope(page))):
                    ok = self._fill_birthday(page)
                if not ok:
                    self._say("[profile] 资料没能提交（姓名/生日）")
                    return "failed"
                adult, shown = self._birthday_values(page)
                if not adult:
                    self._say(f"[profile] 生日不是成年人（显示 {shown}），拒绝提交")
                    return "failed"
                if not self._confirm(page):
                    self._say("[profile] Confirm 点击无效")
                    return "failed"
                self._say(f"[profile] 已提交资料（{step}）")
            else:  # consent
                button = None
                for _ in range(8):
                    btn_scope = self._scope(page)
                    button = ops.button_matching(btn_scope, ops.CONTINUE_RE)
                    if button is None:
                        button = self._account_choice(btn_scope)
                    if button is not None:
                        break
                    page.wait_for_timeout(1500)
                if button is None or not ops.click_human(page, button):
                    return "failed"
                self._say("[consent] 已点继续")

            self._advance(page, step)
            if ops.RISK_RE.search(self._wait_stable(page, timeout=30)):
                self._say("[profile] 出现风控提示（拒绝新建账号）")
                return "risk"
        return "timeout"

    @staticmethod
    def _account_choice(scope: Scope) -> Locator | None:
        """「Continue with your Meta Account」页的账号卡片按钮。"""
        # aria-label 是 "Sign up as <邮箱>"，页面加载中是转圈状态

        for selector in (
            'button[data-pel-click="login_aymh_card_click"]',
            'button[aria-label^="Sign up as"]',
            'button[aria-label*="@"]',
        ):
            try:
                loc = scope.locator(selector).first
                if loc.count() and loc.is_visible():
                    return loc
            except Exception:  # noqa: BLE001
                continue
        return None

    def _proxy_back(self, page: Page) -> bool:
        """点网页代理（shifter）顶栏的「后退」按钮；不是浏览器后退、不要刷新。

        后退可能落在我们自己用来测节点纯净度的 ippure JSON 页上，这时继续往后点，
        直到离开那张 JSON 页（最多 4 次）。
        """
        for _ in range(4):
            clicked = False
            for selector in ('button[aria-label="后退"]', 'button[aria-label="Back"]'):
                try:
                    btn = page.locator(selector).first
                    if btn.count():
                        btn.click(timeout=4000)
                        clicked = True
                        break
                except Exception:  # noqa: BLE001
                    continue
            if not clicked:
                return False
            self._say("[recover] 已点网页代理「后退」")
            page.wait_for_timeout(2500)
            if "fraudScore" not in ops.text_of(self._scope(page)):
                return True
        return False

    def recover_after_risk(self, page: Page, mailbox: Mailbox) -> str:
        """教程恢复流程：Something went wrong 不是失败 —— 代理后退 → 切地区同邮箱重登。"""
        self._say("[recover] 按教程：点网页代理后退（不点加入等候名单），再切地区重登")
        if not self._proxy_back(page):
            self._say("[recover] 找不到网页代理后退按钮")
            return "risk"
        page.wait_for_timeout(3500)
        target_via = self.alt_via or self.via
        if target_via and target_via != self.via:
            self.via = target_via
            self.target_url = proxy_url(MUSE_URL, self.via, self.proxy_site)
            self._say(f"[recover] 切到地区 {self.via}，用同一邮箱重新登录")
        if not self.open_target(page):
            return "failed"
        ok, watermark = self.submit_email(page, mailbox)
        if not ok:
            return "failed"
        if not self.submit_code(page, mailbox, watermark):
            return "timeout"
        stage = self.handle_profile(page)
        if stage == "risk":
            self._say("[recover] 又报错了：再点一次代理后退，然后点 Continue")
            clicked_continue = False
            if self._proxy_back(page):
                page.wait_for_timeout(3000)
                button = ops.button_matching(self._scope(page), ops.CONTINUE_RE)
                if button is not None and ops.click_human(page, button):
                    self._say("[recover] 已点 Continue")
                    clicked_continue = True
                    page.wait_for_timeout(3000)
            if not clicked_continue:
                self._say("[recover] 后退页面没有 Continue，重新打开 muse 用同一邮箱再登一次")
                if self.open_target(page):
                    ok2, watermark2 = self.submit_email(page, mailbox)
                    if ok2 and self.submit_code(page, mailbox, watermark2):
                        return self.handle_profile(page)
                return "risk"
            stage = self.handle_profile(page)
        return stage

    def _birthday_values(self, page: Page) -> tuple[bool, tuple[int, int, int]]:
        """回读当前显示的三项，并判断是否合法成年。"""
        got = self._read_birthday(self._scope(page))
        if len(got) < 3:
            return False, (0, 0, 0)
        month = self._first_month(self._strip_labels(got[0]))
        day = self._first_number(self._strip_labels(got[1]), 1, 31)
        year = self._first_number(self._strip_labels(got[2]), 1900, 2100)
        oldest = time.localtime().tm_year - 100
        newest = time.localtime().tm_year - 18
        ok = 1 <= month <= 12 and 1 <= day <= 31 and oldest <= year <= newest
        return ok, (month, day, year)

    def _fill_birthday(self, page: Page) -> bool:
        """逐个字段选择，直到回读显示的三项合法且成年。

        受限于页面实现（自定义下拉、Confirm 在未成年时也是蓝色的），只能以
        "显示值"为准：Month 显示 December、Year 显示 2026 这种默认值必须被改掉。
        """
        month, day, year = self._pick_birthday()
        kinds = ("month", "day", "year")
        wanted = (month, day, year)
        for attempt in range(3):
            combos = self._birthday_locators(self._scope(page))
            if any(combo is None for combo in combos):
                return False
            for index, value in enumerate(wanted):
                for strategy in ("keyboard", "point", "native", "typeahead"):
                    combo = self._birthday_locators(self._scope(page))[index]
                    if combo is None:
                        break
                    self._select_option(page, combo, value, kinds[index], strategy)
                    page.wait_for_timeout(200)
                    shown = self._read_birthday(self._scope(page))
                    text = shown[index] if index < len(shown) else ""
                    if self._field_ok(kinds[index], text, value):
                        self._say(f"[profile] {kinds[index]} 已选 -> {text}（{strategy}）")
                        break
            ok, actual = self._birthday_values(page)
            if ok:
                self._say(f"[profile] 生日已填 {actual[0]:02d}/{actual[1]:02d}/{actual[2]}")
                return True
            self._say(f"[profile] 第{attempt + 1}轮后仍不合法：{actual}")
        return False

    def _field_ok(self, kind: str, shown: str, value: str) -> bool:
        """单字段校验：显示值是否等于期望值。"""
        text = self._strip_labels(shown or "")
        if kind == "month":
            want = MONTHS.index(value) + 1 if value in MONTHS else 0
            return self._first_month(text) == want
        if kind == "day":
            return self._first_number(text, 1, 31) == int(value)
        return self._first_number(text, 1900, 2100) == int(value)

    def _fill_name(self, page: Page) -> bool:
        first, last = self._pick_name()
        scope = self._scope(page)
        field_first = ops.first_visible(scope, ops.FIRST_NAME)
        field_last = ops.first_visible(scope, ops.LAST_NAME)
        if field_first is None or field_last is None:
            return False
        ok_first = (
            True
            if field_first.input_value()
            else ops.type_verified(page, field_first, first, rounds=2, log=self.log)
        )
        ok_last = (
            True
            if field_last.input_value()
            else ops.type_verified(page, field_last, last, rounds=2, log=self.log)
        )
        self._say(f"[profile] 姓名 {first} {last}")
        return ok_first and ok_last

    def _confirm_enabled(self, page: Page) -> bool:
        """表单自带校验：Confirm 变蓝可用就说明必填项齐了（比读回文本可靠）。"""
        scope = self._scope(page)
        button = ops.button_matching(scope, ops.CONFIRM_RE)
        return button is not None and button.is_enabled()

    def _confirm(self, page: Page) -> bool:
        scope = self._scope(page)
        button = ops.button_matching(scope, ops.CONFIRM_RE)
        if button is None or not button.is_enabled():
            return False
        ops.click_human(page, button)
        page.wait_for_timeout(4500)
        return True

    def _pick_name(self) -> tuple[str, str]:
        """随机取名，并在本次运行内避免重复。"""
        for _ in range(50):
            candidate = (random.choice(GIVEN_NAMES), random.choice(FAMILY_NAMES))
            if candidate not in self._used_names:
                self._used_names.add(candidate)
                return candidate
        return random.choice(GIVEN_NAMES), random.choice(FAMILY_NAMES)

    def _pick_birthday(self) -> tuple[str, str, str]:
        """生成一个确定成年的生日（20–40 岁），日期对该月合法。

        绝不允许出现未成年：年份按当前年份回推，且最后提交前还会再校验一次。
        """
        import calendar  # noqa: PLC0415

        today = time.localtime()
        age = random.randint(20, 40)
        year = today.tm_year - age
        month_index = random.randint(1, 12)
        day = random.randint(1, calendar.monthrange(year, month_index)[1])
        month_name = MONTHS[month_index - 1]
        self._say(f"[profile] 目标生日 {year}-{month_index:02d}-{day:02d}（{age} 岁）")
        return month_name, str(day), str(year)

    @staticmethod
    def _option_candidates(kind: str, value: str) -> list[str]:
        """同一个日期值在不同语言下的写法（英文名 / N月 / N日 / 纯数字）。"""
        out = [value]
        if kind in ("month",) and value in MONTHS:
            index = MONTHS.index(value) + 1
            out += [
                f"{index}月",
                f"{index:02d}月",
                f"{index} 月",
                CN_MONTHS[index - 1],
                str(index),
                f"{index:02d}",
            ]
        elif kind == "day":
            out += [f"{int(value)}日", f"{int(value):02d}日", f" {int(value)} "]
        return out

    @staticmethod
    def _month_number(text: str) -> int:
        raw = (text or "").strip()
        low = raw.lower()
        for index, name in enumerate(MONTHS, 1):
            if low.startswith(name.lower()):
                return index
        for index, name in enumerate(CN_MONTHS, 1):
            if name in raw:
                return index
        digits = re.sub(r"\D", "", raw)
        return int(digits) if digits else 0

    @staticmethod
    def _strip_labels(text: str) -> str:
        """控件文本常混着 Month/Day/Year 之类的标签，先剥掉再解析。"""
        cleaned = re.sub("(?:Month|Day|Year)|月份|日期|年份|[月日]", " ", text or "", flags=re.I)
        return " ".join(cleaned.split())

    @classmethod
    def _digits_in(cls, text: str, low: int, high: int) -> int:
        for chunk in re.findall(r"\d+", cls._strip_labels(text)):
            value = int(chunk)
            if low <= value <= high:
                return value
        return 0

    EN_MONTHS = MONTHS

    @classmethod
    def _first_month(cls, text: str) -> int:
        """取文本中最靠前的月份名/月份数字。"""
        for index, name in enumerate(cls.EN_MONTHS, 1):
            pos = text.lower().find(name.lower())
            if pos >= 0:
                return index
        for index, name in enumerate(CN_MONTHS, 1):
            pos = text.find(name)
            if pos >= 0:
                return index
        for chunk in re.findall(r"\d+", text[:60]):
            value = int(chunk)
            if 1 <= value <= 12:
                return value
        return 0

    @classmethod
    def _first_number(cls, text: str, low: int, high: int) -> int:
        for chunk in re.findall(r"\d+", text[:60]):
            value = int(chunk)
            if low <= value <= high:
                return value
        return 0

    def _select_by_keyboard(self, page: Page, index: int) -> bool:
        """键盘在已展开的下拉里移动：Home + index 次下箭头 + Enter。"""
        try:
            page.wait_for_timeout(150)
            page.keyboard.press("Home")
            page.wait_for_timeout(80)
            for _ in range(max(0, index)):
                page.keyboard.press("ArrowDown")
                page.wait_for_timeout(25)
            page.wait_for_timeout(120)
            page.keyboard.press("Enter")
            page.wait_for_timeout(250)
            return True
        except Exception:  # noqa: BLE001
            return False

    @staticmethod
    def _index_for(kind: str, value: str) -> int:
        """下拉列表里的下标（用于 Home + N×↓ + Enter 的键盘选择）。"""
        if kind == "month" and value in MONTHS:
            return MONTHS.index(value)
        if kind == "day":
            return max(0, int(value) - 1)
        if kind == "year":
            return max(0, time.localtime().tm_year - int(value))
        return 0

    def _open_dropdown(self, page: Page, combo: Locator) -> bool:
        """打开下拉：先 Esc 关掉残留弹层，再点击（失败则 JS 点击）。"""
        with contextlib.suppress(Exception):
            page.keyboard.press("Escape")
            page.wait_for_timeout(120)
        with contextlib.suppress(Exception):
            combo.scroll_into_view_if_needed(timeout=1500)
        try:
            combo.click(timeout=3000)
            page.wait_for_timeout(350)
            return True
        except Exception:  # noqa: BLE001
            pass
        try:
            combo.evaluate("el => el.click()")
            page.wait_for_timeout(350)
            return True
        except Exception:  # noqa: BLE001
            return False

    def _select_option(
        self,
        page: Page,
        combo: Locator,
        value: str,
        kind: str = "generic",
        strategy: str = "point",
    ) -> bool:
        """打开下拉并选择。keyboard=语言无关的下标导航；point=坐标点击。"""
        if not self._open_dropdown(page, combo):
            return False
        candidates = self._option_candidates(kind, value)
        ok = False
        if strategy == "keyboard":
            ok = self._select_by_keyboard(page, self._index_for(kind, value))
        elif strategy == "point":
            scope = self._scope(page)
            with contextlib.suppress(Exception):
                scope.evaluate(SCROLL_TOP_JS)
            page.wait_for_timeout(150)
            for _ in range(16):
                try:
                    hit = self._scope(page).evaluate(FIND_OPTION_JS, candidates)
                except Exception:  # noqa: BLE001
                    break
                if isinstance(hit, dict) and "x" in hit:
                    page.mouse.move(hit["x"], hit["y"], steps=4)
                    page.wait_for_timeout(80)
                    page.mouse.click(hit["x"], hit["y"])
                    page.wait_for_timeout(250)
                    ok = True
                    break
                if not (isinstance(hit, dict) and hit.get("scrolled")):
                    break
                page.wait_for_timeout(120)
        elif strategy == "native":
            try:
                element = combo
                if element.evaluate("el => el.tagName") != "SELECT":
                    inner = combo.locator("select")
                    element = inner.first if inner.count() else combo
                if element.evaluate("el => el.tagName") == "SELECT":
                    for label in candidates:
                        try:
                            element.select_option(label=label, timeout=1200)
                            ok = True
                            break
                        except Exception:  # noqa: BLE001
                            continue
                    if not ok:
                        try:
                            element.select_option(index=self._index_for(kind, value), timeout=1200)
                            ok = True
                        except Exception:  # noqa: BLE001
                            ok = False
            except Exception:  # noqa: BLE001
                ok = False
        elif strategy in ("typeahead", "type"):
            try:
                page.keyboard.press("Control+A")
                page.keyboard.press("Backspace")
                for char in value:
                    page.keyboard.type(char, delay=70)
                    page.wait_for_timeout(100)
                page.wait_for_timeout(350)
                page.keyboard.press("Enter")
                page.wait_for_timeout(250)
                ok = True
            except Exception:  # noqa: BLE001
                ok = False
        with contextlib.suppress(Exception):
            page.keyboard.press("Escape")
            page.wait_for_timeout(120)
        return ok

    def _read_birthday(self, scope: Scope) -> list[str]:
        try:
            result: Any = scope.evaluate(
                READ_BIRTHDAY_JS, {k: list(v) for k, v in ops.BIRTH_FIELDS.items()}
            )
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
            if ops.KYC_RE.search(text):
                return self._outcome("kyc", text)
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
    def run(self, page: Page, *, navigate: bool = True, mode: str = "full") -> Outcome:
        """跑一次流程。

        mode=register  只注册：走到资料页提交完（或提示账号已建好）就停，
                       不追求进入聊天页；结果状态 created / waitlist / usable。
        mode=activate  只激活：用已有邮箱 OTP 登录，走完同意页并进聊天页。
        mode=full      注册 + 激活：注册成功后接着登录验证到聊天页。
        """
        self._t0 = time.monotonic()
        self._stage_no = 0
        started = self._t0
        self._stage(f"准备收信邮箱（{self.email or '待分配'}）")
        mailbox = self._mailbox()
        try:
            mailbox.connect()
        except Exception as exc:  # noqa: BLE001
            self._say(f"[mail] 连接失败：{exc}")
            log_failure("mail", "connect", email=self.email, detail=str(exc))
            return self._outcome("failed", str(exc))

        try:
            self._stage("打开页面 / 过验证 / 等登录表单")
            if navigate and not self.open_target(page):
                shot = ops.screenshot(page, "no_form")
                log_failure("open", "no_login_form", email=self.email)
                return self._outcome("failed", "登录表单没出来", str(shot) if shot else "")

            self._stage("填邮箱并提交")
            ok, watermark = self.submit_email(page, mailbox)
            if not ok:
                shot = ops.screenshot(page, "no_code_page")
                log_failure("email", "code_page", email=self.email)
                return self._outcome("failed", "没进验证码页", str(shot) if shot else "")

            self._stage("等待邮件并填验证码")
            if not self.submit_code(page, mailbox, watermark):
                shot = ops.screenshot(page, "no_code")
                log_failure("code", "code_missing", email=self.email)
                return self._outcome("timeout", "没收到/填不进验证码", str(shot) if shot else "")

            self._stage("资料页（姓名 / 生日 / 确认）")
            stage = self.handle_profile(page)
            if stage == "risk" and self.via:
                shot = ops.screenshot(page, "risk_new_account")
                stage = self.recover_after_risk(page, mailbox)
                if stage == "risk":
                    shot2 = ops.screenshot(page, "risk_after_recover")
                    log_failure("profile", "risk_control", email=self.email)
                    return self._outcome(
                        "risk",
                        "服务端拒绝新建账号（风控，恢复后仍失败）",
                        str(shot2 or shot) if (shot2 or shot) else "",
                    )
            if stage == "failed":
                shot = ops.screenshot(page, "profile_fail")
                return self._outcome("failed", "资料页没填成", str(shot) if shot else "")
            if stage == "kyc":
                shot = ops.screenshot(page, "kyc_checkpoint")
                log_failure("profile", "kyc", email=self.email)
                return self._outcome(
                    "kyc",
                    "出现真人检查点（Confirm you're human / 自拍）",
                    str(shot) if shot else "",
                )
            if stage == "risk":
                shot = ops.screenshot(page, "risk_new_account")
                log_failure("profile", "risk_control", email=self.email)
                return self._outcome(
                    "risk", "服务端拒绝新建账号（风控）", str(shot) if shot else ""
                )

            if mode == "register":
                state = {
                    "created": "created",
                    "usable": "usable",
                    "waitlist": "waitlist",
                    "risk": "risk",
                    "kyc": "kyc",
                    "failed": "failed",
                }.get(stage, "unknown")
                shot = ops.screenshot(page, f"reg_{state}")
                outcome = self._outcome(
                    state, f"注册阶段结束（{stage}）", str(shot) if shot else ""
                )
                self._say(f"[result] {outcome.state}（{time.monotonic() - started:.0f}s）")
                return outcome

            self._stage("同意条款 / 进入 App")
            self.accept_consent(page, timeout=30 if mode == "full" else 90)
            self._stage("验证聊天页可用性")
            try:
                outcome = self.verify_app(
                    page,
                    settle=10 if mode == "full" else 25,
                    timeout=40 if mode == "full" else 150,
                )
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
            mailbox.close()


def verify_existing(
    page: Page,
    log: Callable[[str], None] = print,
    via: str = "",
    site: str = "shifter",
) -> Outcome:
    """只复核现有会话：打开 /access，看是能聊天、候补名单，还是报错。"""
    access = proxy_url(ACCESS_URL, via, site) if via else ACCESS_URL
    log(f"[verify] 打开 {access[:100]}" + (f"（网页代理出口 {via}）" if via else ""))
    page.goto(access, wait_until="domcontentloaded", timeout=90_000)
    page.wait_for_timeout(4000)
    deadline = time.monotonic() + 120
    text = ""
    risk_since: float | None = None
    while time.monotonic() < deadline:
        scope = ops.current_scope(page)
        text = ops.text_of(scope) or text
        if ops.KYC_RE.search(text):
            return Outcome(state="kyc", detail=text[:300], steps=["verify"])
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
