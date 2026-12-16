"""
آماده‌سازی فایل ویدیویی برای ارسالِ «قابل‌پخش» تو تلگرام (send_video + supports_streaming).

- probe(path): با ffprobe کانتینر/کدک/مدت/ابعاد رو می‌خونه (اگه ffprobe نبود → None).
- looks_like_video(...): بر اساس پسوند، Content-Type یا ffprobe.
- moov_after_mdat(path): با خوندنِ هدرِ باکس‌های سطح‌بالای MP4 (بدون ffmpeg) می‌فهمه
  اتم moov تهِ فایله یا نه. اگه آخر باشه تلگرام تا کل فایل دانلود نشه پخش نمی‌کنه.
- prepare_for_telegram(path): پسوندِ گم‌شده رو اضافه می‌کنه، moov رو با
  «ffmpeg -c copy -movflags +faststart» (بدون re-encode) جلو می‌بره، و کانتینرهایی
  که تلگرام استریم نمی‌کنه (mkv/avi/…) رو اگه کدک‌ها اجازه بدن با -c copy به mp4
  تبدیل می‌کنه. GOP بلند: اول I-frameهای open-GOP رو تو stss علامت می‌زنه (بدون
  re-encode، utils/mp4_sync)؛ فقط اگه باز هم فاصله زیاد بود re-encode بودجه‌دار.
- make_thumbnail(path, out): یه فریم 320px برای thumbnail.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import struct
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)


def _thr() -> list[str]:
    """['-threads','1'] تو حالت کم‌حافظه (utils/lowmem)؛ ffmpeg وگرنه به تعداد CPUهای میزبان ترد می‌سازه."""
    try:
        from utils import lowmem

        return lowmem.thread_args()
    except Exception:  # noqa: BLE001
        return []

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


def _ffmpeg_copy(src: Path, dst: Path, timeout: int = 1800, audio_codec: Optional[str] = None) -> bool:
    """remux بدون re-encode به MP4 «معمولی» (غیر fragmented) با moov اول فایل و
    تایم‌استمپ‌های تمیز: -avoid_negative_ts make_zero شروع منفی/جابه‌جا رو صفر می‌کنه،
    aac_adtstoasc هدر ADTS (از TS/HLS) رو برای MP4 درست می‌کنه."""
    cmd = [
        "ffmpeg", "-y", "-v", "error", "-fflags", "+genpts", "-i", str(src),
        "-map", "0:v:0?", "-map", "0:a?", "-c", "copy",
    ]
    if audio_codec == "aac":
        cmd += ["-bsf:a", "aac_adtstoasc"]
    cmd += [
        "-avoid_negative_ts", "make_zero", "-max_interleave_delta", "0",
        "-movflags", "+faststart", "-f", "mp4", str(dst),
    ]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=timeout)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"ffmpeg remux failed: {e}")
        dst.unlink(missing_ok=True)
        return False
    if r.returncode != 0 or not dst.exists() or dst.stat().st_size == 0:
        logger.warning(f"ffmpeg remux failed rc={r.returncode}: {r.stderr[-300:]!r}")
        dst.unlink(missing_ok=True)
        return False
    return True


def mp4_layout(path) -> dict:
    """باکس‌های سطح‌بالای MP4: {'moov_first': bool, 'fragmented': bool, 'is_mp4': bool}.
    fragmented (moof) یعنی ایندکس تو تیکه‌هاست نه moov - پلیر تلگرام روش بد seek می‌کنه."""
    out = {"moov_first": False, "fragmented": False, "is_mp4": False}
    try:
        size = Path(path).stat().st_size
        with open(path, "rb") as f:
            pos = 0
            seen_mdat = False
            for _ in range(200000):
                if pos + 8 > size:
                    break
                f.seek(pos)
                hdr = f.read(8)
                if len(hdr) < 8:
                    break
                box_size, box_type = struct.unpack(">I4s", hdr)
                if box_size == 1:
                    ext = f.read(8)
                    if len(ext) < 8:
                        break
                    box_size = struct.unpack(">Q", ext)[0]
                elif box_size == 0:
                    box_size = size - pos
                if box_size < 8:
                    break
                if pos == 0:
                    if box_type not in (b"ftyp", b"free", b"skip", b"wide", b"pdin", b"moof", b"styp", b"moov"):
                        return out
                    out["is_mp4"] = True
                if box_type == b"moov":
                    out["moov_first"] = not seen_mdat
                elif box_type == b"mdat":
                    seen_mdat = True
                elif box_type == b"moof":
                    out["fragmented"] = True
                pos += box_size
    except OSError:
        pass
    return out


@dataclass
class TimingInfo:
    packets: int
    non_monotonic: int        # DTS برگشتی/تکراری (پرش تصویر، کرش موقع seek)
    big_gaps: int             # فاصله‌ی بیش از ۱ ثانیه بین فریم‌ها (تیکه‌ی گم‌شده)
    first_pts: Optional[float]
    max_keyframe_interval: Optional[float]

    @property
    def broken(self) -> bool:
        return self.non_monotonic > 0 or self.big_gaps > 0 or (self.first_pts or 0) > 0.5 or (self.first_pts or 0) < 0


def video_timing(path, timeout: int = 120) -> Optional[TimingInfo]:
    """فقط هدر پکت‌های ویدیو رو می‌خونه (دیکود نمی‌کنه، چند ثانیه برای یه فیلم یه‌ساعته)."""
    if not shutil.which("ffprobe"):
        return None
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
             "packet=pts_time,dts_time,flags", "-of", "csv=p=0", str(path)],
            capture_output=True, timeout=timeout,
        )
        if r.returncode != 0:
            return None
    except Exception as e:  # noqa: BLE001
        logger.warning(f"ffprobe packets failed: {e}")
        return None
    dts: list[float] = []
    keys: list[float] = []
    first_pts = None
    for line in r.stdout.decode(errors="ignore").splitlines():
        parts = line.strip().split(",")
        if len(parts) < 3:
            continue
        try:
            pts = float(parts[0]) if parts[0] not in ("", "N/A") else None
            d = float(parts[1]) if parts[1] not in ("", "N/A") else None
        except ValueError:
            continue
        if pts is not None and (first_pts is None or pts < first_pts):
            first_pts = pts
        if d is not None:
            dts.append(d)
        if "K" in parts[2] and pts is not None:
            keys.append(pts)
    if not dts:
        return None
    nm = sum(1 for a, b in zip(dts, dts[1:]) if b <= a)
    gaps = sum(1 for a, b in zip(dts, dts[1:]) if b - a > 1.0)
    keys.sort()
    kis = [b - a for a, b in zip(keys, keys[1:])]
    if keys and dts:
        kis.append(max(dts) - keys[-1])
    return TimingInfo(len(dts), nm, gaps, first_pts, max(kis) if kis else None)


# GOP بلند (مثلاً پورن‌هاب: یه keyframe هر ۱۰.۷ ثانیه) تو پلیر استریم تلگرام یعنی هر seek
# باید ۱۰-۲۰ ثانیه ویدیو رو بگیره و از اول GOP دیکود کنه → پرش تصویر/بیرون انداختن.
# فقط با re-encode درست می‌شه؛ رو 1vCPU، 1080p superfast ~۰.۵x realtime ـه، پس فقط وقتی
# هزینه‌ی تخمینی زیر سقف باشه (کلیپ‌های کوتاه یا رزولوشن پایین).
REGOP_MAX_KEYINT = 5.0
SYNC_MARK_MIN_KEYINT = 4.0          # بیشتر از این → I-frameهای open-GOP رو sync علامت بزن
REGOP_TARGET_GOP_SECONDS = 2
REGOP_COST_PER_SECOND_1080P = 2.2   # ثانیه‌ی CPU به ازای هر ثانیه ویدیوی 1080p (superfast، مستر)


def regop_memory_mb(info: "VideoInfo") -> int:
    """RAM تخمینی re-encode تک‌ترد (x264 superfast): اندازه‌گیری 1080p≈۱۸۰ مگ، 4K≈۶۱۰ مگ."""
    if not info or not info.width or not info.height:
        return 400
    return int(40 + 145 * (info.width * info.height) / (1920 * 1080))


def regop_cost_estimate(info: "VideoInfo") -> Optional[float]:
    if not info or not info.duration or not info.width or not info.height:
        return None
    return info.duration * (info.width * info.height) / (1920 * 1080) * REGOP_COST_PER_SECOND_1080P


def _ffmpeg_regop(src: Path, dst: Path, fps_hint: Optional[float], timeout: int) -> bool:
    g = int(round((fps_hint or 30) * REGOP_TARGET_GOP_SECONDS)) or 60
    cmd = [
        "ffmpeg", "-y", "-v", "error", *_thr(), "-i", str(src),
        "-map", "0:v:0", "-map", "0:a?",
        "-c:v", "libx264", "-preset", "superfast", "-crf", "22", "-pix_fmt", "yuv420p", *_thr(),
        "-g", str(g), "-keyint_min", str(max(1, g // 2)), "-sc_threshold", "40",
        "-c:a", "copy", "-avoid_negative_ts", "make_zero",
        "-movflags", "+faststart", "-f", "mp4", str(dst),
    ]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=timeout)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"ffmpeg re-GOP failed: {e}")
        dst.unlink(missing_ok=True)
        return False
    if r.returncode != 0 or not dst.exists() or dst.stat().st_size == 0:
        logger.warning(f"ffmpeg re-GOP failed rc={r.returncode}: {r.stderr[-300:]!r}")
        dst.unlink(missing_ok=True)
        return False
    return True


def _fps(path) -> Optional[float]:
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=avg_frame_rate,r_frame_rate",
             "-of", "csv=p=0", str(path)], capture_output=True, timeout=30,
        )
        for v in r.stdout.decode().strip().split(","):
            if "/" in v:
                a, b = v.split("/")
                if float(b) > 0 and 1 < float(a) / float(b) < 121:
                    return float(a) / float(b)
    except Exception:  # noqa: BLE001
        pass
    return None


def _mark_open_gop_sync(path: Path) -> Optional[float]:
    """I-frameهای open-GOP → stss (درجا، با فایل موقت). بیشترین فاصله‌ی بین sync sampleها
    (ثانیه، از روی خود stss) رو بعد از کار برمی‌گردونه؛ None یعنی فایل پشتیبانی نشد."""
    from utils import mp4_sync

    tmp = path.with_name(path.stem + ".sync.tmp.mp4")
    try:
        res = mp4_sync.mark_intra_sync_samples(path, tmp, min_gap_seconds=SYNC_MARK_MIN_KEYINT)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"open-GOP sync marking failed ({e}); keeping file as-is")
        tmp.unlink(missing_ok=True)
        return None
    if res is None:
        tmp.unlink(missing_ok=True)
        return None
    if not res.changed:
        tmp.unlink(missing_ok=True)
        return res.max_gap_before
    # قبل از جایگزینی: ffprobe باید همون تعداد پکت رو با تایم‌استمپ سالم بخونه
    t1, t2 = video_timing(path), video_timing(tmp)
    if not t2 or (t1 and t2.packets != t1.packets) or t2.non_monotonic > (t1.non_monotonic if t1 else 0):
        logger.warning("open-GOP sync marking produced an unexpected file; keeping original")
        tmp.unlink(missing_ok=True)
        return res.max_gap_before
    os.replace(tmp, path)
    logger.info(
        f"open-GOP sync marked: stss {res.old_sync}->{res.new_sync}, max seek gap "
        f"{res.max_gap_before:.1f}s -> {res.max_gap_after:.1f}s (no re-encode): {path.name}"
    )
    return res.max_gap_after


def _with_suffix(path: Path, ext: str) -> Path:
    return path.with_name(path.name + ext) if not path.suffix.lower() == ext else path


def prepare_for_telegram(path, content_type: Optional[str] = None, regop_budget: float = 0) -> tuple[Path, Optional[VideoInfo]]:
    """
    مسیرِ (احتمالاً جدیدِ) فایل + اطلاعات ffprobe رو برمی‌گردونه. اگه ویدیو نبود
    همون مسیر و info (یا None) برمی‌گرده.

    تضمین برای هر ویدیویی که به تلگرام می‌ره (همه‌ی سایت‌ها/مسیرها/کیفیت‌ها):
    MP4 معمولی (نه fragmented)، moov اول فایل (+faststart)، تایم‌استمپ پیوسته از صفر.
    همه -c copy ان؛ re-encode فقط برای GOP خیلی بلند و فقط اگه هزینه‌ش زیر regop_budget
    (ثانیه‌ی CPU تخمینی) باشه.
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

    if not has_ffmpeg() or not info or not info.vcodec:
        return path, info

    final = path if path.suffix.lower() in (".mp4", ".m4v", ".mov") else path.with_suffix(".mp4")

    # ۲) MP4: اگه moov آخره، fragmented ـه یا تایم‌استمپ خرابه → remux تمیز
    if info.is_mp4_family:
        lay = mp4_layout(path)
        timing = video_timing(path)
        reasons = []
        if not lay["moov_first"]:
            reasons.append("moov-at-end")
        if lay["fragmented"]:
            reasons.append("fragmented")
        if timing and timing.broken:
            reasons.append(f"timestamps(nonmono={timing.non_monotonic},gaps={timing.big_gaps},start={timing.first_pts})")
        if reasons:
            tmp = path.with_name(path.stem + ".clean.tmp.mp4")
            if _ffmpeg_copy(path, tmp, audio_codec=info.acodec):
                path.unlink(missing_ok=True)
                tmp.rename(final)
                path = final
                info = probe(path) or info
                logger.info(f"clean remux ({', '.join(reasons)}): {path.name}")
    # ۳) کانتینر غیر MP4 (mkv/avi/ts/flv/…) با کدک‌های سازگار → mp4 با -c copy
    #    (webm با vp8/vp9 رو دست نمی‌زنیم؛ تو mp4 جا نمی‌شه)
    elif info.vcodec in _MP4_OK_VCODECS and (info.acodec is None or info.acodec in _MP4_OK_ACODECS):
        dst = path.with_suffix(".mp4")
        if dst == path:
            dst = path.with_name(path.stem + ".remux.mp4")
        if _ffmpeg_copy(path, dst, audio_codec=info.acodec):
            path.unlink(missing_ok=True)
            path = dst
            info = probe(path) or info
            logger.info(f"remuxed to mp4 (copy): {path.name}")
        timing = None
    else:
        return path, info

    # ۴) GOP بلند (IDR دیر به دیر، مثلاً پورن‌هاب هر ۱۰.۷ ثانیه):
    #   الف) بدون re-encode: I-frameهای open-GOP رو تو stss به‌عنوان sync علامت می‌زنیم
    #        (فقط moov عوض می‌شه، چند ده میلی‌ثانیه). تست واقعی تو تلگرام: seek مثل re-encode.
    #   ب) اگه هنوز فاصله‌ی sync بیشتر از REGOP_MAX_KEYINT بود → re-encode بودجه‌دار.
    if path.suffix.lower() in (".mp4", ".m4v", ".mov"):
        keyint = _mark_open_gop_sync(path)
        if keyint is None:            # کدک/ساختار پشتیبانی‌نشده → همون معیار قبلی (ffprobe)
            t = video_timing(path)
            keyint = t.max_keyframe_interval if t else None
        if regop_budget > 0 and path.suffix.lower() == ".mp4" and keyint and keyint > REGOP_MAX_KEYINT:
            cost = regop_cost_estimate(info)
            need_mb = regop_memory_mb(info)
            try:
                from utils import lowmem

                mem_ok = lowmem.can_afford(need_mb)
            except Exception:  # noqa: BLE001
                mem_ok = True
            if not mem_ok:
                # re-encode جا نمی‌شه: فایل همون‌طور (remux + stss) می‌ره، کانتینر OOM نمی‌شه
                logger.info(f"long GOP ({keyint:.1f}s) left as-is: re-encode needs ~{need_mb}MB RAM, not available")
            elif cost is not None and cost <= regop_budget:
                tmp = path.with_name(path.stem + ".gop.tmp.mp4")
                if _ffmpeg_regop(path, tmp, _fps(path), timeout=int(regop_budget * 3) + 60):
                    path.unlink(missing_ok=True)
                    tmp.rename(path)
                    info = probe(path) or info
                    logger.info(f"re-GOP done (keyint {keyint:.1f}s -> {REGOP_TARGET_GOP_SECONDS}s): {path.name}")
            else:
                logger.info(
                    f"long GOP ({keyint:.1f}s) left as-is: est. re-encode {cost and round(cost)}s > budget {regop_budget}s"
                )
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
                ["ffmpeg", "-y", "-v", "error", "-ss", ss, *_thr(), "-i", str(video_path), "-frames:v", "1",
                 "-vf", "scale=320:-2", *_thr(), str(out_path)],
                capture_output=True, timeout=60,
            )
            if r.returncode == 0 and out_path.exists() and out_path.stat().st_size > 0:
                return out_path
        except Exception as e:  # noqa: BLE001
            logger.warning(f"thumbnail failed at {ss}s: {e}")
    return None
