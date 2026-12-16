"""
نگهبان دیسک برای هاست‌هایی که df سهمیه‌ی واقعی رو نشون نمی‌ده (Hostless: df می‌گه ۲۰۰ گیگ
آزاده، ولی سهمیه‌ی کانتینر حدود ۵۱۲ مگه و رد شدن ازش کانتینر رو ری‌استارت می‌کنه).

DiskBudget(root, budget_mb, margin_mb): مصرف فعلی root (بدون پوشه‌ی job) یه بار اول کار
اندازه گرفته می‌شه؛ بعد هر ثانیه فقط حجم پوشه‌ی job چک می‌شه (سبک). exceeded(job_bytes) یعنی
base + job_bytes > budget - margin. budget_mb <= 0 = خاموش.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Optional


def dir_bytes(root, exclude: Optional[Path] = None) -> int:
    total = 0
    ex = None
    if exclude is not None:
        try:
            ex = os.path.realpath(exclude)
        except OSError:
            ex = None
    stack = [str(root)]
    while stack:
        d = stack.pop()
        if ex and os.path.realpath(d) == ex:
            continue
        try:
            with os.scandir(d) as it:
                for e in it:
                    try:
                        if e.is_symlink():
                            continue
                        if e.is_dir(follow_symlinks=False):
                            stack.append(e.path)
                        elif e.is_file(follow_symlinks=False):
                            total += e.stat(follow_symlinks=False).st_blocks * 512
                    except OSError:
                        continue
        except OSError:
            continue
    return total


class DiskBudget:
    def __init__(self, root, budget_mb: int, margin_mb: int = 40, job_dir: Optional[Path] = None):
        self.enabled = bool(budget_mb and budget_mb > 0 and root and Path(root).exists())
        self.limit = max(0, int(budget_mb) - int(margin_mb)) * 1024 * 1024
        self.base = dir_bytes(root, exclude=job_dir) if self.enabled else 0

    def room_bytes(self) -> Optional[int]:
        return max(0, self.limit - self.base) if self.enabled else None

    def exceeded(self, job_bytes: int) -> bool:
        return self.enabled and self.base + job_bytes > self.limit


def budget_from_settings(settings, job_dir: Optional[Path] = None) -> DiskBudget:
    budget = int(getattr(settings, "DISK_BUDGET_MB", 0) or 0)
    root = getattr(settings, "DISK_BUDGET_ROOT", "") or str(Path(getattr(settings, "TEMP_DIR", "/tmp")).parent)
    return DiskBudget(root, budget, int(getattr(settings, "DISK_MARGIN_MB", 40) or 40), job_dir=job_dir)
