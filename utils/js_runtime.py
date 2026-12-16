"""
رانتایم JavaScript برای yt-dlp (حل چالش‌های n/sig یوتیوب با EJS).

بدون رانتایم JS، yt-dlp روی یوتیوب فقط کلاینت‌های محدود داره («No supported JavaScript
runtime could be found») و روی IP دیتاسنتر تقریباً همیشه «Sign in to confirm you're not a bot»
می‌گیره. ترتیب انتخاب:
  ۱) YTDLP_JS_RUNTIMES از env (مثلاً "node:/usr/bin/node" یا "deno")
  ۲) deno / node (≥20) / bun تو PATH یا DATA_DIR/bin
  ۳) اگه JS_RUNTIME_INSTALL=1: دانلود باینری رسمی Node (فقط bin/node از tar.xz رسمی nodejs.org)
     تو DATA_DIR/bin
نتیجه تو env «YTDLP_JS_RUNTIMES» ست می‌شه و utils/ytdlp_wrap.py به هر اجرای yt-dlp
«--js-runtimes ...» اضافه می‌کنه.

QuickJS عمداً خودکار انتخاب نمی‌شه: روی player یوتیوب ~۲۵۰ مگ RAM می‌گیره حتی با کش
پیش‌پردازش (Node با کش: ~۵۶ مگ) - روی هاست ۵۱۲ مگی باعث OOM و ری‌استارت کانتینر شد.
"""
from __future__ import annotations

import json
import lzma
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import urllib.request
from pathlib import Path
from typing import Optional

NODE_FALLBACK_VERSION = "v22.23.5"
_ARCH = {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64", "arm64": "arm64"}


def _log(msg: str) -> None:
    print(f"[js-runtime] {msg}", flush=True)


def _version(path: str) -> Optional[str]:
    try:
        r = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=20)
        return (r.stdout or r.stderr).strip().splitlines()[0] if r.returncode == 0 else None
    except Exception:
        return None


def _node_ok(path: str) -> bool:
    v = _version(path) or ""
    try:
        return int(v.lstrip("v").split(".")[0]) >= 20
    except ValueError:
        return False


def find_runtime(data_dir: Optional[str] = None) -> Optional[str]:
    """«name:path» یا None."""
    explicit = (os.environ.get("YTDLP_JS_RUNTIMES") or "").strip()
    if explicit:
        return explicit
    extra = str(Path(data_dir or os.environ.get("DATA_DIR") or "/tmp") / "bin")
    search = extra + os.pathsep + os.environ.get("PATH", "")
    for name in ("deno", "node", "bun"):
        p = shutil.which(name, path=search)
        if not p:
            continue
        if name == "node" and not _node_ok(p):
            continue
        if name != "node" and not _version(p):
            continue
        return f"{name}:{p}"
    return None


def _latest_node(major: str) -> str:
    try:
        with urllib.request.urlopen("https://nodejs.org/dist/index.json", timeout=20) as r:
            for item in json.load(r):
                if str(item.get("version", "")).startswith(major + "."):
                    return item["version"]
    except Exception:
        pass
    return NODE_FALLBACK_VERSION


def install_node(data_dir: Optional[str] = None) -> Optional[str]:
    """فقط bin/node از tar.xz رسمی (~۳۰ مگ دانلود، ~۱۲۰ مگ روی دیسک)، به‌صورت stream."""
    arch = _ARCH.get(platform.machine().lower())
    if not arch:
        _log(f"unsupported arch {platform.machine()}")
        return None
    bindir = Path(data_dir or os.environ.get("DATA_DIR") or "/tmp") / "bin"
    bindir.mkdir(parents=True, exist_ok=True)
    dst = bindir / "node"
    if dst.exists() and _node_ok(str(dst)):
        return str(dst)
    ver = os.environ.get("NODE_VERSION") or _latest_node("v22")
    url = f"https://nodejs.org/dist/{ver}/node-{ver}-linux-{arch}.tar.xz"
    tmp = bindir / ".node.tmp"
    try:
        with urllib.request.urlopen(url, timeout=60) as r, lzma.open(r) as xz, tarfile.open(fileobj=xz, mode="r|") as t:
            for m in t:
                if m.isfile() and m.name.endswith("/bin/node"):
                    src = t.extractfile(m)
                    with open(tmp, "wb") as f:
                        shutil.copyfileobj(src, f, 1 << 20)
                    break
        if not tmp.exists():
            _log("bin/node not found in archive")
            return None
        tmp.chmod(0o755)
        os.replace(tmp, dst)
    except Exception as e:  # noqa: BLE001
        tmp.unlink(missing_ok=True)
        _log(f"node install failed: {type(e).__name__}: {e}")
        return None
    if not _node_ok(str(dst)):
        _log("installed node does not run")
        return None
    _log(f"installed node {ver} ({dst.stat().st_size >> 20} MB)")
    return str(dst)


def warm_player_cache(timeout: int = 180) -> bool:
    """پیش‌پردازش player فعلی یوتیوب تو یه پروسه‌ی جدا (قبل از بالا اومدن بات)."""
    if os.environ.get("YTDLP_EJS_WARM", "1").strip().lower() in ("0", "false", "no", "off"):
        return False
    boot = Path(__file__).resolve().parent / "ytdlp_boot.py"
    try:
        r = subprocess.run([sys.executable, str(boot), "--nn-warm"], capture_output=True, text=True, timeout=timeout)
        msg = (r.stderr or "").strip().splitlines()[-1:] or [f"rc={r.returncode}"]
        _log(msg[0][:200])
        return r.returncode == 0
    except Exception as e:  # noqa: BLE001
        _log(f"warm failed: {type(e).__name__}")
        return False


def ensure_for_launcher(data_dir: Optional[str] = None) -> str:
    rt = find_runtime(data_dir)
    if not rt and os.environ.get("JS_RUNTIME_INSTALL", "").strip().lower() in ("1", "true", "yes", "on"):
        p = install_node(data_dir)
        if p:
            rt = f"node:{p}"
    if not rt:
        return "none (YouTube: limited clients)"
    os.environ["YTDLP_JS_RUNTIMES"] = rt
    warmed = warm_player_cache()
    return f"{rt}{' (player cache warm)' if warmed else ''}"
