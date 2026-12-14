"""گاورنر CPU برای پلن رایگان Wispbyte.

Wispbyte سرور رایگان رو وقتی میانگین CPU مدتی بالای ~۱۵٪ بمونه خاموش می‌کنه.
این ماژول میانگین مصرف کل کانتینر رو (cgroup، یا جمع /proc) روی یه پنجره‌ی
لغزان اندازه می‌گیره و وقتی از سقف رد شد، پروسه‌های سنگین (ورکر دانلود و
ffmpeg/yt-dlp) رو با SIGSTOP مکث و بعد با SIGCONT ادامه می‌ده. بات تلگرام
(polling) هیچ‌وقت متوقف نمی‌شه.

تنظیم با env: CPU_GOV_TARGET (پیش‌فرض 0.14 = ۱۴٪ یک هسته)،
CPU_GOV_WINDOW (ثانیه، پیش‌فرض 90)، CPU_GOV_ENABLED=0 برای خاموش‌کردن.

نکته‌ها (۲۰۲۶-۱۲-۱۴): تو LITE_MODE ورکر جدا نیست و yt-dlp معمولاً با
«python -m yt_dlp» اجرا می‌شه (comm=python)، پس قبلاً هیچ‌چیز مکث نمی‌شد.
حالا هر پروسه‌ی فرزندِ پروسه‌های اصلی (بات/صف/وب) سنگین حساب می‌شه، و اگه
باز هم میانگین بالای سقف موند (CPU_GOV_HARD=1، پیش‌فرض)، خود پروسه‌های اصلی
هم چند ثانیه مکث می‌شن (تلگرام آپدیت‌ها رو نگه می‌داره، چیزی گم نمی‌شه).
"""
from __future__ import annotations

import os
import signal
import time
from collections import deque

HEAVY_NAMES = ("ffmpeg", "ffprobe", "yt-dlp", "aria2c", "spotdl")
HEAVY_CMD_MARKERS = ("yt_dlp", "yt-dlp", "spotdl", "ffmpeg")
_TICK = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100


def _cgroup_usage_s() -> float | None:
    try:
        with open("/sys/fs/cgroup/cpu.stat") as f:
            for line in f:
                if line.startswith("usage_usec"):
                    return int(line.split()[1]) / 1e6
    except Exception:
        pass
    for p in ("/sys/fs/cgroup/cpuacct/cpuacct.usage", "/sys/fs/cgroup/cpu,cpuacct/cpuacct.usage"):
        try:
            with open(p) as f:
                return int(f.read().strip()) / 1e9
        except Exception:
            pass
    return None


def cgroup_cpu_quota(root: str = "/sys/fs/cgroup") -> float | None:
    """سقف CPU کانتینر به «تعداد هسته» (مثلاً 0.1 روی Hostless رایگان، 0.35 روی Wispbyte)؛ None یعنی نامحدود/نامعلوم."""
    try:
        with open(f"{root}/cpu.max") as f:
            q, p = f.read().split()[:2]
        if q != "max" and int(p) > 0:
            return int(q) / int(p)
        return None
    except Exception:
        pass
    try:
        with open(f"{root}/cpu/cpu.cfs_quota_us") as f:
            q = int(f.read().strip())
        with open(f"{root}/cpu/cpu.cfs_period_us") as f:
            p = int(f.read().strip())
        if q > 0 and p > 0:
            return q / p
    except Exception:
        pass
    return None


def _cmdline(pid: int) -> str:
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return f.read().replace(b"\0", b" ").decode("utf-8", "ignore")
    except Exception:
        return ""


def _procs():
    """(pid, ppid, comm, cpu_seconds) برای همه‌ی پروسه‌های قابل‌دیدن."""
    out = []
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        try:
            with open(f"/proc/{d}/stat") as f:
                s = f.read()
            comm = s[s.index("(") + 1: s.rindex(")")]
            rest = s[s.rindex(")") + 2:].split()
            ppid = int(rest[1])
            cpu = (int(rest[11]) + int(rest[12]) + int(rest[13]) + int(rest[14])) / _TICK
            out.append((int(d), ppid, comm, cpu))
        except Exception:
            continue
    return out


class CpuGovernor:
    def __init__(self, protect_pids=(), heavy_root_pids=()):
        self.enabled = os.environ.get("CPU_GOV_ENABLED", "1") != "0"
        self.target = float(os.environ.get("CPU_GOV_TARGET", "0.14"))
        # میزبانی که خودش CPU رو به اندازه‌ی سقف ما محدود کرده (Hostless: 0.1 vCPU) گاورنر لازم نداره؛
        # اونجا مکث فقط کار رو کندتر می‌کرد (دانلود انبار → تایم‌اوت Dash AI)
        self.quota = cgroup_cpu_quota()
        self.disabled_reason = ""
        if self.enabled and os.environ.get("CPU_GOV_ENABLED") != "1" and self.quota is not None \
                and self.quota <= self.target * 1.5:
            self.enabled = False
            self.disabled_reason = f"cgroup quota {self.quota:.2f} core ≤ 1.5×target"
        self.hard = os.environ.get("CPU_GOV_HARD", "1") != "0"
        self.hard_max = float(os.environ.get("CPU_GOV_HARD_MAX", "20"))  # حداکثر ثانیه مکث پروسه‌ی اصلی
        self.hard_since = 0.0
        self.hard_paused: set[int] = set()
        self.over_since = 0.0
        self.window = float(os.environ.get("CPU_GOV_WINDOW", "90"))
        self.me = os.getpid()
        self.roots = set(protect_pids)
        self.protect = set(protect_pids) | {self.me}
        self.heavy_roots = set(heavy_root_pids)
        self.samples: deque = deque()
        self.paused: set[int] = set()
        self.use_cgroup = _cgroup_usage_s() is not None
        self.last_log = 0.0
        self.pauses = 0

    def _usage(self, procs) -> float:
        if self.use_cgroup:
            v = _cgroup_usage_s()
            if v is not None:
                return v
        return sum(p[3] for p in procs)

    def _targets(self, procs):
        children = {}
        for pid, ppid, comm, _ in procs:
            children.setdefault(ppid, []).append(pid)
        tgt = set()
        stack = list(self.heavy_roots)
        while stack:
            p = stack.pop()
            if p in tgt:
                continue
            tgt.add(p)
            stack.extend(children.get(p, ()))
        # همه‌ی نوه/فرزندهای پروسه‌های اصلی (yt-dlp، ffmpeg، ...) سنگین‌ان
        stack = [c for r in self.roots for c in children.get(r, ())]
        while stack:
            p = stack.pop()
            if p in tgt:
                continue
            tgt.add(p)
            stack.extend(children.get(p, ()))
        for pid, _, comm, _ in procs:
            if any(comm.startswith(n) for n in HEAVY_NAMES):
                tgt.add(pid)
            elif comm.startswith("python") and pid not in self.protect:
                cl = _cmdline(pid)
                if any(m in cl for m in HEAVY_CMD_MARKERS):
                    tgt.add(pid)
        alive = {p[0] for p in procs}
        return (tgt & alive) - self.protect

    def _signal(self, pids, sig):
        for p in pids:
            try:
                os.kill(p, sig)
            except Exception:
                pass

    def tick(self):
        if not self.enabled:
            return
        now = time.monotonic()
        procs = _procs()
        u = self._usage(procs)
        self.samples.append((now, u))
        while len(self.samples) > 2 and now - self.samples[0][0] > self.window:
            self.samples.popleft()
        t0, u0 = self.samples[0]
        if now - t0 < 5:
            return
        avg = (u - u0) / (now - t0)
        self._hard(now, avg, procs)
        if not self.paused and avg > self.target:
            self.paused = self._targets(procs)
            if self.paused:
                self.pauses += 1
                self._signal(self.paused, signal.SIGSTOP)
        elif self.paused:
            if avg < self.target * 0.75:
                self._signal(self.paused, signal.SIGCONT)
                self.paused = set()
            else:  # پروسه‌های سنگین تازه هم مکث بشن
                new = self._targets(procs) - self.paused
                if new:
                    self._signal(new, signal.SIGSTOP)
                    self.paused |= new
        if now - self.last_log > 600:
            self.last_log = now
            print(f"[cpu-gov] میانگین {self.window:.0f}s: {avg*100:.1f}% (سقف {self.target*100:.0f}%) "
                  f"مکث‌ها تا الان: {self.pauses} منبع={'cgroup' if self.use_cgroup else 'proc'}", flush=True)

    def _hard(self, now, avg, procs):
        """آخرین سنگر: اگه چیزی برای مکث نبود و میانگین بالای سقف موند، پروسه‌های اصلی
        رو هم کوتاه مکث بده تا Wispbyte سرور رو خاموش نکنه."""
        if not self.hard:
            return
        alive = {p[0] for p in procs}
        if avg <= self.target:
            self.over_since = 0.0
        elif not self.over_since:
            self.over_since = now
        if self.hard_paused:
            if avg < self.target * 0.75 or now - self.hard_since > self.hard_max:
                self._signal(self.hard_paused, signal.SIGCONT)
                self.hard_paused = set()
                self.hard_since = now  # از این لحظه دوباره شمارش
            return
        # فقط وقتی مکثِ معمولی ۲۰ ثانیه جواب نداده
        if (avg > self.target * 1.15 and self.over_since and now - self.over_since > 20
                and now - self.hard_since > 10):
            roots = (self.roots & alive) - {self.me}
            if roots:
                self.hard_paused = roots
                self.hard_since = now
                self.pauses += 1
                self._signal(roots, signal.SIGSTOP)

    def release_all(self):
        if self.hard_paused:
            self._signal(self.hard_paused, signal.SIGCONT)
            self.hard_paused = set()
        if self.paused:
            self._signal(self.paused, signal.SIGCONT)
            self.paused = set()
