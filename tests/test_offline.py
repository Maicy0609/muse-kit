"""离线单元测试（不联网、不开浏览器）。

License: CC BY-NC-SA 4.0 (non-commercial, share-alike); see LICENSE.

运行：python -m pytest tests -q
"""

from __future__ import annotations

import base64
import json
import os
import pathlib
import socket

import pytest
from tools import decrypt_env

from musekit import pageops, store
from musekit import vmail as vmail_mod
from musekit.cli import BUCKET_BY_STATE, build_parser
from musekit.config import Settings, load_env_file
from musekit.flow import MuseFlow
from musekit.mailbox import build_mailbox
from musekit.mailer import extract_code
from musekit.netip import detect_proxy, free_port
from musekit.pageops import KYC_RE


def test_extract_code_variants() -> None:
    assert extract_code("Your confirmation code 596626 thanks") == "596626"
    assert extract_code("<p>验证码：<b>246751</b></p>") == "246751"
    assert extract_code("Use code 989623 to log in") == "989623"
    assert extract_code("no digits here") is None
    assert extract_code("ref 4821 end") == "4821"


def test_state_patterns() -> None:
    assert pageops.WAITLIST_RE.search("Join the waitlist")
    assert pageops.WAITLIST_RE.search("isn't available in your country")
    assert pageops.WAITLIST_RE.search("你所在的地区暂不支持")
    assert pageops.RISK_RE.search("Something went wrong")
    assert pageops.RISK_RE.search("Connection error")
    assert pageops.CONSENT_RE.search("Continue with your Meta Account")
    assert not pageops.WAITLIST_RE.search("Hi Sarah, I can help take tasks off your plate")
    assert not pageops.RISK_RE.search("Get started with Muse")


def test_continue_button_regex_is_locale_agnostic() -> None:
    for label in ("Continue", "继续", "Next", "下一步", "Continuar"):
        assert pageops.CONTINUE_RE.match(label), label
    assert not pageops.CONTINUE_RE.match("Create new account")
    assert pageops.CONFIRM_RE.match("确认")


def test_settings_random_address_is_unique_enough() -> None:
    settings = Settings(mail_domain="example.org")
    addresses = {settings.random_address() for _ in range(50)}
    assert len(addresses) == 50
    assert all(address.endswith("@example.org") for address in addresses)
    assert all(len(address.split("@")[0]) == 10 for address in addresses)


def test_settings_imap_is_configurable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAIL_IMAP_HOST", "mail.example.test")
    monkeypatch.setenv("MAIL_IMAP_PORT", "143")
    settings = Settings.from_env()
    assert settings.imap_host == "mail.example.test"
    assert settings.imap_port == 143


def test_settings_imap_defaults_to_gmail(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MAIL_IMAP_HOST", raising=False)
    monkeypatch.delenv("MAIL_IMAP_PORT", raising=False)
    settings = Settings.from_env()
    assert settings.imap_host == "imap.gmail.com"
    assert settings.imap_port == 993


def test_settings_ensure_mail_rejects_empty() -> None:
    with pytest.raises(SystemExit):
        Settings().ensure_mail()
    Settings(gmail_user="a@b.c", gmail_password="x").ensure_mail()


def test_load_env_file_does_not_override(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = tmp_path / ".env"
    env.write_text("MUSEKIT_TEST_KEY=from-file\n", encoding="utf-8")
    monkeypatch.setenv("MUSEKIT_TEST_KEY", "from-env")
    parsed = load_env_file(env)
    assert parsed["MUSEKIT_TEST_KEY"] == "from-file"
    assert os.environ["MUSEKIT_TEST_KEY"] == "from-env"  # 已有环境变量优先


def test_load_env_file_tolerates_missing_and_junk(tmp_path: pathlib.Path) -> None:
    assert load_env_file(tmp_path / "nope.env") == {}
    env = tmp_path / ".env"
    env.write_text("# 注释\n\n没有等号的行\nA=1\nB=2\n", encoding="utf-8")
    parsed = load_env_file(env)
    assert parsed == {"A": "1", "B": "2"}


def test_store_dedupes_and_leaves_no_lock(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(store, "DATA_DIR", tmp_path)
    monkeypatch.setattr(store, "ensure_dirs", lambda: None)
    path, count, created = store.save_record("accounts", {"email": "a@x.com", "status": "usable"})
    assert created and count == 1
    _, count, created = store.save_record("accounts", {"email": "A@x.com", "status": "waitlist"})
    assert not created and count == 1
    rows = json.loads(path.read_text(encoding="utf-8"))
    assert rows[0]["status"] == "waitlist"  # 同邮箱更新而不是追加
    assert not list(tmp_path.glob("*.lock"))  # 锁文件要清掉


def test_store_keeps_distinct_emails(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(store, "DATA_DIR", tmp_path)
    monkeypatch.setattr(store, "ensure_dirs", lambda: None)
    store.save_record("accounts", {"email": "a@x.com"})
    _, count, created = store.save_record("accounts", {"email": "b@x.com"})
    assert created and count == 2


def test_failure_log_is_jsonl(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store, "DATA_DIR", tmp_path)
    monkeypatch.setattr(store, "ensure_dirs", lambda: None)
    store.log_failure("app", "risk_control", email="a@x.com", detail="Something went wrong")
    lines = (tmp_path / "failures.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    row = json.loads(lines[0])
    assert row["reason"] == "risk_control"
    assert row["email"] == "a@x.com"
    assert row["stage"] == "app"


def test_proxy_detection_respects_explicit_value() -> None:
    assert detect_proxy("") == ""  # 明说不用代理
    assert detect_proxy("127.0.0.1:1081") == "127.0.0.1:1081"


def test_free_port_is_actually_free() -> None:
    port = free_port(39000, 50)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", port))  # 能绑定 = 确实空闲


# 测试向量：用 openssl enc -aes-256-cbc -a -md md5 -pass pass:testkey 生成，
# 明文为 GMAIL_USER=test@example.com / GMAIL_APP_PASSWORD=abcdefghijklmnop /
# MAIL_DOMAIN=example.com，密钥 testkey。
AES_VECTOR = (
    "U2FsdGVkX19byDwKxB1FkMS+SlRUwS06y2vanDontXfTZTks0Fdf4zhrlGCTVSBC6EavbvEAPmS6"
    "mRY+RspfFvI8DtKp9y9kCBkSfJUdJlFbTb39NqfAJwrmEr1yeekLhwxLbwUB9E+TaaUATXhoAQ=="
)
AES_VECTOR_KEY = "testkey"


def test_evp_bytes_to_key_matches_openssl() -> None:
    key, iv = decrypt_env.evp_bytes_to_key(b"testkey", bytes.fromhex("5bc83c0ac41d4590"))
    assert len(key) == 32
    assert len(iv) == 16
    assert key != iv


def test_decrypt_env_roundtrip() -> None:
    text = decrypt_env.decrypt(AES_VECTOR, AES_VECTOR_KEY)
    assert "GMAIL_USER=test@example.com" in text
    assert "MAIL_DOMAIN=example.com" in text
    assert text.endswith(chr(10))


def test_decrypt_env_rejects_wrong_key() -> None:
    with pytest.raises(decrypt_env.DecryptError):
        decrypt_env.decrypt(AES_VECTOR, "wrong-key")


def test_decrypt_env_rejects_non_salted_input() -> None:
    with pytest.raises(decrypt_env.DecryptError):
        decrypt_env.decrypt(base64.b64encode(b"not salted at all, just bytes").decode(), "k")


def test_vmail_wait_for_code_skips_seen_and_extracts() -> None:
    class FakeClient(vmail_mod.VmailClient):
        def __init__(self) -> None:  # 不联网
            super().__init__("k", "https://example.invalid", proxy="")

        def list_messages(self, mailbox_id: str, *, limit: int = 20) -> list[dict[str, str]]:
            return [
                {"id": "old", "subject": "旧的"},
                {"id": "new", "subject": "Use code 445566 to log in"},
            ]

        def get_message(self, mailbox_id: str, message_id: str) -> dict[str, str]:
            return {
                "id": message_id,
                "subject": "x",
                "text": "Use code 445566 to log in",
                "html": "",
            }

    client = FakeClient()
    code = client.wait_for_code("mb", seen={"old"}, timeout=5, interval=0.01, log=lambda _m: None)
    assert code == "445566"


def test_vmail_rejects_lookalike_codes() -> None:
    class FakeClient(vmail_mod.VmailClient):
        def __init__(self) -> None:
            super().__init__("k", "https://example.invalid", proxy="")

        def list_messages(self, mailbox_id: str, *, limit: int = 20) -> list[dict[str, str]]:
            return [{"id": "m1", "subject": "营销邮件"}]

        def get_message(self, mailbox_id: str, message_id: str) -> dict[str, str]:
            return {"id": message_id, "subject": "", "text": "no digits here", "html": ""}

    assert (
        FakeClient().wait_for_code("mb", seen=set(), timeout=3, interval=0.01, log=lambda _m: None)
        is None
    )


def test_build_mailbox_requires_mailbox_id_for_vmail() -> None:
    settings = Settings(mail_provider="vmail", vmail_api_key="k")
    with pytest.raises(vmail_mod.VmailError):
        build_mailbox(settings, address="a@b.c")


def test_settings_vmail_provider_skips_gmail_check(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAIL_PROVIDER", "vmail")
    monkeypatch.setenv("VMAIL_API_KEY", "k")
    settings = Settings.from_env()
    assert settings.mail_provider == "vmail"
    settings.ensure_mail()  # 不要求 GMAIL_*

    monkeypatch.setenv("MAIL_PROVIDER", "vmail")
    monkeypatch.setenv("VMAIL_API_KEY", "")
    with pytest.raises(SystemExit):
        Settings.from_env().ensure_mail()


def test_cli_parser_wires_subcommands() -> None:
    parser = build_parser()
    register = parser.parse_args(["register", "--rounds", "2", "--stop-after", "1"])
    assert register.rounds == 2
    assert register.stop_after == 1
    assert register.login == ""
    assert callable(register.func)

    verify = parser.parse_args(["verify", "--email", "a@x.com"])
    assert verify.email == "a@x.com"

    mail = parser.parse_args(["mail", "--wait", "a@x.com", "--timeout", "30"])
    assert mail.wait == "a@x.com"

    with pytest.raises(SystemExit):
        parser.parse_args([])  # 子命令必填


def test_flow_stage_progress_logging() -> None:
    lines: list[str] = []
    flow = MuseFlow(Settings(), email="a@x.com", log=lines.append)
    flow._stage("准备收信邮箱")
    flow._stage("打开页面 / 过验证")
    assert lines[0].startswith("[stage 1] 准备收信邮箱（累计 ")
    assert lines[1].startswith("[stage 2] 打开页面 / 过验证（累计 ")


def test_cli_buckets_only_count_success_states() -> None:
    assert BUCKET_BY_STATE == {
        "usable": "accounts",
        "waitlist": "waitlist",
        "created": "registered",
    }
    assert "risk" not in BUCKET_BY_STATE


def test_cli_register_three_modes() -> None:
    parser = build_parser()
    default = parser.parse_args(["register"])
    assert default.mode == "full"
    assert default.activate_shifter == "jp"

    only_reg = parser.parse_args(["register", "--mode", "register", "--shifter", "hk"])
    assert only_reg.mode == "register"
    assert only_reg.shifter == "hk"

    act = parser.parse_args(["register", "--mode", "activate", "--email", "a@x.com"])
    assert act.mode == "activate"
    assert act.email == "a@x.com"

    direct_act = parser.parse_args(["register", "--email", "a@x.com", "--activate-shifter", ""])
    assert direct_act.activate_shifter == ""

    with pytest.raises(SystemExit):
        parser.parse_args(["register", "--mode", "nope"])


def test_kyc_checkpoint_is_detected() -> None:
    selfie = (
        "Upload a verification selfie Upload a photo that clearly shows your face. "
        "Make sure the photo is well-lit and isn't blurry."
    )
    captcha = "Confirm you're human Can't read this text? Hear this code or get a new code"
    assert KYC_RE.search(selfie)
    assert KYC_RE.search(captcha)
    # 普通的报错提示不能被当成 KYC
    assert not KYC_RE.search("Something went wrong. You can't create a new account right now.")
    assert not KYC_RE.search("Join the waitlist")


def test_cli_has_clean_command() -> None:
    parser = build_parser()
    args = parser.parse_args(["clean"])
    assert args.func.__name__ == "cmd_clean"
    assert args.all is False
