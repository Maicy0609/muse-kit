"""musekit — 配置与全局常量。

License: CC BY-NC-SA 4.0 (non-commercial, share-alike); see LICENSE.

本模块只做三件事：定位项目目录、读 .env、把散落的环境变量收敛成一个 Settings 对象。
不联网、不导入 playwright，方便被测试单独导入。
"""

from __future__ import annotations

import os
import pathlib
import random
import string
from dataclasses import dataclass, field

PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[2]
DATA_DIR = PROJECT_ROOT / "data"
LOG_DIR = PROJECT_ROOT / "logs"
SHOT_DIR = LOG_DIR / "shots"
PROFILE_DIR = PROJECT_ROOT / "profiles"


def load_env_file(path: pathlib.Path | None = None) -> dict[str, str]:
    """把 .env 读进 os.environ（不覆盖已存在的环境变量），并返回解析出的键值。"""
    env_path = path or (PROJECT_ROOT / ".env")
    parsed: dict[str, str] = {}
    if not env_path.exists():
        return parsed
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip()
        parsed[key] = value
        os.environ.setdefault(key, value)
    return parsed


def _flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name, "")
    if not raw:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(slots=True)
class Settings:
    """运行期配置。所有字段都有安全默认值，缺少邮箱配置时由调用方报错。"""

    gmail_user: str = ""
    gmail_password: str = ""
    mail_domain: str = ""
    local_proxy: str | None = None  # None = 自动探测；"" = 不探测
    fp_src: str = ""
    mail_provider: str = "imap"  # imap | vmail
    vmail_api_key: str = ""
    vmail_base: str = "https://mail.rechicy.ccwu.cc"
    vmail_domain: str = ""
    vmail_domains: tuple[str, ...] = ()  # 可选：多个域名轮换（VMAIL_DOMAINS，逗号分隔）
    vmail_local_part: str = ""
    headless: bool = False
    browser_backend: str = "fp"  # fp（tiny-py-fpbroser 指纹目录）| bitbrowser（比特浏览器）
    imap_host: str = "imap.gmail.com"
    imap_port: int = 993
    extra: dict[str, str] = field(default_factory=dict)

    @staticmethod
    def _find_fp_src() -> str:
        """优先环境变量；否则去项目同级目录找 tiny-py-fpbroser（不用改 .env 也能用上指纹）。"""
        env = os.environ.get("FPBROWSER_SRC", "").strip()
        if env:
            return env
        for candidate in (
            PROJECT_ROOT.parent / "tiny-py-fpbroser" / "src",
            PROJECT_ROOT / "vendor" / "tiny-py-fpbroser" / "src",
        ):
            if (candidate / "fingerprint.py").exists():
                return str(candidate)
        return ""

    @classmethod
    def from_env(cls) -> Settings:
        load_env_file()
        proxy_raw = os.environ.get("LOCAL_HTTP_PROXY")
        return cls(
            gmail_user=os.environ.get("GMAIL_USER", "").strip(),
            gmail_password=os.environ.get("GMAIL_APP_PASSWORD", "").replace(" ", ""),
            mail_domain=os.environ.get("MAIL_DOMAIN", "").strip(),
            local_proxy=None if proxy_raw is None else proxy_raw.strip(),
            fp_src=cls._find_fp_src(),
            imap_host=os.environ.get("MAIL_IMAP_HOST", "imap.gmail.com").strip()
            or "imap.gmail.com",
            imap_port=int(os.environ.get("MAIL_IMAP_PORT", "993") or 993),
            mail_provider=(os.environ.get("MAIL_PROVIDER", "imap").strip().lower() or "imap"),
            vmail_api_key=os.environ.get("VMAIL_API_KEY", "").strip(),
            vmail_base=(os.environ.get("VMAIL_BASE", "").strip() or "https://mail.rechicy.ccwu.cc"),
            vmail_domain=os.environ.get("VMAIL_DOMAIN", "").strip(),
            vmail_domains=tuple(
                d.strip() for d in os.environ.get("VMAIL_DOMAINS", "").split(",") if d.strip()
            ),
            vmail_local_part=os.environ.get("VMAIL_LOCAL_PART", "").strip(),
            headless=_flag("MUSEKIT_HEADLESS"),
            browser_backend=(os.environ.get("BROWSER_BACKEND", "fp").strip().lower() or "fp"),
        )

    def ensure_mail(self) -> None:
        """校验当前收信后端需要的凭据（vmail 只看 API Key）。"""
        if self.mail_provider == "vmail":
            if not self.vmail_api_key:
                raise SystemExit("MAIL_PROVIDER=vmail 但缺少 VMAIL_API_KEY")
            return
        missing = [
            k
            for k, v in (
                ("GMAIL_USER", self.gmail_user),
                ("GMAIL_APP_PASSWORD", self.gmail_password),
            )
            if not v
        ]
        if missing:
            raise SystemExit(f"缺少 {', '.join(missing)}；请先按 .env.example 填好 .env")

    def random_address(self) -> str:
        head = random.choice(string.ascii_lowercase)
        head += "".join(random.choices(string.ascii_lowercase + string.digits, k=9))
        domain = self.mail_domain or "example.com"
        return f"{head}@{domain}"


def ensure_dirs() -> None:
    for directory in (DATA_DIR, LOG_DIR, SHOT_DIR, PROFILE_DIR):
        directory.mkdir(parents=True, exist_ok=True)
