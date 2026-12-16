"""
حالت کم‌حافظه (هاست‌های رایگان مثل Hostless: ۵۱۲ مگ RAM برای کل کانتینر).

چرا: ffmpeg بدون -threads به تعداد CPUهای «میزبان» (مثلاً ۱۲ تا، نه سهمیه‌ی 0.3 vCPU
کانتینر) ترد دیکود/انکود می‌سازه و هر ترد بافر فریم خودش رو داره؛ یه تامبنیل از یه
ویدیوی 1080p با ۱۲ ترد چند صد مگ RAM می‌گیره. وقتی بات + سرور Local Bot API + پراکسی‌ها
خودشون ~۳۵۰ مگ گرفتن، همین کل کانتینر رو OOM می‌کنه و هاست کانتینر رو ری‌استارت می‌کنه
(تست sample-5s.mp4 روی Hostless: دقیقاً بعد از دانلود دو بار ری‌استارت).

این ماژول:
- limit/usage حافظه‌ی cgroup (v2 و v1) رو می‌خونه؛ is_low_memory() یعنی سقف ≤ LOWMEM_LIMIT_MB
  (پیش‌فرض ۱۵۳۶) یا LOWMEM=1.
- ffmpeg_threads(): «1» تو حالت کم‌حافظه (یا FFMPEG_THREADS)، وگرنه None (پیش‌فرض خود ffmpeg).
- install_ffmpeg_shim(dir): یه ffmpeg لفافه (sh) می‌سازه که قبل از هر -i و قبل از خروجی
  «-threads N» می‌ذاره، -filter_threads 1، و با ulimit -d (RLIMIT_DATA) سقف حافظه‌ی
  ffmpeg رو روی «حافظه‌ی آزاد cgroup منهای ذخیره» می‌ذاره تا اگه باز هم زیاد خواست،
  خود ffmpeg با ENOMEM خطا بده (و کد ما فایل اصلی رو بفرسته) نه این‌که کل کانتینر بمیره.
  run_all.py پوشه‌ش رو اول PATH می‌ذاره، پس همه‌ی ffmpegها (کد خودمون، yt-dlp، …) ازش رد می‌شن.
- can_afford(mb): قبل از کار سنگین (re-encode) چک می‌کنه حافظه‌ی آزاد کافیه یا نه.
- node_heap_mb(): سقف heap برای Node (حل چالش JS یوتیوب) بر اساس حافظه‌ی آزاد.
- log_mem(tag) / start_watchdog(): لاگ مصرف حافظه برای عیب‌یابی.
"""
from __future__ import annotations

import logging
import os
import shutil
import stat
import threading
import time
from pathlib import Path
from typing import Optional

try:  # لاگ‌های پروژه با loguru به stdout می‌رن (logging خام INFO رو نشون نمی‌ده)
    from loguru import logger
except Exception:  # noqa: BLE001
    logger = logging.getLogger(__name__)

_CG2 = Path("/sys/fs/cgroup")
_CG1 = Path("/sys/fs/cgroup/memory")
_UNLIMITED = 1 << 60


def _read_int(p: Path) -> Optional[int]:
    try:
        v = p.read_text().strip()
    except OSError:
        return None
    if v == "max":
        return _UNLIMITED
    try:
        return int(v)
    except ValueError:
        return None


def _stat_values(p: Path) -> dict:
    out: dict = {}
    try:
        for line in p.read_text().splitlines():
            k, _, v = line.partition(" ")
            try:
                out[k] = int(v)
            except ValueError:
                pass
    except OSError:
        pass
    return out


def memory_limit_bytes() -> Optional[int]:
    """سقف حافظه‌ی cgroup؛ None اگه نامحدود/نامعلوم."""
    for p in (_CG2 / "memory.max", _CG1 / "memory.limit_in_bytes"):
        v = _read_int(p)
        if v is not None:
            if v >= _UNLIMITED or v > (1 << 50):
                return None
            return v
    return None


def memory_usage_bytes() -> Optional[int]:
    """مصرف «واقعی» cgroup: کل منهای کش فایلِ قابل‌آزادسازی (inactive_file)."""
    cur = _read_int(_CG2 / "memory.current")
    st = _stat_values(_CG2 / "memory.stat")
    if cur is None:
        cur = _read_int(_CG1 / "memory.usage_in_bytes")
        st = _stat_values(_CG1 / "memory.stat")
        inactive = st.get("total_inactive_file", st.get("inactive_file", 0))
    else:
        inactive = st.get("inactive_file", 0)
    if cur is None:
        return None
    return max(0, cur - inactive)


def available_mb() -> Optional[int]:
    lim = memory_limit_bytes()
    use = memory_usage_bytes()
    if lim is None or use is None:
        return None
    return max(0, (lim - use) >> 20)


def _truthy(v: Optional[str]) -> Optional[bool]:
    if v is None or v.strip() == "":
        return None
    return v.strip().lower() in ("1", "true", "yes", "on")


def is_low_memory() -> bool:
    forced = _truthy(os.environ.get("LOWMEM"))
    if forced is not None:
        return forced
    lim = memory_limit_bytes()
    try:
        cap = int(os.environ.get("LOWMEM_LIMIT_MB", "1536") or 1536)
    except ValueError:
        cap = 1536
    return lim is not None and lim <= cap * 1024 * 1024


def ffmpeg_threads() -> Optional[str]:
    v = (os.environ.get("FFMPEG_THREADS") or "").strip()
    if v.isdigit():
        return v
    return "1" if is_low_memory() else None


def thread_args() -> list[str]:
    """['-threads', 'N'] برای گذاشتن قبل از -i یا قبل از خروجی (یا [] اگه لازم نیست)."""
    t = ffmpeg_threads()
    return ["-threads", t] if t else []


def can_afford(need_mb: int, reserve_mb: Optional[int] = None) -> bool:
    """True اگه حافظه‌ی آزاد cgroup برای need_mb (+ ذخیره) کافیه یا سقفی معلوم نیست."""
    avail = available_mb()
    if avail is None:
        return True
    if reserve_mb is None:
        try:
            reserve_mb = int(os.environ.get("LOWMEM_RESERVE_MB", "48") or 48)
        except ValueError:
            reserve_mb = 48
    return avail >= need_mb + reserve_mb


def node_heap_mb(child_overhead_mb: int = 130, floor: int = 32, ceil: int = 256) -> Optional[int]:
    """سقف --max-old-space-size برای Node: حافظه‌ی آزاد منهای خود پروسه‌ی yt-dlp و
    بخش غیر heap ـه Node (≈۶۰ + ۷۰ مگ). None یعنی محدودیت لازم نیست."""
    if not is_low_memory():
        return None
    avail = available_mb()
    if avail is None:
        return None
    return int(max(floor, min(ceil, avail - child_overhead_mb)))


def log_mem(tag: str) -> None:
    lim = memory_limit_bytes()
    use = memory_usage_bytes()
    if lim is None or use is None:
        return
    logger.info(f"[mem] {tag}: used={use >> 20}MB limit={lim >> 20}MB free={(lim - use) >> 20}MB")


# ---------------------------------------------------------------- ffmpeg shim
_SHIM = r"""#!/bin/sh
# generated by utils/lowmem.py - low-memory wrapper around the real ffmpeg
REAL=__REAL__
T="${FFMPEG_THREADS:-__THREADS__}"
RESERVE_KB=$(( ${LOWMEM_RESERVE_MB:-48} * 1024 ))
FLOOR_KB=$(( ${LOWMEM_FFMPEG_FLOOR_MB:-96} * 1024 ))
# memory guard: cap ffmpeg's private memory (RLIMIT_DATA) to what the container still has free,
# so a too-big job fails inside ffmpeg (ENOMEM) instead of OOM-killing the whole container
if [ "${LOWMEM_FFMPEG_GUARD:-1}" = "1" ] && [ -r /sys/fs/cgroup/memory.max ]; then
  LIM=$(cat /sys/fs/cgroup/memory.max 2>/dev/null)
  CUR=$(cat /sys/fs/cgroup/memory.current 2>/dev/null)
  INA=0
  while read -r k v; do [ "$k" = "inactive_file" ] && INA=$v; done < /sys/fs/cgroup/memory.stat
  case "$LIM$CUR" in *[!0-9]*|'') ;; *)
    AV=$(( (LIM - CUR + INA) / 1024 - RESERVE_KB ))
    [ "$AV" -lt "$FLOOR_KB" ] && AV=$FLOOR_KB
    ulimit -d "$AV" 2>/dev/null ;;
  esac
fi
n=$#; i=0; prev=""; seen=0
for a in "$@"; do
  i=$((i + 1))
  if [ "$a" = "-i" ] && [ "$prev" != "-threads" ]; then
    set -- "$@" -threads "$T" -i; seen=1
  elif [ "$i" -eq "$n" ] && [ "$seen" = "1" ] && [ "$prev" != "-i" ] && [ "${a#-}" = "$a" -o "$a" = "-" ]; then
    set -- "$@" -threads "$T" "$a"
  else
    set -- "$@" "$a"
  fi
  prev=$a
done
shift "$n"
if [ "$seen" = "1" ] && [ "$T" = "1" ]; then
  exec "$REAL" -filter_threads 1 "$@"
fi
exec "$REAL" "$@"
"""


def _real_ffmpeg(shim_dir: Path) -> Optional[str]:
    paths = [p for p in os.environ.get("PATH", "").split(os.pathsep) if p and Path(p).resolve() != shim_dir.resolve()]
    return shutil.which("ffmpeg", path=os.pathsep.join(paths))


def install_ffmpeg_shim(shim_dir) -> Optional[str]:
    """لفافه‌ی ffmpeg رو تو shim_dir می‌سازه و مسیر پوشه رو برمی‌گردونه (None اگه ffmpeg نبود
    یا حالت کم‌حافظه نیست). کسی که صدا می‌زنه پوشه رو اول PATH می‌ذاره."""
    try:
        if not is_low_memory() and not _truthy(os.environ.get("FFMPEG_SHIM")):
            return None
        if _truthy(os.environ.get("FFMPEG_SHIM")) is False:
            return None
        shim_dir = Path(shim_dir)
        shim_dir.mkdir(parents=True, exist_ok=True)
        real = _real_ffmpeg(shim_dir)
        if not real:
            return None
        threads = ffmpeg_threads() or "1"
        body = _SHIM.replace("__REAL__", "'" + real.replace("'", "") + "'").replace("__THREADS__", threads)
        dst = shim_dir / "ffmpeg"
        tmp = shim_dir / ".ffmpeg.tmp"
        tmp.write_text(body)
        tmp.chmod(tmp.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        os.replace(tmp, dst)
        return str(shim_dir)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"ffmpeg low-memory shim not installed: {e}")
        return None


# ---------------------------------------------------------------- watchdog
_watch_started = False


def _safe_cmd(argv: list[str]) -> str:
    """اسم برنامه + حداکثر دو آرگومان بی‌خطر: آرگومانی که مسیر/لینک باشه (ممکنه عنوان یا
    لینک ۱۸+ توش باشه) حذف می‌شه؛ فقط اسم اسکریپت پایتون (.py) نگه داشته می‌شه."""
    if not argv or not argv[0]:
        return ""
    out = [os.path.basename(argv[0])[:30]]
    for a in argv[1:]:
        if not a:
            continue
        if a.endswith(".py") and "://" not in a:
            out.append(os.path.basename(a)[:30])
        elif "/" not in a and "\\" not in a and "." not in a.strip("-")[:1] and len(a) <= 24:
            out.append(a)
    return " ".join(out)


def _top_processes(n: int = 4) -> str:
    rows = []
    try:
        for pid in os.listdir("/proc"):
            if not pid.isdigit():
                continue
            try:
                st = Path(f"/proc/{pid}/status").read_text()
                rss = int(st.split("VmRSS:")[1].split()[0]) >> 10
                # فقط اسم برنامه + اولین آرگومان (basename): هیچ لینک/عنوان/مسیر فایلی (مثلاً ۱۸+) تو لاگ نره
                argv = [a.decode(errors="ignore") for a in Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")[:3]]
                cmd = _safe_cmd(argv)
                rows.append((rss, cmd.strip()))
            except Exception:  # noqa: BLE001
                continue
    except OSError:
        return ""
    rows.sort(reverse=True)
    return " | ".join(f"{r}MB {c}" for r, c in rows[:n])


def start_watchdog(threshold: float = 0.85, interval: float = 1.0, quiet_seconds: float = 15.0) -> bool:
    """یه ترد daemon که وقتی مصرف cgroup از threshold سقف رد شد، مصرف + سنگین‌ترین
    پروسه‌ها رو لاگ می‌کنه (حداکثر هر quiet_seconds یه بار). فقط تو حالت کم‌حافظه."""
    global _watch_started
    if _watch_started or not is_low_memory() or memory_limit_bytes() is None:
        return False
    _watch_started = True

    def _run():
        last = 0.0
        while True:
            time.sleep(interval)
            try:
                lim = memory_limit_bytes()
                use = memory_usage_bytes()
                if not lim or use is None:
                    continue
                if use >= lim * threshold and time.time() - last >= quiet_seconds:
                    last = time.time()
                    logger.warning(f"[mem] high: used={use >> 20}MB/{lim >> 20}MB top: {_top_processes()}")
            except Exception:  # noqa: BLE001
                pass

    threading.Thread(target=_run, name="lowmem-watchdog", daemon=True).start()
    return True


def hard_available_mb() -> Optional[int]:
    """RAM آزاد «سخت»: سقف منهای حافظه‌ی غیرقابل‌آزادسازی (anon + shmem/tmpfs + kernel).
    کش فایل (حتی dirty) رو حساب نمی‌کنه چون کرنل قبل از OOM آزادش می‌کنه."""
    lim = memory_limit_bytes()
    if lim is None:
        return None
    st = _stat_values(_CG2 / "memory.stat")
    if st:
        hard = st.get("anon", 0) + st.get("shmem", 0) + st.get("kernel", st.get("kernel_stack", 0) + st.get("slab_unreclaimable", 0))
    else:
        st = _stat_values(_CG1 / "memory.stat")
        if not st:
            return None
        hard = st.get("total_rss", st.get("rss", 0)) + st.get("total_shmem", st.get("shmem", 0))
    return max(0, (lim - hard) >> 20)
