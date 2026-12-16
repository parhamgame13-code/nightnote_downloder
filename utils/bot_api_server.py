"""
راه‌اندازی خودکار Local Bot API Server (telegram-bot-api در حالت --local) روی هر سرور.

وقتی USE_LOCAL_BOT_API_SERVER روشنه (پیش‌فرض) و هیچ‌چیز روی LOCAL_BOT_API_URL جواب
نمی‌ده، قبل از بالا اومدن بات:
  ۱) یه باینری آماده‌ی telegram-bot-api برای معماری همین سرور (linux x86_64 / arm64)
     پیدا می‌کنه: TELEGRAM_BOT_API_BINARY ← telegram-bot-api تو PATH ← کش زیر DATA_DIR
     ← دانلود از ایمیج رسمی aiogram/telegram-bot-api روی Docker Hub (بدون Docker و
     بدون root: فقط لایه‌ها با HTTP گرفته می‌شن و باینری + کتابخونه‌های musl‌ش
     استخراج می‌شه و با لودر musl خودش اجرا می‌شه، روی Debian/Ubuntu/glibc هم کار می‌کنه).
  ۲) با api_id/api_hash شخصی (TELEGRAM_API_ID / TELEGRAM_API_HASH) یا اگه نباشه با
     جفت‌های عمومی کلاینت‌های رسمی تلگرام (PUBLIC_API_PAIRS، از سورس باز خودشون) در حالت
     --local روی پورت LOCAL_BOT_API_URL اجراش می‌کنه. اگه تلگرام لاگین بات رو با یه جفت
     عمومی رد کنه (401، مثلاً API_ID_PUBLISHED_FLOOD) جفت عمومی بعدی رو امتحان می‌کنه.
  ۳) صبر می‌کنه تا سالم بشه، بعد ادامه.
  ۴) یه نخ ناظر هر چند ثانیه سلامتش رو چک می‌کنه و اگه مرد دوباره بالا میارتش.
اگه هر کدوم از این‌ها نشد (معماری ناشناخته، دانلود ناموفق، ...)، با یه لاگ واضح به
سرور ابری تلگرام برمی‌گرده (USE_LOCAL_BOT_API_SERVER=false، سقف ۵۰ مگ) و هیچ‌وقت کرش
نمی‌کنه.

اگه LOCAL_BOT_API_URL به یه هاست غیرلوکال اشاره کنه (مثلاً سرویس telegram-bot-api تو
docker-compose)، چیزی دانلود/اجرا نمی‌شه: فقط تا BOT_API_WAIT_SECONDS صبر می‌کنه.

پروسه‌ی سرور با start_new_session جدا اجرا می‌شه تا ری‌استارت بات (مثلاً حلقه‌ی بوت
git pull + relaunch) سرور رو نکشه؛ اجرای بعدی می‌بینه پورت جواب می‌ده و همون رو
استفاده می‌کنه، و ناظر روی پورت (نه PID) کار می‌کنه.

خاموش‌کردن راه‌اندازی خودکار: BOT_API_AUTOSTART=0
"""
from __future__ import annotations

import io
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import tarfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlparse

# جفت‌های عمومی api_id/api_hash که خود تلگرام تو سورس باز کلاینت‌های رسمیش منتشر کرده
# (برای وقتی کاربر جفت شخصی از my.telegram.org نداره). همه 2026-12-16 با
# telegram-bot-api 10.5 لاگین بات رو قبول کردن. ترتیب = ترتیب امتحان.
#   Android:  DrKLO/Telegram  TMessagesProj/.../messenger/BuildVars.java (APP_ID/APP_HASH)
#   iOS:      TelegramMessenger/Telegram-iOS  build-system/appstore-configuration.json
#   Desktop:  telegramdesktop/tdesktop  Telegram/SourceFiles/config.h (ApiId/ApiHash)
#   Web K:    morethanwords/tweb  .env (VITE_API_ID/VITE_API_HASH)
#   Webogram: zhukov/webogram  app/js/lib/config.js
PUBLIC_API_PAIRS = (
    ("4", "014b35b6184100b085b0d0572f9b5103", "Telegram Android"),
    ("8", "7245de8e747a0d6fbe11f7cc14fcc0bb", "Telegram iOS"),
    ("17349", "344583e45741c457fe1862106095a5eb", "Telegram Desktop"),
    ("1025907", "452b0359b988148995f22ff0f4229750", "Telegram Web K"),
    ("2496", "8da85b0d5bfe62527e5b244c209159c3", "Webogram"),
)
PUBLIC_API_ID, PUBLIC_API_HASH = PUBLIC_API_PAIRS[0][:2]
_PUBLIC_IDS = {p[0] for p in PUBLIC_API_PAIRS}


def api_pairs(env) -> list[tuple[str, str, str]]:
    """جفت‌هایی که باید به ترتیب امتحان بشن: جفت شخصی کاربر به‌تنهایی، وگرنه همه‌ی عمومی‌ها
    (اگه کاربر یکی از عمومی‌ها رو گذاشته باشه، اون اول و بقیه بعدش)."""
    uid = (env.get("TELEGRAM_API_ID") or "").strip()
    uhash = (env.get("TELEGRAM_API_HASH") or "").strip()
    if uid and uhash and uid not in _PUBLIC_IDS:
        return [(uid, uhash, "personal")]
    pairs = list(PUBLIC_API_PAIRS)
    if uid in _PUBLIC_IDS:
        pairs.sort(key=lambda p: p[0] != uid)
    return pairs
DEFAULT_IMAGE = "aiogram/telegram-bot-api:latest"
REGISTRY = "https://registry-1.docker.io"
AUTH_URL = "https://auth.docker.io/token?service=registry.docker.io&scope=repository:{repo}:pull"
CLOUD_LIMIT_NOTE = "سقف آپلود ۵۰ مگ (سرور ابری)"

_ARCH_MAP = {
    "x86_64": "amd64", "amd64": "amd64",
    "aarch64": "arm64", "arm64": "arm64", "armv8l": "arm64",
}
_LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1", "0.0.0.0")
_ENSURED_ENV = "NN_BOT_API_ENSURED"


def _log(msg: str) -> None:
    print(f"[bot-api] {msg}", file=sys.stderr, flush=True)


def _flag(env, name: str, default: bool) -> bool:
    raw = env.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    return str(raw).strip().lower() not in ("0", "false", "no", "off")


def detect_arch(machine: Optional[str] = None, system: Optional[str] = None) -> Optional[str]:
    """معماری داکری (amd64/arm64) یا None اگه پشتیبانی نشه."""
    system = (system or platform.system()).lower()
    if system != "linux":
        return None
    return _ARCH_MAP.get((machine or platform.machine()).lower())


def parse_url(url: str) -> tuple[str, int]:
    p = urlparse(url or "http://localhost:8081")
    return (p.hostname or "localhost"), (p.port or 8081)


def is_local_host(host: str) -> bool:
    return host in _LOCAL_HOSTS


def is_healthy(url: str, timeout: float = 2.0) -> bool:
    """سرور جواب HTTP می‌ده؟ (telegram-bot-api برای / یه 404 JSON برمی‌گردونه)."""
    host, port = parse_url(url)
    try:
        with socket.create_connection((host, port), timeout=timeout) as s:
            s.settimeout(timeout)
            s.sendall(f"GET / HTTP/1.0\r\nHost: {host}\r\n\r\n".encode())
            return s.recv(12).startswith(b"HTTP/")
    except OSError:
        return False


def _writable_dir(candidates) -> Optional[Path]:
    for c in candidates:
        if not c:
            continue
        d = Path(c)
        try:
            d.mkdir(parents=True, exist_ok=True)
            probe = d / ".nn_probe"
            probe.write_text("ok")
            probe.unlink()
            return d
        except OSError:
            continue
    return None


def base_dir(env) -> Optional[Path]:
    """پوشه‌ی کش/داده‌ی سرور: DATA_DIR ← ./data پروژه ← ~/.cache ← /tmp."""
    root = Path(__file__).resolve().parent.parent
    return _writable_dir([
        env.get("DATA_DIR") or "/var/lib/downloader_bot",
        root / "data",
        Path.home() / ".cache" / "nightnote",
        Path("/tmp") / "nightnote",
    ])


# ------------------------------------------------------------------ دانلود باینری
def _http_get(url: str, headers: Optional[dict] = None, timeout: float = 120) -> bytes:
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 (فقط https رجیستری)
        return r.read()


def _wanted(name: str) -> bool:
    return (
        name == "usr/local/bin/telegram-bot-api"
        or (name.startswith("lib/") and name.count("/") == 1)
        or (name.startswith("usr/lib/") and name.count("/") == 2 and ".so" in name)
    )


def extract_layer(blob: bytes, dest: Path) -> int:
    """فقط باینری و کتابخونه‌های لازم رو از یه لایه‌ی tar.gz استخراج می‌کنه (امن:
    بدون مسیر مطلق/.. و بدون لینک‌هایی که بیرون از پوشه‌ی خودشون اشاره کنن)."""
    n = 0
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:*") as tf:
        for m in tf.getmembers():
            name = m.name.lstrip("./")
            if not name or name.startswith("/") or ".." in name.split("/"):
                continue
            base = name.rsplit("/", 1)[-1]
            if base.startswith(".wh."):
                continue
            if not _wanted(name):
                continue
            target = dest / name
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.is_symlink() or target.exists():
                target.unlink()
            if m.issym():
                if "/" in m.linkname:  # فقط لینک‌های هم‌پوشه (libz.so.1 -> libz.so.1.3.1)
                    continue
                os.symlink(m.linkname, target)
                n += 1
            elif m.isfile():
                f = tf.extractfile(m)
                if f is None:
                    continue
                with open(target, "wb") as out:
                    shutil.copyfileobj(f, out)
                os.chmod(target, 0o755)
                n += 1
    return n


def download_image(arch: str, dest: Path, image: str = DEFAULT_IMAGE,
                   http_get: Callable[..., bytes] = _http_get) -> Path:
    """باینری telegram-bot-api رو از ایمیج Docker Hub (بدون Docker) تو dest می‌ریزه."""
    repo, _, tag = image.partition(":")
    tag = tag or "latest"
    if "/" not in repo:
        repo = f"library/{repo}"
    token = json.loads(http_get(AUTH_URL.format(repo=repo)))["token"]
    auth = {"Authorization": f"Bearer {token}"}
    accept_index = ("application/vnd.oci.image.index.v1+json, "
                    "application/vnd.docker.distribution.manifest.list.v2+json")
    accept_manifest = ("application/vnd.oci.image.manifest.v1+json, "
                       "application/vnd.docker.distribution.manifest.v2+json")
    idx = json.loads(http_get(f"{REGISTRY}/v2/{repo}/manifests/{tag}", {**auth, "Accept": f"{accept_index}, {accept_manifest}"}))
    if "manifests" in idx:
        digest = next((m["digest"] for m in idx["manifests"]
                       if m.get("platform", {}).get("os") == "linux"
                       and m.get("platform", {}).get("architecture") == arch
                       and not m.get("platform", {}).get("variant")), None)
        if not digest:
            raise RuntimeError(f"ایمیج {image} نسخه‌ی {arch} نداره")
        manifest = json.loads(http_get(f"{REGISTRY}/v2/{repo}/manifests/{digest}", {**auth, "Accept": accept_manifest}))
    else:
        manifest = idx
    tmp = dest.with_name(dest.name + ".part")
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    for layer in manifest["layers"]:
        blob = http_get(f"{REGISTRY}/v2/{repo}/blobs/{layer['digest']}", auth, 600)
        extract_layer(blob, tmp)
    if not (tmp / "usr/local/bin/telegram-bot-api").is_file():
        shutil.rmtree(tmp, ignore_errors=True)
        raise RuntimeError("باینری telegram-bot-api تو ایمیج پیدا نشد")
    shutil.rmtree(dest, ignore_errors=True)
    tmp.rename(dest)
    (dest / ".complete").write_text(image + "\n")
    return dest


def launcher_prefix(root: Path) -> list[str]:
    """دستور اجرای باینری استخراج‌شده: لودر musl خودش + کتابخونه‌هاش."""
    binary = root / "usr/local/bin/telegram-bot-api"
    loaders = sorted((root / "lib").glob("ld-musl-*.so.1"))
    if loaders:
        return [str(loaders[0]), "--library-path", f"{root / 'lib'}:{root / 'usr/lib'}", str(binary)]
    return [str(binary)]


def find_binary(env, cache: Path, arch: Optional[str],
                downloader: Callable[..., Path] = download_image) -> Optional[list[str]]:
    custom = (env.get("TELEGRAM_BOT_API_BINARY") or "").strip()
    if custom and os.access(custom, os.X_OK):
        return [custom]
    native = shutil.which("telegram-bot-api")
    if native:
        return [native]
    if not arch:
        return None
    root = cache / "telegram-bot-api" / f"bin-{arch}"
    if not (root / ".complete").is_file():
        image = env.get("TELEGRAM_BOT_API_IMAGE") or DEFAULT_IMAGE
        _log(f"دانلود باینری telegram-bot-api ({image}, {arch}) ...")
        downloader(arch, root, image)
    return launcher_prefix(root)


def build_command(prefix: list[str], port: int, work_dir: Path, temp_dir: Path,
                  log_file: Optional[Path] = None) -> list[str]:
    cmd = [*prefix, "--local", f"--http-port={port}", "--http-ip-address=127.0.0.1",
           f"--dir={work_dir}", f"--temp-dir={temp_dir}", "--verbosity=1"]
    if log_file:
        cmd.append(f"--log={log_file}")
        cmd.append("--log-max-file-size=20000000")
    return cmd


class LocalBotApiServer:
    """اجرا و نظارت روی یه telegram-bot-api لوکال."""

    def __init__(self, env, url: str, cache: Path, prefix: list[str],
                 popen: Callable[..., subprocess.Popen] = subprocess.Popen,
                 health: Callable[[str], bool] = is_healthy,
                 api_pair: Optional[tuple] = None):
        self.env = env
        self.api_pair = api_pair or api_pairs(env)[0]
        self.url = url
        self.port = parse_url(url)[1]
        self.cache = cache
        self.prefix = prefix
        self._popen = popen
        self._health = health
        self.proc: Optional[subprocess.Popen] = None
        self.restarts = 0
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        files_dir = env.get("BOT_API_LOCAL_FILES_DIR") or ""
        self.work_dir = _writable_dir([files_dir, cache / "telegram-bot-api" / "work"]) or (cache / "telegram-bot-api" / "work")
        self.temp_dir = cache / "telegram-bot-api" / "tmp"

    def _child_env(self) -> dict:
        e = {k: v for k, v in os.environ.items() if k not in ("BOT_TOKEN",)}
        e["TELEGRAM_API_ID"], e["TELEGRAM_API_HASH"] = self.api_pair[0], self.api_pair[1]
        return e

    def kill(self) -> None:
        try:
            if self.proc is not None:
                self.proc.kill()
                try:
                    self.proc.wait(timeout=10)
                except Exception:  # noqa: BLE001
                    pass
        except OSError:
            pass

    def wipe_bot_state(self, token: str) -> None:
        """دیتابیس TDLib بات (پوشه‌ی <work>/<token>) رو پاک کن تا جفت بعدی تمیز لاگین کنه."""
        bot_id = (token or "").split(":", 1)[0]
        if not bot_id:
            return
        try:
            for d in Path(self.work_dir).iterdir():
                if d.is_dir() and not d.is_symlink() and d.name.split(":", 1)[0] == bot_id:
                    shutil.rmtree(d, ignore_errors=True)
        except OSError:
            pass

    def start(self) -> None:
        self.temp_dir.mkdir(parents=True, exist_ok=True)
        Path(self.work_dir).mkdir(parents=True, exist_ok=True)
        log = self.cache / "telegram-bot-api" / "server.log"
        cmd = build_command(self.prefix, self.port, Path(self.work_dir), self.temp_dir, log)
        self.proc = self._popen(cmd, env=self._child_env(), stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                start_new_session=True)

    def wait_healthy(self, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._health(self.url):
                return True
            if self.proc is not None and self.proc.poll() is not None:
                return False
            time.sleep(0.5)
        return self._health(self.url)

    def check_once(self) -> bool:
        """یه دور نظارت: اگه سالم نیست (و پروسه مرده یا جواب نمی‌ده) دوباره اجرا."""
        if self._health(self.url):
            return True
        if self.proc is not None and self.proc.poll() is None:
            # هنوز زنده‌ست ولی جواب نمی‌ده: یه فرصت دیگه، بعد kill
            if self.wait_healthy(10):
                return True
            try:
                self.proc.kill()
            except OSError:
                pass
        self.restarts += 1
        _log(f"Local Bot API Server جواب نمی‌ده؛ اجرای دوباره (#{self.restarts})")
        try:
            self.start()
            return self.wait_healthy(30)
        except Exception as e:  # noqa: BLE001
            _log(f"اجرای دوباره ناموفق: {type(e).__name__}: {e}")
            return False

    def supervise(self, interval: float = 15.0) -> threading.Thread:
        def _loop():
            while not self._stop.wait(interval):
                try:
                    self.check_once()
                except Exception as e:  # noqa: BLE001
                    _log(f"خطای ناظر: {type(e).__name__}")
        self._thread = threading.Thread(target=_loop, name="bot-api-supervisor", daemon=True)
        self._thread.start()
        return self._thread

    def stop_supervising(self) -> None:
        self._stop.set()


_server: Optional[LocalBotApiServer] = None


def _fallback(env, reason: str) -> str:
    _log(f"⚠️ Local Bot API Server در دسترس نیست ({reason}) — برگشت به سرور ابری تلگرام؛ {CLOUD_LIMIT_NOTE}.")
    env["USE_LOCAL_BOT_API_SERVER"] = "false"
    try:
        if int(env.get("MAX_FILE_SIZE_MB") or 2000) > 50:
            env["MAX_FILE_SIZE_MB"] = "50"
    except ValueError:
        env["MAX_FILE_SIZE_MB"] = "50"
    return "fallback"


def login_refused(url: str, token: str, timeout: float = 45.0) -> bool:
    """True فقط وقتی سرور محلی صریحاً 401 بده (لاگین بات رد شد، مثلاً API_ID_PUBLISHED_FLOOD
    روی api_id عمومی). خطای شبکه/تایم‌اوت = False (نمی‌دونیم؛ رفتار قبلی حفظ می‌شه)."""
    if not token:
        return False
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        opener.open(f"{url.rstrip('/')}/bot{token}/getMe", timeout=timeout).read()
        return False
    except urllib.error.HTTPError as e:
        return e.code == 401
    except Exception:  # noqa: BLE001
        return False


def ensure_local_bot_api(env=None, *, supervise: bool = True,
                         arch: Optional[str] = None,
                         downloader: Callable[..., Path] = download_image,
                         popen: Callable[..., subprocess.Popen] = subprocess.Popen,
                         health: Callable[[str], bool] = is_healthy,
                         wait_seconds: Optional[float] = None,
                         login_check: Optional[Callable[[str, str], bool]] = None) -> str:
    """
    برمی‌گردونه:
      "disabled" - USE_LOCAL_BOT_API_SERVER خاموشه
      "running"  - از قبل یه سرور روی LOCAL_BOT_API_URL جواب می‌ده
      "started"  - همین الان دانلود/اجرا شد و سالمه (و ناظر روشنه)
      "fallback" - نشد؛ env["USE_LOCAL_BOT_API_SERVER"]="false" (ابری، ۵۰ مگ)
    هیچ‌وقت exception بیرون نمی‌ده.
    """
    global _server
    env = os.environ if env is None else env
    try:
        if not _flag(env, "USE_LOCAL_BOT_API_SERVER", True):
            return "disabled"
        url = env.get("LOCAL_BOT_API_URL") or "http://localhost:8081"
        token = (env.get("BOT_TOKEN") or "").strip()
        check = login_check if login_check is not None else login_refused
        if health(url):
            if check(url, token):
                return _fallback(env, "سرور محلی لاگین بات رو رد کرد (401؛ مثلاً API_ID_PUBLISHED_FLOOD روی api_id عمومی - TELEGRAM_API_ID/HASH شخصی بذار)")
            env[_ENSURED_ENV] = "1"
            return "running"
        host, _port = parse_url(url)
        if wait_seconds is None:
            wait_seconds = float(env.get("BOT_API_WAIT_SECONDS") or 60)
        if not is_local_host(host):
            # سرویس جدا (docker-compose): فقط صبر
            deadline = time.monotonic() + wait_seconds
            while time.monotonic() < deadline:
                if health(url):
                    env[_ENSURED_ENV] = "1"
                    return "running"
                time.sleep(1)
            return _fallback(env, f"{host} جواب نداد")
        if not _flag(env, "BOT_API_AUTOSTART", True):
            return _fallback(env, "BOT_API_AUTOSTART=0 و چیزی روی پورت نیست")
        arch = arch if arch is not None else detect_arch()
        cache = base_dir(env)
        if cache is None:
            return _fallback(env, "هیچ پوشه‌ی قابل‌نوشتنی برای کش نیست")
        try:
            prefix = find_binary(env, cache, arch, downloader)
        except Exception as e:  # noqa: BLE001
            return _fallback(env, f"دانلود باینری ناموفق: {type(e).__name__}: {str(e)[:120]}")
        if not prefix:
            return _fallback(env, f"معماری پشتیبانی‌نشده: {platform.system()}/{platform.machine()}")
        pairs = api_pairs(env)
        srv = None
        for i, pair in enumerate(pairs):
            srv = LocalBotApiServer(env, url, cache, prefix, popen=popen, health=health, api_pair=pair)
            if i:
                srv.wipe_bot_state(token)
            srv.start()
            if not srv.wait_healthy(wait_seconds):
                srv.kill()
                return _fallback(env, "سرور بالا نیومد (لاگ: telegram-bot-api/server.log زیر پوشه‌ی داده)")
            if not check(url, token):
                break
            # قبل از هر logOut از ابر: اگه سرور محلی بات رو قبول نکرد، جفت بعدی؛ آخرش ابری
            srv.kill()
            _log(f"لاگین بات با api_id {pair[0]} ({pair[2]}) رد شد (401، مثلاً API_ID_PUBLISHED_FLOOD)")
            if i + 1 == len(pairs):
                return _fallback(env, "سرور محلی لاگین بات رو با همه‌ی جفت‌های api_id رد کرد (401) - TELEGRAM_API_ID/HASH شخصی بذار")
            for _ in range(20):  # تا پورت آزاد بشه
                if not health(url):
                    break
                time.sleep(0.5)
        _log(f"api_id {srv.api_pair[0]} ({srv.api_pair[2]})")
        env["BOT_API_LOCAL_FILES_DIR"] = str(srv.work_dir)
        env[_ENSURED_ENV] = "1"
        _server = srv
        if supervise:
            srv.supervise()
        _log(f"✅ Local Bot API Server روی {url} بالا اومد (آپلود تا ۲ گیگ؛ پوشه: {srv.work_dir})")
        return "started"
    except Exception as e:  # noqa: BLE001 - هرگز کرش نکن
        return _fallback(env, f"{type(e).__name__}: {str(e)[:120]}")


def apply_to_settings(settings, env=None) -> str:
    """برای پروسه‌هایی که مستقیم (بدون run_all/run.py) اجرا می‌شن: اگه لانچر قبلاً
    چک کرده، کاری نمی‌کنه؛ وگرنه ensure می‌کنه و نتیجه رو روی settings می‌نویسه."""
    env = os.environ if env is None else env
    if not getattr(settings, "USE_LOCAL_BOT_API_SERVER", False):
        return "disabled"
    if env.get(_ENSURED_ENV) == "1":
        return "ensured"
    env.setdefault("LOCAL_BOT_API_URL", settings.LOCAL_BOT_API_URL)
    env.setdefault("DATA_DIR", settings.DATA_DIR)
    env.setdefault("BOT_API_LOCAL_FILES_DIR", settings.BOT_API_LOCAL_FILES_DIR)
    for k in ("TELEGRAM_API_ID", "TELEGRAM_API_HASH"):
        v = getattr(settings, k, None)
        if v and not env.get(k):
            env[k] = str(v)
    result = ensure_local_bot_api(env)
    if result == "fallback":
        settings.USE_LOCAL_BOT_API_SERVER = False
        if getattr(settings, "MAX_FILE_SIZE_MB", 50) > 50:
            settings.MAX_FILE_SIZE_MB = 50
    elif result == "started":
        settings.BOT_API_LOCAL_FILES_DIR = env["BOT_API_LOCAL_FILES_DIR"]
    return result


def _load_dotenv_into(env, path: Path) -> None:
    """کلیدهای Local Bot API از .env (بدون override env و بدون چاپ مقدار)."""
    keys = {"USE_LOCAL_BOT_API_SERVER", "LOCAL_BOT_API_URL", "DATA_DIR", "BOT_API_LOCAL_FILES_DIR",
            "TELEGRAM_API_ID", "TELEGRAM_API_HASH", "TELEGRAM_BOT_API_BINARY", "TELEGRAM_BOT_API_IMAGE",
            "BOT_API_AUTOSTART", "BOT_API_WAIT_SECONDS"}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        if k in keys and k not in env:
            env[k] = v.strip().strip('"').strip("'")


def ensure_for_launcher(root: Path) -> str:
    """صدا زده‌شده از run_all.py / run.py قبل از اجرای پروسه‌ها؛ نتیجه تو os.environ
    می‌ره تا همه‌ی پروسه‌های فرزند (بات/ورکر/وب/انبار) همون تصمیم رو بگیرن."""
    _load_dotenv_into(os.environ, Path(root) / ".env")
    return ensure_local_bot_api(os.environ)


def install_binary(dest: Path, image: Optional[str] = None,
                   downloader: Callable[..., Path] = download_image) -> str:
    """نصب باینری رسمی telegram-bot-api (از ایمیج aiogram، بدون Docker) تو dest؛
    خروجی: دستور اجرا (shell-quoted) برای ExecStart سرویس systemd (deploy.sh)."""
    import shlex

    arch = detect_arch()
    if not arch:
        raise RuntimeError(f"معماری پشتیبانی نمی‌شه: {platform.system()} {platform.machine()}")
    root = Path(dest) / f"bin-{arch}"
    if not (root / ".complete").is_file():
        downloader(arch, root, image or DEFAULT_IMAGE)
    return " ".join(shlex.quote(x) for x in launcher_prefix(root))


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "install-binary":
        print(install_binary(Path(sys.argv[2]), os.environ.get("TELEGRAM_BOT_API_IMAGE")))
    else:
        print(ensure_for_launcher(Path(__file__).resolve().parent.parent))
