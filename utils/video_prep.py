"""
آماده‌سازی فایل ویدیویی برای ارسالِ «قابل‌پخش» تو تلگرام (send_video + supports_streaming).

- probe(path): با ffprobe کانتینر/کدک/مدت/ابعاد رو می‌خونه (اگه ffprobe نبود → None).
- looks_like_video(...): بر اساس پسوند، Content-Type یا ffprobe.
- moov_after_mdat(path): با خوندنِ هدرِ باکس‌های سطح‌بالای MP4 (بدون ffmpeg) می‌فهمه
  اتم moov تهِ فایله یا نه. اگه آخر باشه تلگرام تا کل فایل دانلود نشه پخش نمی‌کنه.
- prepare_for_telegram(path): پسوندِ گم‌شده رو اضافه می‌کنه، moov رو با
  «ffmpeg -c copy -movflags +faststart» (بدون re-encode) جلو می‌بره، و کانتینرهایی
  که تلگرام استریم نمی‌کنه (mkv/avi/…) رو اگه کدک‌ها اجازه بدن با -c copy به mp4
  تبدیل می‌کنه. هیچ‌وقت re-encode نمی‌کنه؛ ffmpeg نبود → همون فایل.
- make_thumbnail(path, out): یه فریم 320px برای thumbnail.
"""
from __future__ import annotations

import json
import logging
import shutil
import struct
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

VIDEO_EXTS = (".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v", ".3gp", ".ts", ".flv", ".wmv", ".mpg", ".mpeg")
_MP4_FAMILY = ("mov", "mp4", "m4a", "3gp", "3g2", "mj2")
_VIDEO_FORMATS = _MP4_FAMILY + ("matroska", "webm", "avi", "mpegts", "flv", "asf", "mpeg")
_MP4_OK_VCODECS = ("h264", "hevc", "mpeg4", "av1")
_MP4_OK_ACODECS = ("aac", "mp3", "ac3", "eac3", "alac", "opus")


@dataclass
class VideoInfo:
    format_name: str
    duration: Optional[int]
    width: Optional[int]
    height: Optional[int]
    vcodec: Optional[str]
    acodec: Optional[str]

    @property
    def is_mp4_family(self) -> bool:
        return any(f in self.format_name.split(",") for f in _MP4_FAMILY)

    @property
    def is_video(self) -> bool:
        fmts = self.format_name.split(",")
        return bool(self.vcodec) and any(f in fmts for f in _VIDEO_FORMATS) and self.vcodec not in (
            "mjpeg", "png", "gif", "bmp", "webp",
        )

    def default_ext(self) -> str:
        fmts = self.format_name.split(",")
        if self.is_mp4_family:
            return ".mp4"
        if "webm" in fmts and self.vcodec in ("vp8", "vp9", "av1"):
            return ".webm"
        if "matroska" in fmts:
            return ".mkv"
        for f, e in (("avi", ".avi"), ("mpegts", ".ts"), ("flv", ".flv"), ("asf", ".wmv"), ("mpeg", ".mpg")):
            if f in fmts:
                return e
        return ".mp4"


def has_ffmpeg() -> bool:
    return bool(shutil.which("ffmpeg"))


def probe(path) -> Optional[VideoInfo]:
    if not shutil.which("ffprobe"):
        return None
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)],
            capture_output=True, timeout=60,
        )
        if r.returncode != 0:
            return None
        d = json.loads(r.stdout or b"{}")
    except Exception as e:  # noqa: BLE001
        logger.warning(f"ffprobe failed: {e}")
        return None
    fmt = d.get("format") or {}
    v = next((s for s in d.get("streams", []) if s.get("codec_type") == "video"
              and not (s.get("disposition") or {}).get("attached_pic")), None)
    a = next((s for s in d.get("streams", []) if s.get("codec_type") == "audio"), None)
    dur = None
    for src in (fmt.get("duration"), (v or {}).get("duration")):
        try:
            if src is not None:
                dur = int(round(float(src)))
                break
        except (TypeError, ValueError):
            pass
    return VideoInfo(
        format_name=str(fmt.get("format_name") or ""),
        duration=dur,
        width=(v or {}).get("width"),
        height=(v or {}).get("height"),
        vcodec=(v or {}).get("codec_name"),
        acodec=(a or {}).get("codec_name"),
    )


def looks_like_video(path, content_type: Optional[str] = None, info: Optional[VideoInfo] = None) -> bool:
    if str(path).lower().endswith(VIDEO_EXTS):
        return True
    if (content_type or "").lower().startswith("video/"):
        return True
    return bool(info and info.is_video)


def moov_after_mdat(path) -> bool:
    """True یعنی فایل MP4/MOV ـه و اتم moov بعد از mdat اومده (faststart نیست)."""
    try:
        size = Path(path).stat().st_size
        with open(path, "rb") as f:
            pos = 0
            seen_mdat = False
            for _ in range(10000):
                if pos + 8 > size:
                    return False
                f.seek(pos)
                hdr = f.read(8)
                if len(hdr) < 8:
                    return False
                box_size, box_type = struct.unpack(">I4s", hdr)
                if box_size == 1:
                    ext = f.read(8)
                    if len(ext) < 8:
                        return False
                    box_size = struct.unpack(">Q", ext)[0]
                elif box_size == 0:
                    box_size = size - pos
                if box_size < 8:
                    return False
                if box_type == b"moov":
                    return seen_mdat
                if box_type == b"mdat":
                    seen_mdat = True
                elif pos == 0 and box_type not in (b"ftyp", b"free", b"skip", b"wide", b"pdin", b"moof", b"styp"):
                    return False   # MP4 نیست
                pos += box_size
    except OSError:
        return False
    return False


def _ffmpeg_copy(src: Path, dst: Path, timeout: int = 1800) -> bool:
    cmd = [
        "ffmpeg", "-y", "-v", "error", "-i", str(src),
        "-map", "0:v:0?", "-map", "0:a?", "-c", "copy", "-movflags", "+faststart",
        "-f", "mp4", str(dst),
    ]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=timeout)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"ffmpeg remux failed: {e}")
        return False
    if r.returncode != 0 or not dst.exists() or dst.stat().st_size == 0:
        logger.warning(f"ffmpeg remux failed rc={r.returncode}: {r.stderr[-300:]!r}")
        dst.unlink(missing_ok=True)
        return False
    return True


def _with_suffix(path: Path, ext: str) -> Path:
    return path.with_name(path.name + ext) if not path.suffix.lower() == ext else path


def prepare_for_telegram(path, content_type: Optional[str] = None) -> tuple[Path, Optional[VideoInfo]]:
    """
    مسیرِ (احتمالاً جدیدِ) فایل + اطلاعات ffprobe رو برمی‌گردونه. اگه ویدیو نبود
    همون مسیر و info (یا None) برمی‌گرده. کارهای سنگین همه -c copy ان.
    """
    path = Path(path)
    info = probe(path)
    if not looks_like_video(path, content_type, info):
        return path, info

    # ۱) پسوند گم‌شده (مثلاً اسم بریده‌شده) → از روی کانتینر واقعی
    if not path.name.lower().endswith(VIDEO_EXTS):
        ext = info.default_ext() if info else ".mp4"
        new = _with_suffix(path, ext)
        try:
            path.rename(new)
            path = new
        except OSError as e:
            logger.warning(f"rename to add extension failed: {e}")

    if not has_ffmpeg() or not info:
        return path, info

    # ۲) MP4 با moov تهِ فایل → faststart (بدون re-encode)
    if info.is_mp4_family:
        if moov_after_mdat(path):
            tmp = path.with_name(path.stem + ".faststart.tmp.mp4")
            if _ffmpeg_copy(path, tmp):
                final = path if path.suffix.lower() in (".mp4", ".m4v", ".mov") else path.with_suffix(".mp4")
                path.unlink(missing_ok=True)
                tmp.rename(final)
                path = final
                logger.info(f"faststart remux done: {path.name}")
        return path, info

    # ۳) کانتینر غیر MP4 (mkv/avi/ts/flv/…) با کدک‌های سازگار → mp4 با -c copy
    #    (webm با vp8/vp9 رو دست نمی‌زنیم؛ تو mp4 جا نمی‌شه و re-encode نمی‌کنیم)
    if info.vcodec in _MP4_OK_VCODECS and (info.acodec is None or info.acodec in _MP4_OK_ACODECS):
        dst = path.with_suffix(".mp4")
        if dst == path:
            dst = path.with_name(path.stem + ".remux.mp4")
        if _ffmpeg_copy(path, dst):
            path.unlink(missing_ok=True)
            path = dst
            info = probe(path) or info
            logger.info(f"remuxed to mp4 (copy): {path.name}")
    return path, info


def make_thumbnail(video_path, out_path, duration: Optional[int] = None) -> Optional[Path]:
    if not has_ffmpeg():
        return None
    out_path = Path(out_path)
    seeks = []
    if duration and duration > 4:
        seeks.append(str(min(max(duration * 0.1, 1), 60)))
    seeks += ["1", "0"]
    for ss in seeks:
        try:
            r = subprocess.run(
                ["ffmpeg", "-y", "-v", "error", "-ss", ss, "-i", str(video_path), "-frames:v", "1",
                 "-vf", "scale=320:-2", str(out_path)],
                capture_output=True, timeout=60,
            )
            if r.returncode == 0 and out_path.exists() and out_path.stat().st_size > 0:
                return out_path
        except Exception as e:  # noqa: BLE001
            logger.warning(f"thumbnail failed at {ss}s: {e}")
    return None
