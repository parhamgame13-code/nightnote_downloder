"""
هاست کم‌حافظه/کم‌دیسک (Hostless ۵۱۲ مگ):
  - ffmpeg تک‌ترد + سقف حافظه (shim) و re-encode فقط وقتی RAM هست
  - رانتایم JS یوتیوب: --js-runtimes، سقف heap نود، ترتیب fallback (اول WARP)
  - چک حجم قبل از دانلود (تخمین از --dump-json) و کیفیت‌های زیر سقف
  - توقف حین دانلود با سهمیه‌ی دیسک / RAM کم و پیام فارسی
  - بعد از ری‌استارت: جاب‌های نیمه‌کاره FAILED + خبر به کاربر
"""
import asyncio
import os
import subprocess
import sys
from pathlib import Path

os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN-DO-NOT-USE")
os.environ.setdefault("ADMIN_IDS", "1")

import pytest  # noqa: E402

from utils import lowmem, size_estimate as se  # noqa: E402
from utils.disk_guard import DiskBudget, dir_bytes  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


# ------------------------------------------------------------------ cgroup
def _fake_cg(tmp_path, limit=512, current=400, inactive=50, anon=300, shmem=0):
    (tmp_path / "memory.max").write_text(str(limit << 20) if limit else "max")
    (tmp_path / "memory.current").write_text(str(current << 20))
    (tmp_path / "memory.stat").write_text(
        f"anon {anon << 20}\nfile {(current - anon) << 20}\ninactive_file {inactive << 20}\nshmem {shmem << 20}\n"
    )
    return tmp_path


def test_cgroup_reading_and_lowmem(tmp_path, monkeypatch):
    monkeypatch.setattr(lowmem, "_CG2", _fake_cg(tmp_path))
    monkeypatch.delenv("LOWMEM", raising=False)
    assert lowmem.memory_limit_bytes() == 512 << 20
    assert lowmem.memory_usage_bytes() == 350 << 20          # کش inactive حساب نمی‌شه
    assert lowmem.available_mb() == 162
    assert lowmem.hard_available_mb() == 212                 # فقط anon/shmem
    assert lowmem.is_low_memory() is True
    assert lowmem.thread_args() == ["-threads", "1"]
    assert lowmem.can_afford(100) is True and lowmem.can_afford(150) is False
    # Node: RAM آزاد منهای سربار yt-dlp و خود Node
    assert lowmem.node_heap_mb() == 32                       # 162-130 → حداقل 32


def test_unlimited_cgroup_is_not_lowmem(tmp_path, monkeypatch):
    monkeypatch.setattr(lowmem, "_CG2", _fake_cg(tmp_path, limit=0))
    monkeypatch.setattr(lowmem, "_CG1", tmp_path / "nope")
    monkeypatch.delenv("LOWMEM", raising=False)
    monkeypatch.delenv("FFMPEG_THREADS", raising=False)
    assert lowmem.memory_limit_bytes() is None
    assert lowmem.is_low_memory() is False
    assert lowmem.thread_args() == []
    assert lowmem.node_heap_mb() is None
    monkeypatch.setenv("LOWMEM", "1")
    assert lowmem.thread_args() == ["-threads", "1"]


# ------------------------------------------------------------------ ffmpeg shim
def _shim_with_echo(tmp_path, monkeypatch):
    real = tmp_path / "realbin"
    real.mkdir()
    fake = real / "ffmpeg"
    fake.write_text('#!/bin/sh\nfor a in "$@"; do printf "%s\\n" "$a"; done\n')
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{real}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("LOWMEM", "1")
    monkeypatch.delenv("FFMPEG_THREADS", raising=False)
    d = lowmem.install_ffmpeg_shim(tmp_path / "shim")
    assert d
    return Path(d) / "ffmpeg"


def _run(shim, *args):
    r = subprocess.run([str(shim), *args], capture_output=True, text=True, timeout=20,
                       env={**os.environ, "LOWMEM_FFMPEG_GUARD": "0"})
    return r.stdout.splitlines()


def test_ffmpeg_shim_inserts_threads(tmp_path, monkeypatch):
    shim = _shim_with_echo(tmp_path, monkeypatch)
    out = _run(shim, "-y", "-ss", "1", "-i", "in put.mp4", "-frames:v", "1", "-vf", "scale=320:-2", "th.jpg")
    assert out == ["-filter_threads", "1", "-y", "-ss", "1", "-threads", "1", "-i", "in put.mp4",
                   "-frames:v", "1", "-vf", "scale=320:-2", "-threads", "1", "th.jpg"]
    # دو ورودی، خروجی «-»
    out = _run(shim, "-i", "a.mp4", "-i", "b.jpg", "-f", "null", "-")
    assert out.count("-threads") == 3 and out[-1] == "-"
    # بدون ورودی (ffmpeg -version) دست‌نخورده
    assert _run(shim, "-version") == ["-version"]
    # آخرین آرگومان خود فایل ورودیه (probe) → -threads وسط -i و فایل نمی‌ره
    out = _run(shim, "-hide_banner", "-i", "x.mp4")
    assert out[-2:] == ["-i", "x.mp4"]


def test_ffmpeg_shim_memory_guard_limits_data(tmp_path, monkeypatch):
    """ulimit -d: ffmpegی که بیشتر از RAM آزاد بخواد خودش خطا می‌ده، نه OOM کانتینر."""
    shim = _shim_with_echo(tmp_path, monkeypatch)
    body = shim.read_text()
    assert "ulimit -d" in body and "memory.current" in body and "inactive_file" in body


def test_shim_off_when_not_lowmem(tmp_path, monkeypatch):
    monkeypatch.setenv("LOWMEM", "0")
    monkeypatch.delenv("FFMPEG_SHIM", raising=False)
    assert lowmem.install_ffmpeg_shim(tmp_path / "s") is None


def test_regop_skipped_without_memory(tmp_path, monkeypatch):
    from utils import video_prep as vp

    info = vp.VideoInfo("mov,mp4", 60, 3840, 2160, "h264", "aac")
    assert vp.regop_memory_mb(info) > 500
    calls = []
    monkeypatch.setattr(vp, "_ffmpeg_regop", lambda *a, **k: calls.append(a) or True)
    monkeypatch.setattr(lowmem, "can_afford", lambda need, reserve_mb=None: False)
    monkeypatch.setattr(vp, "probe", lambda p: info)
    monkeypatch.setattr(vp, "has_ffmpeg", lambda: True)
    monkeypatch.setattr(vp, "mp4_layout", lambda p: {"moov_first": True, "fragmented": False, "is_mp4": True})
    monkeypatch.setattr(vp, "video_timing", lambda p, timeout=120: None)
    monkeypatch.setattr(vp, "_mark_open_gop_sync", lambda p: 10.0)
    f = tmp_path / "v.mp4"
    f.write_bytes(b"x")
    vp.prepare_for_telegram(f, None, regop_budget=10_000)
    assert calls == []


# ------------------------------------------------------------------ YouTube JS runtime
def test_ytdlp_wrap_runtime_args_and_fallback_order(monkeypatch):
    from utils import ytdlp_wrap as w

    monkeypatch.setenv("YTDLP_JS_RUNTIMES", "node:/x/node")
    args = ["-f", "b", "https://youtu.be/abc"]
    ra = w.runtime_args(args)
    assert ra[:2] == ["--js-runtimes", "node:/x/node"]
    assert w.runtime_args(["--js-runtimes", "deno", "https://youtu.be/abc"]) == []
    v = w.variants(args, "socks5h://127.0.0.1:40000")
    assert v[0] == [] and v[1] == ["--proxy", "socks5h://127.0.0.1:40000"]   # اول WARP
    assert any("player_client" in " ".join(x) for x in v[2:])
    assert w.variants(["https://example.com/v.mp4"], "socks5h://x") == [[]]
    assert w.base_cmd()[-1].endswith("ytdlp_boot.py")


def test_node_heap_cap_in_child_env(monkeypatch):
    from utils import ytdlp_wrap as w

    monkeypatch.setattr(lowmem, "node_heap_mb", lambda *a, **k: 96)
    monkeypatch.delenv("NODE_OPTIONS", raising=False)
    env = w.child_env()
    assert "--max-old-space-size=96" in env["NODE_OPTIONS"]


def test_ytdlp_boot_enables_preprocessed_player_cache():
    r = subprocess.run(
        [sys.executable, "-c",
         "import sys; sys.argv=['x']; sys.path.insert(0, %r);"
         "from utils import ytdlp_boot as b; print(b.enable_preprocessed_player_cache());"
         "from yt_dlp.extractor.youtube.jsc._builtin.ejs import EJSBaseJCP as E; print(E._ENABLE_PREPROCESSED_PLAYER_CACHE)"
         % str(ROOT)],
        capture_output=True, text=True, timeout=60,
    )
    assert r.stdout.split() == ["True", "True"], r.stderr[-500:]


def test_js_runtime_prefers_explicit_and_skips_quickjs(monkeypatch, tmp_path):
    from utils import js_runtime as jr

    monkeypatch.setenv("YTDLP_JS_RUNTIMES", "deno:/opt/deno")
    assert jr.find_runtime(str(tmp_path)) == "deno:/opt/deno"
    monkeypatch.delenv("YTDLP_JS_RUNTIMES")
    monkeypatch.setenv("PATH", str(tmp_path))       # هیچ رانتایمی
    (tmp_path / "qjs").write_text("#!/bin/sh\necho 1\n")
    (tmp_path / "qjs").chmod(0o755)
    assert jr.find_runtime(str(tmp_path)) is None   # QuickJS خودکار انتخاب نمی‌شه


# ------------------------------------------------------------------ size precheck
def _ph_like_info():
    dur = 2400  # ۴۰ دقیقه، فقط HLS با tbr (مثل پورن‌هاب)
    return {
        "duration": dur,
        "formats": [
            {"format_id": "hls-240p", "height": 240, "tbr": 300, "vcodec": "avc1", "acodec": "mp4a", "protocol": "m3u8_native"},
            {"format_id": "hls-480p", "height": 480, "tbr": 600, "vcodec": "avc1", "acodec": "mp4a", "protocol": "m3u8_native"},
            {"format_id": "hls-720p", "height": 720, "tbr": 2000, "vcodec": "avc1", "acodec": "mp4a", "protocol": "m3u8_native"},
            {"format_id": "hls-1080p", "height": 1080, "tbr": 10000, "vcodec": "avc1", "acodec": "mp4a", "protocol": "m3u8_native"},
        ],
    }


def test_size_estimate_hls_and_fitting():
    info = _ph_like_info()
    t = se.size_table(info)
    assert t["best"] == t["1080p"] and t["best"] > 2_900_000_000          # ~۳ گیگ
    assert 170_000_000 < t["480p"] < 200_000_000
    assert se.fitting_qualities(t, 200 * 1024 * 1024) == ["480p", "240p"]


def test_size_estimate_separate_audio_and_filesize():
    info = {"duration": 600, "formats": [
        {"format_id": "137", "height": 1080, "vcodec": "avc1.640028", "acodec": "none", "filesize": 150_000_000},
        {"format_id": "248", "height": 1080, "vcodec": "vp9", "acodec": "none", "filesize": 90_000_000},
        {"format_id": "136", "height": 720, "vcodec": "avc1.4d401f", "acodec": "none", "filesize_approx": 60_000_000},
        {"format_id": "140", "vcodec": "none", "acodec": "mp4a.40.2", "filesize": 9_000_000},
        {"format_id": "251", "vcodec": "none", "acodec": "opus", "filesize": 8_000_000},
    ]}
    t = se.size_table(info)
    assert t["1080p"] == int((150_000_000 + 9_000_000) * se.OVERHEAD)     # h264 ترجیح (-S vcodec:h264)
    assert t["720p"] == int((60_000_000 + 9_000_000) * se.OVERHEAD)
    assert t["audio"] == int(9_000_000 * se.OVERHEAD)
    assert se.estimate_bytes({"duration": 10, "formats": []}, "best") is None


def test_size_check_blocks_and_suggests():
    se.remember(4242, _ph_like_info())
    ok, est, fit = se.check(4242, "best", 200)
    assert ok is False and est > 2_900_000_000 and fit == ["480p", "240p"]
    assert se.check(4242, "480p", 200)[0] is True
    assert se.check(999999, "best", 200) == (True, None, [])               # بدون تخمین → نگهبان حین دانلود


def test_quality_callback_has_precheck_before_claim():
    src = (ROOT / "bot" / "main.py").read_text()
    i = src.index("async def quality_callback")
    body = src[i:i + 9000]
    assert body.index("_size_gate(") < body.index("claim_for_processing")
    g = src.index("async def _size_gate")
    gate = src[g:i]
    assert "_se.check(" in gate and "_too_big_keyboard" in gate


def test_selftest_uses_size_gate():
    src = (ROOT / "bot" / "main.py").read_text()
    assert "_selftest.run(bot, dp, _start_download_job, _size_gate)" in src
    st = (ROOT / "bot" / "selftest.py").read_text()
    assert st.index("await size_gate(") < st.index("await start_job(")
    assert "refused_too_big" in st


def test_mirror_redis_has_timeouts_and_reset():
    src = (ROOT / "worker" / "vault_jobs.py").read_text()
    g = src[src.index("async def _mirror_r"):src.index("def _reset_mirror_r")]
    assert "socket_timeout" in g and "health_check_interval" in g and "retry_on_error" in g


# ------------------------------------------------------------------ mid-download guards
def test_disk_budget(tmp_path):
    root = tmp_path / "nn"
    job = root / "dl" / "7"
    job.mkdir(parents=True)
    (root / "base.bin").write_bytes(b"\0" * (3 << 20))
    b = DiskBudget(root, budget_mb=10, margin_mb=2, job_dir=job)
    assert b.enabled and 3 << 20 <= b.base < 4 << 20
    assert not b.exceeded(4 << 20)
    assert b.exceeded(6 << 20)
    assert DiskBudget(root, 0).enabled is False
    (job / "x.part").write_bytes(b"\0" * (1 << 20))
    assert dir_bytes(job) >= 1 << 20


def _fake_ytdlp(tmp_path, out_dir, mb_per_tick=2, ticks=50):
    script = tmp_path / "fake_ytdlp.py"
    script.write_text(
        "import sys,time\n"
        f"f=open({str(out_dir / 'v.mp4.part')!r},'wb')\n"
        f"for i in range({ticks}):\n"
        f"    f.write(b'\\0'*({mb_per_tick}<<20)); f.flush(); print(f'[download]  {{i*2}}.0% of ~100MiB'); sys.stdout.flush(); time.sleep(0.2)\n"
    )
    return [sys.executable, str(script)]


class _Status:
    async def update(self, *a, **k):
        pass


def test_ytdlp_run_aborts_on_disk_budget_with_persian_message(tmp_path, monkeypatch):
    from bot.config import settings
    from utils.error_classifier import classify_download_error
    from worker import tasks

    root = tmp_path / "nn"
    job = root / "dl" / "1"
    job.mkdir(parents=True)
    monkeypatch.setattr(settings, "DISK_BUDGET_MB", 8)
    monkeypatch.setattr(settings, "DISK_MARGIN_MB", 1)
    monkeypatch.setattr(settings, "DISK_BUDGET_ROOT", str(root))
    monkeypatch.setattr(tasks, "_STDBUF_PATH", None)
    monkeypatch.setattr(lowmem, "is_low_memory", lambda: False)
    rc, err = asyncio.run(tasks._run_ytdlp_with_progress(
        _fake_ytdlp(tmp_path, job), _Status(), 60, max_size_mb=500, watch_dir=job,
    ))
    assert rc == 1 and "NN_DISK_BUDGET" in err
    assert dir_bytes(job) < 20 << 20
    msg = classify_download_error(err)
    assert msg.startswith("💾") and "کیفیت پایین‌تری" in msg


def test_ytdlp_run_aborts_on_low_memory(tmp_path, monkeypatch):
    from bot.config import settings
    from utils.error_classifier import classify_download_error
    from worker import tasks

    job = tmp_path / "j"
    job.mkdir()
    monkeypatch.setattr(settings, "DISK_BUDGET_MB", 0)
    monkeypatch.setattr(settings, "LOWMEM_ABORT_MB", 24)
    monkeypatch.setattr(tasks, "_STDBUF_PATH", None)
    monkeypatch.setattr(lowmem, "is_low_memory", lambda: True)
    monkeypatch.setattr(lowmem, "hard_available_mb", lambda: 10)
    rc, err = asyncio.run(tasks._run_ytdlp_with_progress(
        _fake_ytdlp(tmp_path, job, mb_per_tick=1, ticks=30), _Status(), 60, max_size_mb=500, watch_dir=job,
    ))
    assert rc == 1 and "NN_LOW_MEMORY" in err
    assert classify_download_error(err).startswith("🧠")


def test_ytdlp_run_cap_still_enforced_for_hls_like_growth(tmp_path, monkeypatch):
    from bot.config import settings
    from worker import tasks

    job = tmp_path / "j"
    job.mkdir()
    monkeypatch.setattr(settings, "DISK_BUDGET_MB", 0)
    monkeypatch.setattr(tasks, "_STDBUF_PATH", None)
    monkeypatch.setattr(lowmem, "is_low_memory", lambda: False)
    rc, err = asyncio.run(tasks._run_ytdlp_with_progress(
        _fake_ytdlp(tmp_path, job), _Status(), 60, max_size_mb=5, watch_dir=job,
    ))
    assert rc == 1 and "max-filesize" in err


# ------------------------------------------------------------------ restart recovery
def test_recover_interrupted_jobs_marks_failed_and_notifies(monkeypatch):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import StaticPool

    import db.session
    from db.crud import DownloadJobCRUD, UserCRUD
    from db.models import Base, DownloadStatus
    from worker import tasks

    async def main():
        engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool,
                                     connect_args={"check_same_thread": False})
        async with engine.begin() as c:
            await c.run_sync(Base.metadata.create_all)
        mk = async_sessionmaker(engine, expire_on_commit=False)
        monkeypatch.setattr(db.session, "async_session_maker", mk)
        monkeypatch.setattr(tasks, "async_session_maker", mk)
        async with mk() as s:
            u = await UserCRUD.get_or_create(s, telegram_id=55, username="u", full_name="U")
            ids = {}
            for st in (DownloadStatus.DOWNLOADING, DownloadStatus.UPLOADING, DownloadStatus.PENDING, DownloadStatus.DONE):
                j = await DownloadJobCRUD.create(s, user_id=u.id, chat_id=55,
                                                 url="https://www.pornhub.com/view_video.php?viewkey=ph5bd7537e7be75",
                                                 detected_site="pornhub", status=st,
                                                 status_message_id=900 + len(ids), message_id=10)
                ids[st] = j.id
        notified, deleted = [], []

        async def _notify(chat_id, job_id, reason, message_id=None, tech_detail=None):
            notified.append((chat_id, job_id, reason))

        class _Bot:
            async def delete_message(self, chat_id, mid):
                deleted.append(mid)

        monkeypatch.setattr(tasks, "_notify_failure", _notify)
        monkeypatch.setattr(tasks, "bot", _Bot())
        n = await tasks.recover_interrupted_jobs()
        assert n == 2
        assert {j for _, j, _ in notified} == {ids[DownloadStatus.DOWNLOADING], ids[DownloadStatus.UPLOADING]}
        assert all("ری‌استارت" in r and "pornhub" not in r.lower() for _, _, r in notified)
        assert len(deleted) == 2
        async with mk() as s:
            assert (await DownloadJobCRUD.get_by_id(s, ids[DownloadStatus.DOWNLOADING])).status == DownloadStatus.FAILED
            assert (await DownloadJobCRUD.get_by_id(s, ids[DownloadStatus.PENDING])).status == DownloadStatus.PENDING
        await engine.dispose()

    asyncio.run(main())


def test_run_all_exec_single_and_shim_wired():
    src = (ROOT / "run_all.py").read_text()
    assert "install_ffmpeg_shim" in src and "RUN_ALL_EXEC_SINGLE" in src and "os.execv" in src
    assert "js_runtime" in src


@pytest.mark.parametrize("code", ["360p", "240p"])
def test_low_qualities_have_formats(code):
    src = (ROOT / "worker" / "tasks.py").read_text()
    assert f'"{code}": "bv*[height<={code[:-1]}]+ba/b[height<={code[:-1]}]"' in src


def test_size_check_respects_disk_room():
    se.remember(4343, _ph_like_info())
    # سقف ۲۰۰ مگ ولی فقط ۲۵۰ مگ جای خالی → سقف مؤثر ۱۲۵ مگ (ادغام ~۲ برابر جا می‌خواد)
    ok, est, fit = se.check(4343, "480p", 200, room_bytes=250 << 20)
    assert ok is False and fit == ["240p"]
    assert se.effective_cap_bytes(200, None) == 200 << 20


# ------------------------------------------------------------------ youtube info-json fallback
def test_yt_info_cache(tmp_path):
    from utils import yt_info_cache as yic

    info = {"id": "x", "formats": [{"format_id": "18", "url": "https://rr.googlevideo.com/x"}]}
    assert yic.remember(501, "https://www.youtube.com/watch?v=x", info) is True
    assert yic.remember(502, "https://example.com/v.mp4", info) is False        # فقط یوتیوب
    assert yic.remember(503, "https://www.youtube.com/watch?v=y", {"id": "y"}) is False  # بدون formats
    p = yic.write_for(501, tmp_path)
    assert p and (tmp_path / ".yt-info.json").exists()
    cmd = ["yt-dlp", "-f", "best", "-o", "o.%(ext)s", "https://www.youtube.com/watch?v=x"]
    assert yic.load_info_cmd(cmd, p) == ["yt-dlp", "-f", "best", "-o", "o.%(ext)s", "--load-info-json", p]
    for i in range(10):
        yic.remember(600 + i, "https://youtu.be/z", info)
    assert not yic.has(501) and len(yic._STORE) <= yic._MAX
    yic.forget(609)
    assert not yic.has(609)


def test_download_has_info_json_fallback():
    src = (ROOT / "worker" / "tasks.py").read_text()
    i = src.index("_yic.write_for(job_id, temp_dir)")
    assert src.rfind("not is_adult_url(job.url)", 0, i) > src.rfind("if (", 0, i)
    assert "os.remove(_info_path)" in src[i:i + 2500]


def test_watchdog_process_names_never_leak_paths_or_urls():
    assert lowmem._safe_cmd(["/usr/bin/ffmpeg", "-i", "/dev/shm/nn-adult/1/Secret Title.mp4"]) == "ffmpeg -i"
    assert lowmem._safe_cmd(["yt-dlp", "https://adult.example/v/123"]) == "yt-dlp"
    assert lowmem._safe_cmd(["/usr/local/bin/python", "/tmp/nn/app/utils/ytdlp_boot.py", "--js-runtimes"]) \
        == "python ytdlp_boot.py --js-runtimes"
