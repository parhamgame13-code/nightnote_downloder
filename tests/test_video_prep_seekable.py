"""هر ویدیویی که به تلگرام می‌ره باید MP4 معمولی (نه fragmented)، moov اول و تایم‌استمپ از صفر باشه."""
import shutil
import subprocess

import pytest

from utils.video_prep import mp4_layout, prepare_for_telegram, video_timing

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg لازمه")


def _make(path, *extra, gop=48, secs=6):
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=24",
         "-f", "lavfi", "-i", "sine=sample_rate=44100", "-t", str(secs),
         "-c:v", "libx264", "-preset", "ultrafast", "-g", str(gop), "-keyint_min", str(gop),
         "-sc_threshold", "0", "-c:a", "aac", *extra, str(path)],
        check=True,
    )
    return path


def _assert_clean(p):
    lay = mp4_layout(p)
    assert lay["is_mp4"] and lay["moov_first"] and not lay["fragmented"]
    t = video_timing(p)
    assert t and t.non_monotonic == 0 and t.big_gaps == 0 and abs(t.first_pts or 0) < 0.5


def test_fragmented_mp4_is_defragmented(tmp_path):
    src = _make(tmp_path / "f.mp4", "-movflags", "frag_keyframe+empty_moov")
    assert mp4_layout(src)["fragmented"]
    out, info = prepare_for_telegram(src)
    _assert_clean(out)
    assert info.duration == 6


def test_moov_at_end_gets_faststart(tmp_path):
    src = _make(tmp_path / "e.mp4")
    assert not mp4_layout(src)["moov_first"]
    out, _ = prepare_for_telegram(src)
    _assert_clean(out)


def test_ts_with_offset_timestamps_remuxed_from_zero(tmp_path):
    src = _make(tmp_path / "o.ts", "-output_ts_offset", "10", "-f", "mpegts")
    out, _ = prepare_for_telegram(src)
    assert out.suffix == ".mp4"
    _assert_clean(out)


def test_clean_file_untouched(tmp_path):
    src = _make(tmp_path / "g.mp4", "-movflags", "+faststart")
    before = src.stat().st_mtime_ns
    out, _ = prepare_for_telegram(src)
    assert out == src and src.stat().st_mtime_ns == before


def test_long_gop_reencoded_only_within_budget(tmp_path):
    src = _make(tmp_path / "l.mp4", "-movflags", "+faststart", gop=240, secs=12)
    out, _ = prepare_for_telegram(src, regop_budget=0)
    assert video_timing(out).max_keyframe_interval > 5
    out, _ = prepare_for_telegram(out, regop_budget=100)
    t = video_timing(out)
    assert t.max_keyframe_interval <= 2.5
    _assert_clean(out)
