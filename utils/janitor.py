"""
پایداری: پاک‌سازی فایل‌های موقتِ یتیم و چک فضای آزاد دیسک قبل از دانلود.

- find_orphan_entries: هر زیرپوشه/فایل TEMP_DIR که «جدیدترین» تغییرش بیشتر از
  max_age ثانیه پیش بوده و مال یه job فعال نیست (اسم پوشه‌ها همون job_id‌ـه).
  جدیدترین mtime *کل* درخت پوشه ملاکه، نه mtime خودِ پوشه - فایل .part ای که
  هنوز داره نوشته می‌شه پوشه رو «تازه» نگه می‌داره.
- free_bytes / has_free_space: فضای آزاد واقعی دیسکِ میزبانِ یه مسیر.

خالص و قابل‌تست؛ تسک beat (worker.tasks.sweep_orphan_temp_files) و چک قبل
از دانلود (download_file) مصرفش می‌کنن.
"""
from __future__ import annotations

import os
import shutil
import time
from pathlib import Path
from typing import Iterable, Optional

ORPHAN_MAX_AGE_SECONDS = 45 * 60


def newest_mtime(path: Path) -> float:
    try:
        newest = path.stat().st_mtime
    except OSError:
        return 0.0
    if path.is_dir():
        for root, _dirs, files in os.walk(path):
            for name in files:
                try:
                    newest = max(newest, os.stat(os.path.join(root, name)).st_mtime)
                except OSError:
                    continue
    return newest


def find_orphan_entries(
    root: Path,
    *,
    max_age: float = ORPHAN_MAX_AGE_SECONDS,
    active_job_ids: Iterable[int] = (),
    now: Optional[float] = None,
) -> list[Path]:
    root = Path(root)
    if not root.is_dir():
        return []
    now = time.time() if now is None else now
    active = {str(i) for i in active_job_ids}
    out = []
    for entry in root.iterdir():
        if entry.name in active:
            continue
        if now - newest_mtime(entry) > max_age:
            out.append(entry)
    return out


def remove_entries(entries: Iterable[Path]) -> tuple[int, int]:
    """(تعداد حذف‌شده، بایت آزادشده)"""
    removed, freed = 0, 0
    for entry in entries:
        try:
            if entry.is_symlink():
                # پوشه‌ی RAM‌دیسکِ job بزرگسال (TEMP_DIR/<job> -> /dev/shm/nn-adult/<job>)
                from utils.adult_privacy import remove_job_dir_path
                size = 0
                remove_job_dir_path(entry)
            elif entry.is_dir():
                size = sum(f.stat().st_size for f in entry.rglob("*") if f.is_file())
                shutil.rmtree(entry)
            else:
                size = entry.stat().st_size
                entry.unlink()
            removed += 1
            freed += size
        except OSError:
            continue
    return removed, freed


def free_bytes(path: str) -> Optional[int]:
    try:
        p = Path(path)
        p.mkdir(parents=True, exist_ok=True)
        return shutil.disk_usage(p).free
    except OSError:
        return None


def has_free_space(path: str, min_free_mb: int) -> tuple[bool, Optional[int]]:
    """(کافیه؟، بایت آزاد). اگه اندازه‌گیری ممکن نبود، True تا دانلود بی‌دلیل بسته نشه."""
    free = free_bytes(path)
    if free is None or min_free_mb <= 0:
        return True, free
    return free >= min_free_mb * 1024 * 1024, free


def human_size(n: Optional[int]) -> str:
    if n is None:
        return "?"
    size = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.0f} {unit}" if unit in ("B", "KB") else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"
