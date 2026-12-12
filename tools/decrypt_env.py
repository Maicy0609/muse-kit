#!/usr/bin/env python3
"""从 matools.com/encrypt 之类的 AES 密文还原 `.env`。

License: CC BY-NC-SA 4.0 (non-commercial, share-alike); see LICENSE.

密文格式：CryptoJS / OpenSSL `Salted__` 兼容
    base64( "Salted__" + salt[8] + AES-256-CBC(PKCS7 填充) )
    密钥派生：EVP_BytesToKey(MD5, salt, 1 轮) -> key 32B + iv 16B

设计原则（配合 agent 使用）：
  * 密钥只从环境变量、文件或交互输入读取，**不接受命令行明文**（避免进 ps / shell 历史）；
  * 明文只写进目标文件，**不打印**；输出里只列键名；
  * 写入后把权限收紧到 0600（POSIX）。

用法：
    python tools/decrypt_env.py --ciphertext-file ct.txt --key-env MUSE_ENV_KEY
    python tools/decrypt_env.py --ciphertext "U2FsdGVk..." --key-file key.txt --out .env
    python tools/decrypt_env.py --ciphertext-file ct.txt --prompt
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import os
import pathlib
import subprocess
import sys
import tempfile

MAGIC = b"Salted__"
KEY_LEN = 32
IV_LEN = 16


class DecryptError(RuntimeError):
    """密文/密钥不匹配、格式不对或缺少后端时抛出。"""


def evp_bytes_to_key(password: bytes, salt: bytes) -> tuple[bytes, bytes]:
    """OpenSSL EVP_BytesToKey（MD5、1 轮），CryptoJS 用的就是这套。"""
    material = b""
    digest = b""
    while len(material) < KEY_LEN + IV_LEN:
        digest = hashlib.md5(digest + password + salt).digest()
        material += digest
    return material[:KEY_LEN], material[KEY_LEN : KEY_LEN + IV_LEN]


def _split_salted(blob: bytes) -> tuple[bytes, bytes]:
    if len(blob) < len(MAGIC) + 8 + 16:
        raise DecryptError("密文太短或不是 Salted__ 格式")
    if not blob.startswith(MAGIC):
        raise DecryptError("缺少 Salted__ 前缀：这不是 CryptoJS/OpenSSL 盐化格式")
    return blob[8:16], blob[16:]


def _unpad(data: bytes) -> bytes:
    if not data:
        raise DecryptError("解密结果为空")
    pad = data[-1]
    if not 1 <= pad <= 16 or data[-pad:] != bytes([pad]) * pad:
        raise DecryptError("填充校验失败：密钥不对")
    return data[:-pad]


def _decrypt_with_cryptography(password: bytes, blob: bytes) -> bytes:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes  # noqa: PLC0415

    salt, body = _split_salted(blob)
    key, iv = evp_bytes_to_key(password, salt)
    decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    return _unpad(decryptor.update(body) + decryptor.finalize())


def _decrypt_with_openssl(password: bytes, blob: bytes) -> bytes:
    """没有 cryptography 时退回 openssl 二进制；密钥经 stdin 传入，不进 argv。"""
    with tempfile.NamedTemporaryFile(suffix=".bin", delete=False) as handle:
        handle.write(blob)
        cipher_path = handle.name
    try:
        result = subprocess.run(
            [
                "openssl",
                "enc",
                "-d",
                "-aes-256-cbc",
                "-md",
                "md5",
                "-pass",
                "stdin",
                "-in",
                cipher_path,
            ],
            input=password + b"\n",
            capture_output=True,
            check=False,
        )
    except FileNotFoundError as exc:
        raise DecryptError("既没有 cryptography 模块，也没有 openssl 命令") from exc
    finally:
        pathlib.Path(cipher_path).unlink(missing_ok=True)
    if result.returncode != 0 or not result.stdout:
        raise DecryptError("openssl 解密失败：密钥不对或密文损坏")
    return result.stdout


def decrypt(ciphertext: str, password: str) -> str:
    """解出 .env 明文。两个后端都没有时给出安装提示。"""
    raw = ciphertext.strip()
    try:
        blob = base64.b64decode(raw, validate=False)
    except ValueError as exc:
        raise DecryptError(f"密文不是合法 base64：{exc}") from exc
    key = password.encode("utf-8")
    try:
        plain = _decrypt_with_cryptography(key, blob)
    except ImportError:
        plain = _decrypt_with_openssl(key, blob)
    text = plain.decode("utf-8")
    if "\x00" in text:
        raise DecryptError("解密结果含空字节，密钥可能不对")
    return text if text.endswith("\n") else text + "\n"


def _read_text(args: argparse.Namespace) -> str:
    if args.ciphertext:
        return str(args.ciphertext)
    if args.ciphertext_file:
        return pathlib.Path(args.ciphertext_file).read_text(encoding="utf-8")
    if sys.stdin.isatty():
        raise SystemExit("没有密文：用 --ciphertext / --ciphertext-file，或从 stdin 管道输入")
    return sys.stdin.read()


def _read_key(args: argparse.Namespace) -> str:
    if args.key_env:
        value = os.environ.get(args.key_env, "")
        if not value:
            raise SystemExit(f"环境变量 {args.key_env} 为空")
        return value
    if args.key_file:
        return pathlib.Path(args.key_file).read_text(encoding="utf-8").strip()
    if args.prompt:
        import getpass  # noqa: PLC0415

        return getpass.getpass("AES 密钥: ")
    raise SystemExit("没有密钥：用 --key-env / --key-file / --prompt（不接受命令行明文）")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="还原 AES(Salted__) 加密的 .env")
    parser.add_argument("--ciphertext", default="", help="密文本体（不推荐：会进 shell 历史）")
    parser.add_argument("--ciphertext-file", default="", help="存密文的文件")
    parser.add_argument("--key-env", default="", help="从这个环境变量读密钥（推荐）")
    parser.add_argument("--key-file", default="", help="从这个文件读密钥")
    parser.add_argument("--prompt", action="store_true", help="交互输入密钥")
    parser.add_argument("--out", default=".env", help="输出文件（默认 .env）")
    parser.add_argument(
        "--print-keys", action="store_true", help="只打印还原出的键名（默认就是只打键名）"
    )
    args = parser.parse_args(argv)

    text = decrypt(_read_text(args), _read_key(args))
    target = pathlib.Path(args.out)
    target.write_text(text, encoding="utf-8", newline="\n")
    if os.name == "posix":
        target.chmod(0o600)

    names = [
        line.split("=", 1)[0].strip()
        for line in text.splitlines()
        if "=" in line and not line.lstrip().startswith("#")
    ]
    print(f"已还原 {len(names)} 个键 -> {target}（权限 0600）")
    print("键名: " + ", ".join(names))
    return 0


if __name__ == "__main__":
    sys.exit(main())
