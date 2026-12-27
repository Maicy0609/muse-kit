"""musekit — 浏览器会话（指纹 profile 或普通 Chrome 配置目录）。

License: CC BY-NC-SA 4.0 (non-commercial, share-alike); see LICENSE.

设计取舍：只用 Playwright 的持久化 context，不再走 CDP / 商业指纹浏览器的本地 API。
理由很实际——CDP 端口会撞号（本机 9333 被远程桌面软件占了），而且那种接口
一旦客户端升级就会变；持久化 context 只要 Chrome 不变就稳定。

指纹能力来自外部依赖 tiny-py-fpbroser（Apache-2.0，仅 import 使用、不随本仓库分发）：
每个 profile 的语言/时区/经纬度按当前出口 IP 生成，另有 Canvas/WebGL/Audio 噪声、
语音列表、媒体设备与字体隐藏。没装这个依赖时自动退化成普通配置目录。
"""

from __future__ import annotations

import contextlib
import json
import pathlib
import sys
from dataclasses import dataclass
from typing import Any, NamedTuple

from playwright.sync_api import BrowserContext, Page, Playwright

from .config import PROFILE_DIR, Settings
from .netip import detect_proxy

Profile = dict[str, Any]

# 浏览器语言/时区要跟"网页实际出口"一致；走网页代理时出口是 shifter 的地区，
# 不是本机 IP，否则会出现"美国 IP + 日语浏览器"这种自相矛盾的指纹。
REGION_LOCALE: dict[str, tuple[str, str]] = {
    "us": ("en-US", "America/New_York"),
    "ca": ("en-CA", "America/Toronto"),
    "gb": ("en-GB", "Europe/London"),
    "uk": ("en-GB", "Europe/London"),
    "au": ("en-AU", "Australia/Sydney"),
    "de": ("de-DE", "Europe/Berlin"),
    "fr": ("fr-FR", "Europe/Paris"),
    "jp": ("ja-JP", "Asia/Tokyo"),
    "kr": ("ko-KR", "Asia/Seoul"),
    "sg": ("en-SG", "Asia/Singapore"),
    "tw": ("zh-TW", "Asia/Taipei"),
    "hk": ("zh-HK", "Asia/Hong_Kong"),
    "mo": ("zh-MO", "Asia/Macau"),
    "cn": ("zh-CN", "Asia/Shanghai"),
}


class FpModules(NamedTuple):
    """tiny-py-fpbroser 的扁平模块（外部依赖，只能是 Any）。"""

    config: Any
    init: Any
    profiles: Any
    accept_language: Any
    find_browser: Any
    system_pac: Any


@dataclass(slots=True)
class Session:
    ctx: BrowserContext
    page: Page
    profile: str  # profile 名字（账号记录里会存下来，便于以后复用会话）
    fingerprinted: bool
    meta: dict[str, Any]

    def close(self) -> None:
        # 比特浏览器的窗口要通过它的本地 API 关（否则窗口还占额度）
        pid = self.meta.get("bitbrowser_id")
        if pid:
            from . import bitbrowser

            bitbrowser.close_profile(str(pid))
        # 优雅关闭，cookie / localStorage 才会落盘
        with contextlib.suppress(Exception):
            self.ctx.close()


def _fp_modules(src: str) -> FpModules | None:
    """把 tiny-py-fpbroser 的扁平模块导进来；不存在就返回 None。"""
    if not src:
        return None
    path = pathlib.Path(src)
    if not path.is_dir():
        return None
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))
    try:
        # 外部扁平模块，只能在 sys.path 调整之后导入
        import config as fpconfig
        import fingerprint as fpinit
        import profiles as fpprofiles
        from browser import accept_language, find_browser, system_pac
    except Exception:  # noqa: BLE001 - 可选依赖，坏了就走普通模式
        return None
    return FpModules(fpconfig, fpinit, fpprofiles, accept_language, find_browser, system_pac)


def apply_region(profile: Profile, region: str) -> Profile:
    """把 profile 的语言/时区改成目标地区；region 为空则不动。"""
    entry = REGION_LOCALE.get(region.strip().lower())
    if entry is None:
        return profile
    locale, timezone_id = entry
    browser = profile.setdefault("browser", {})
    base = locale.split("-")[0]
    languages = [locale, base] + (["en-US", "en"] if base != "en" else [])
    browser["locale"] = locale
    browser["timezone_id"] = timezone_id
    browser["languages"] = languages
    return profile


def ensure_fp_profile(src: str, name: str, region: str = "") -> Profile | None:
    """取指纹 profile：同名文件在就复用（会话也留着），否则按出口 IP 新建。"""
    modules = _fp_modules(src)
    if modules is None:
        return None
    safe = modules.profiles.safe_name(name)
    target = modules.config.PROFILE_DIR / f"{safe}.json"
    if target.exists():
        profile: Profile = json.loads(target.read_text(encoding="utf-8"))
        modules.profiles.upgrade_profile(target, profile)  # 补齐后续版本新增的字段
        if region:
            apply_region(profile, region)
            modules.profiles.save_profile(target, profile)
        return profile
    path, created = modules.profiles.create_profile()
    if path != target:
        target.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
        path.unlink(missing_ok=True)
        created["name"] = safe
        apply_region(created, region)
        modules.profiles.save_profile(target, created)
    return dict(created)


def _fix_downloads(ctx: BrowserContext) -> None:
    """修正 Playwright 的下载行为：默认会把文件存成 GUID 临时名（没扩展名）。

    用 CDP 覆盖成 Chrome 原生行为——保留原始文件名，存到系统「下载」目录。
    """
    target = pathlib.Path.home() / "Downloads"
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError:
        return
    browser = ctx.browser
    if browser is None:
        return
    try:
        cdp = browser.new_browser_cdp_session()
        cdp.send(
            "Browser.setDownloadBehavior",
            {"behavior": "allow", "downloadPath": str(target), "eventsEnabled": False},
        )
        cdp.detach()
    except Exception:  # noqa: BLE001 - 老版本/受限环境没有 CDP 也不影响开窗口
        pass


def _launch_fp(
    pw: Playwright, profile: Profile, settings: Settings, headless: bool
) -> tuple[BrowserContext, dict[str, Any]]:
    modules = _fp_modules(settings.fp_src)
    if modules is None:
        raise RuntimeError("指纹模块不可用")
    module_config = modules.config
    data_dir = module_config.DATA_DIR / profile["name"]
    data_dir.mkdir(parents=True, exist_ok=True)
    hidden = modules.init.hidden_fonts(profile["browser"]["locale"])

    proxy = detect_proxy(settings.local_proxy)
    # 有代理/TUN 时收紧 WebRTC，否则 STUN 会把真实地址漏出去
    policy = (
        module_config.WEBRTC_POLICY_PROXIED
        if (proxy or modules.system_pac())
        else module_config.WEBRTC_POLICY_DIRECT
    )
    args = [
        f"--lang={profile['browser']['locale']}",
        "--start-maximized",
        f"--force-webrtc-ip-handling-policy={policy}",
        "--disable-blink-features=AutomationControlled",
        "--disable-search-engine-choice-screen",
    ]
    if proxy:
        args.append(f"--proxy-server=http://{proxy}")

    ctx = pw.chromium.launch_persistent_context(
        str(data_dir),
        executable_path=str(modules.find_browser()),
        headless=headless,
        no_viewport=True,
        locale=profile["browser"]["locale"],
        timezone_id=profile["browser"]["timezone_id"],
        geolocation=profile["browser"]["geolocation"],
        extra_http_headers={
            "Accept-Language": modules.accept_language(profile["browser"]["languages"])
        },
        args=args,
        ignore_default_args=["--enable-automation", "--disable-extensions"],
    )
    ctx.add_init_script(modules.init.build_init_script(profile, hidden))
    _fix_downloads(ctx)
    meta: dict[str, Any] = {
        "profile": profile["name"],
        "country": profile["network"]["country"],
        "city": profile["network"].get("city", ""),
        "locale": profile["browser"]["locale"],
        "timezone": profile["browser"]["timezone_id"],
        "webrtc": policy,
        "proxy": proxy or "tun/direct",
    }
    return ctx, meta


def _launch_plain(
    pw: Playwright,
    name: str,
    settings: Settings,
    headless: bool,
    data_dir: pathlib.Path | None = None,
) -> tuple[BrowserContext, dict[str, Any]]:
    """没有指纹模块时的退路：普通持久化配置目录 + 可选本机代理。

    data_dir 用来直接指向一个已有的 Chrome 用户数据目录（比如旧版留下的登录态）。
    """
    data_dir = data_dir or (PROFILE_DIR / name)
    data_dir.mkdir(parents=True, exist_ok=True)
    proxy = detect_proxy(settings.local_proxy)
    args = [
        "--start-maximized",
        "--disable-blink-features=AutomationControlled",
        "--disable-search-engine-choice-screen",
    ]
    if proxy:
        args.append(f"--proxy-server=http://{proxy}")
    ctx = pw.chromium.launch_persistent_context(
        str(data_dir),
        channel="chrome",
        headless=headless,
        no_viewport=True,
        locale="en-US",
        args=args,
    )
    _fix_downloads(ctx)
    meta: dict[str, Any] = {
        "profile": name,
        "proxy": proxy or "tun/direct",
        "fingerprint": False,
    }
    return ctx, meta


def open_session(
    pw: Playwright,
    name: str,
    settings: Settings,
    *,
    headless: bool | None = None,
    data_dir: pathlib.Path | None = None,
    region: str = "",
) -> Session:
    """开一个会话：优先指纹 profile，退路是普通配置目录。

    给了 data_dir 就直接用那个目录（复用旧版留下的登录态），不做指纹注入。
    """
    headless = settings.headless if headless is None else headless

    # 比特浏览器（BitBrowser）后端：记到 profile 名，调本地 API 拿 CDP ws
    if settings.browser_backend == "bitbrowser" and data_dir is None:
        from . import bitbrowser

        pid = bitbrowser.ensure_profile(name, region or "hk")
        info = bitbrowser.open_profile(pid, region=region)
        browser = pw.chromium.connect_over_cdp(info.ws)
        ctx = browser.contexts[0] if browser.contexts else browser.new_context()
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.set_default_timeout(45_000)
        meta: dict[str, Any] = {
            "profile": name,
            "bitbrowser_id": pid,
            "region": region,
            "proxy": "noproxy（网页代理走 shifter）" if region else "noproxy",
        }
        return Session(ctx=ctx, page=page, profile=name, fingerprinted=True, meta=meta)

    profile = None if data_dir is not None else ensure_fp_profile(settings.fp_src, name, region)
    if profile is not None:
        ctx, meta = _launch_fp(pw, profile, settings, headless)
        fingerprinted = True
    else:
        ctx, meta = _launch_plain(pw, name, settings, headless, data_dir)
        fingerprinted = False
    page = ctx.pages[0] if ctx.pages else ctx.new_page()
    page.set_default_timeout(45_000)
    return Session(
        ctx=ctx,
        page=page,
        profile=str(meta["profile"]),
        fingerprinted=fingerprinted,
        meta=meta,
    )


def delete_profile_files(src: str, name: str) -> list[pathlib.Path]:
    """删除 profile 的指纹描述文件与 Chrome 数据目录，返回删掉的东西。"""
    gone: list[pathlib.Path] = []
    plain = PROFILE_DIR / name
    if plain.exists():
        import shutil

        shutil.rmtree(plain, ignore_errors=True)
        gone.append(plain)
    modules = _fp_modules(src)
    if modules is None:
        return gone
    import json as _json
    import shutil

    meta = modules.config.PROFILE_DIR / f"{modules.profiles.safe_name(name)}.json"
    if meta.exists():
        try:
            real_name = _json.loads(meta.read_text(encoding="utf-8")).get("name", name)
        except Exception:  # noqa: BLE001
            real_name = name
        data_dir = modules.config.DATA_DIR / str(real_name)
        if data_dir.exists():
            shutil.rmtree(data_dir, ignore_errors=True)
            gone.append(data_dir)
        meta.unlink(missing_ok=True)
        gone.append(meta)
    return gone
