"""musekit — 结果存储（账号 / 候补名单 / 失败记录）。

License: CC BY-NC-SA 4.0 (non-commercial, share-alike); see LICENSE.

要点：
  * 写入用"锁文件 + 原子替换"，多进程并发也不会互相覆盖；
  * 按邮箱去重（重复登录只更新原记录，不会写出两条）；
  * 失败单独记 jsonl，包含原因与截图，方便回看风控时间线。
"""

from __future__ import annotations

import contextlib
import json
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, TypeAlias

from .config import DATA_DIR, ensure_dirs

Record: TypeAlias = dict[str, Any]


@contextmanager
def _locked(path: Path, timeout: float = 20.0) -> Iterator[None]:
    """极简跨进程锁：用 O_CREAT|O_EXCL 建锁文件，超时视为陈旧锁。"""
    lock = path.with_name(path.name + ".lock")
    deadline = time.monotonic() + timeout
    handle: int | None = None
    while handle is None:
        try:
            handle = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            if time.monotonic() > deadline:
                with contextlib.suppress(OSError):
                    lock.unlink()
                deadline = time.monotonic() + timeout
                continue
            time.sleep(0.05)
    try:
        yield
    finally:
        os.close(handle)
        with contextlib.suppress(OSError):
            lock.unlink()


def _read_list(path: Path) -> list[Record]:
    if not path.exists():
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(payload, list):
        return []
    return [row for row in payload if isinstance(row, dict)]


def _write_list(path: Path, rows: list[Record]) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def save_record(bucket: str, record: Record) -> tuple[Path, int, bool]:
    """把一条账号记录写进 data/<bucket>.json。

    返回 (文件路径, 当前条数, 是否新增)。同一邮箱会把旧记录覆盖更新。
    """
    ensure_dirs()
    path = DATA_DIR / f"{bucket}.json"
    email = str(record.get("email", "")).lower()
    with _locked(path):
        rows = _read_list(path)
        for index, row in enumerate(rows):
            if str(row.get("email", "")).lower() == email:
                rows[index] = {**row, **record}
                _write_list(path, rows)
                return path, len(rows), False
        rows.append(record)
        _write_list(path, rows)
        return path, len(rows), True


def log_failure(
    stage: str,
    reason: str,
    *,
    email: str = "",
    detail: str = "",
    extra: Record | None = None,
) -> Path:
    """失败/风控写 jsonl，一行一件事，方便 `type` 或 jq 看时间线。"""
    ensure_dirs()
    path = DATA_DIR / "failures.jsonl"
    row: Record = {
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "stage": stage,
        "reason": reason,
        "email": email,
        "detail": detail[:400],
        **(extra or {}),
    }
    with _locked(path), path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    return path


def load_records(bucket: str) -> list[Record]:
    return _read_list(DATA_DIR / f"{bucket}.json")


def find_record(
    email: str, buckets: tuple[str, ...] = ("accounts", "waitlist", "registered", "mailboxes")
) -> Record | None:
    """合并各桶里同一邮箱的记录（accounts 里没 mailbox_id 时从 mailboxes 补上）。"""
    merged: Record | None = None
    for bucket in buckets:
        for row in load_records(bucket):
            if str(row.get("email", "")).lower() != email.lower():
                continue
            if merged is None:
                merged = {**row, "bucket": bucket}
                continue
            for key, value in row.items():
                if not merged.get(key) and value:
                    merged[key] = value
    return merged


def forget_email(
    email: str,
    buckets: tuple[str, ...] = ("accounts", "waitlist", "registered", "mailboxes", "verify"),
) -> dict[str, int]:
    """从各个 bucket 里删除某个邮箱，返回 {bucket: 删除条数}。"""
    removed: dict[str, int] = {}
    for bucket in buckets:
        path = DATA_DIR / f"{bucket}.json"
        with _locked(path):
            rows = _read_list(path)
            kept = [r for r in rows if str(r.get("email", "")).lower() != email.lower()]
            if len(kept) != len(rows):
                _write_list(path, kept)
            removed[bucket] = len(rows) - len(kept)
    return removed
