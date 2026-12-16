"""
پراکسی SOCKS5 محلی روی Cloudflare WARP (بدون root، بدون TUN): wgcf یه اکانت رایگان
WARP می‌سازه و wireproxy همون پروفایل WireGuard رو تو فضای کاربر به SOCKS5 تبدیل می‌کنه.

کاربرد: فقط مسیر جایگزینِ یوتیوب وقتی IP دیتاسنتر سرور به بات‌چک می‌خوره
(utils/ytdlp_wrap.py با YT_FALLBACK_PROXY). روی هاستی که UDP بیرونی بسته‌ست، با یه لاگ
رد می‌شه و هیچ‌وقت کرش نمی‌کنه.

فعال‌سازی: WARP_PROXY=1  (پورت: WARP_PROXY_PORT، پیش‌فرض 40000)
باینری‌ها و پروفایل زیر DATA_DIR/warp (روی Hostless /root که قابل‌نوشتنه).
"""
from __future__ import annotations

import io
import os
import platform
import socket
import subprocess
import sys
import tarfile
import time
import urllib.request
from pathlib import Path

WGCF_VER = "2.2.29"
WIREPROXY_VER = "1.0.9"
_ARCH = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}


def _log(msg: str) -> None:
    print(f"[warp] {msg}", file=sys.stderr, flush=True)


def _port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1.5):
            return True
    except OSError:
        return False


def _fetch(url: str, timeout: int = 90) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "nn-warp/1"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _socks_ok(port: int, timeout: float = 12.0) -> bool:
    """SOCKS5 CONNECT واقعی به 1.1.1.1:443 از پشت تونل (جواب موفق = WireGuard وصله)."""
    try:
        s = socket.create_connection(("127.0.0.1", port), timeout=timeout)
        s.settimeout(timeout)
        s.sendall(b"\x05\x01\x00")
        if s.recv(2) != b"\x05\x00":
            return False
        s.sendall(b"\x05\x01\x00\x01" + bytes([1, 1, 1, 1]) + (443).to_bytes(2, "big"))
        rep = s.recv(10)
        s.close()
        return len(rep) >= 2 and rep[1] == 0
    except Exception:
        return False


def ensure(data_dir: str | None = None) -> str | None:
    """SOCKS URL (socks5h://127.0.0.1:PORT) یا None. هیچ‌وقت exception نمی‌ده."""
    try:
        if os.environ.get("WARP_PROXY", "").strip().lower() not in ("1", "true", "yes", "on"):
            return None
        port = int(os.environ.get("WARP_PROXY_PORT", "40000") or 40000)
        url = f"socks5h://127.0.0.1:{port}"
        if _port_open(port):
            return url
        arch = _ARCH.get(platform.machine().lower())
        if not arch:
            _log(f"معماری پشتیبانی نمی‌شه: {platform.machine()}")
            return None
        base = Path(data_dir or os.environ.get("DATA_DIR") or "/tmp") / "warp"
        base.mkdir(parents=True, exist_ok=True)
        wgcf = base / "wgcf"
        wp = base / "wireproxy"
        if not wgcf.exists():
            wgcf.write_bytes(_fetch(
                f"https://github.com/ViRb3/wgcf/releases/download/v{WGCF_VER}/wgcf_{WGCF_VER}_linux_{arch}"
            ))
            wgcf.chmod(0o755)
        if not wp.exists():
            blob = _fetch(
                f"https://github.com/whyvl/wireproxy/releases/download/v{WIREPROXY_VER}/wireproxy_linux_{arch}.tar.gz"
            )
            with tarfile.open(fileobj=io.BytesIO(blob)) as t:
                member = next(m for m in t.getmembers() if m.name.endswith("wireproxy"))
                wp.write_bytes(t.extractfile(member).read())
            wp.chmod(0o755)
        profile = base / "wgcf-profile.conf"
        if not profile.exists():
            for args in (["register", "--accept-tos"], ["generate"]):
                r = subprocess.run([str(wgcf), *args], cwd=base, capture_output=True, text=True, timeout=60)
                if r.returncode != 0:
                    _log(f"wgcf {args[0]} ناموفق: {(r.stderr or r.stdout)[-200:]}")
                    return None
        conf = base / "wireproxy.conf"
        conf.write_text(f"WGConfig = {profile}\n\n[Socks5]\nBindAddress = 127.0.0.1:{port}\n")
        subprocess.Popen(
            [str(wp), "-s", "-c", str(conf)], cwd=base,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
            # Go: GC تهاجمی‌تر تا رو هاست ۵۱۲ مگی RAM کمتری بگیره
            env={**os.environ, "GOGC": os.environ.get("WARP_GOGC", "25"), "GOMEMLIMIT": os.environ.get("WARP_GOMEMLIMIT", "24MiB")},
        )
        deadline = time.time() + 25
        while time.time() < deadline:
            if _port_open(port) and _socks_ok(port):
                _log(f"آماده: {url}")
                return url
            time.sleep(1.5)
        _log("wireproxy بالا اومد ولی ترافیک از WARP رد نشد (UDP بسته‌ست؟) - رد شد")
        return None
    except Exception as e:
        _log(f"راه‌اندازی ناموفق: {type(e).__name__}: {e}")
        return None
