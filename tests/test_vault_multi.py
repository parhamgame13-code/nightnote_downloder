"""سناریوهای چند-سروره‌ی صف NightNote Vault (Wispbyte اصلی + Wispbyte پشتیبان + Hostless).

FakeRedis درون‌حافظه‌ای با BLMOVE/BRPOP بلاک‌شونده‌ی واقعی (asyncio.Condition)، تا چند
VaultJobs هم‌زمان همون صف رو بخونن.
"""
import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

os.environ.setdefault("BOT_TOKEN", "123456:TEST")

from worker import vault_jobs as vj  # noqa: E402
from worker.vault_bot import LiteBot, LiteFile, LiteBadRequest, LiteTelegramError, ALLOWED_METHODS  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


class FakeRedis:
    def __init__(self, data=None):
        self.kv = dict(data or {})
        self.ttl = {}
        self.lists: dict[str, list] = {}
        self.h: dict[str, dict] = {}
        self.cond = asyncio.Condition()
        self.calls = []
        self.fail_next = []  # exceptions to raise on the next calls

    def _maybe_fail(self, name):
        self.calls.append(name)
        if self.fail_next and self.fail_next[0][0] == name:
            raise self.fail_next.pop(0)[1]

    def _alive(self, k):
        exp = self.ttl.get(k)
        if exp is not None and time.time() > exp:
            self.kv.pop(k, None)
            self.ttl.pop(k, None)
        return k in self.kv

    def expire_now(self, k):
        self.kv.pop(k, None)
        self.ttl.pop(k, None)

    async def get(self, k):
        self._maybe_fail("get")
        return self.kv.get(k) if self._alive(k) else None

    async def set(self, k, v, ex=None, nx=False):
        self._maybe_fail("set")
        if nx and self._alive(k):
            return None
        self.kv[k] = v
        if ex:
            self.ttl[k] = time.time() + ex
        return True

    async def expire(self, k, s):
        self.calls.append("expire")
        if self._alive(k):
            self.ttl[k] = time.time() + s
            return True
        return False

    async def exists(self, k):
        self.calls.append("exists")
        return 1 if (self._alive(k) or self.lists.get(k)) else 0

    async def delete(self, k):
        self.calls.append("delete")
        self.kv.pop(k, None)
        self.lists.pop(k, None)

    async def keys(self, pat):
        self.calls.append("keys")
        pre = pat.rstrip("*")
        return [k for k, v in self.lists.items() if k.startswith(pre) and v] + [k for k in list(self.kv) if k.startswith(pre) and self._alive(k)]

    async def hget(self, k, f):
        self.calls.append("hget")
        return self.h.get(k, {}).get(f)

    async def hset(self, k, f, v):
        self.calls.append("hset")
        self.h.setdefault(k, {})[f] = v

    async def lpush(self, k, v):
        self.calls.append("lpush")
        async with self.cond:
            self.lists.setdefault(k, []).insert(0, v)
            self.cond.notify_all()

    async def rpush(self, k, v):
        self.calls.append("rpush")
        async with self.cond:
            self.lists.setdefault(k, []).append(v)
            self.cond.notify_all()

    async def rpop(self, k):
        self.calls.append("rpop")
        lst = self.lists.get(k) or []
        return lst.pop() if lst else None

    async def lrem(self, k, n, v):
        self.calls.append("lrem")
        lst = self.lists.get(k) or []
        if v in lst:
            lst.remove(v)
            return 1
        return 0

    async def _block_pop(self, src, timeout):
        async with self.cond:
            end = time.monotonic() + timeout
            while not self.lists.get(src):
                rem = end - time.monotonic()
                if rem <= 0:
                    return None
                try:
                    await asyncio.wait_for(self.cond.wait(), rem)
                except asyncio.TimeoutError:
                    return None
            return self.lists[src].pop()

    async def blmove(self, src, dst, timeout, wherefrom, whereto):
        self._maybe_fail("blmove")
        v = await self._block_pop(src, timeout)
        if v is not None:
            self.lists.setdefault(dst, []).insert(0, v)
        return v

    async def brpop(self, k, timeout=0):
        self._maybe_fail("brpop")
        v = await self._block_pop(k, timeout)
        return (k, v) if v is not None else None


class FakeBot:
    file_cls = LiteFile

    def __init__(self, log, name, delay=0.0):
        self.log, self.name, self.delay = log, name, delay

    async def send_audio(self, **kw):
        await asyncio.sleep(self.delay)
        mid = 1000 + len(self.log)
        self.log.append((self.name, kw["title"], mid))
        return SimpleNamespace(message_id=mid, audio=SimpleNamespace(file_unique_id=f"U{mid}", file_id=f"F{mid}", file_name="x.mp3", duration=200))


def _job(i, key=None, age=0.0, **kw):
    return {"job_id": f"j{i}", "url": f"https://www.youtube.com/watch?v=v{i}", "title": f"Song {i}", "performer": "Artist",
            "key": key if key is not None else f"song{i}|artist", "ts": (time.time() - age) * 1000, **kw}


@pytest.fixture
def env(monkeypatch, tmp_path):
    from bot.config import settings
    monkeypatch.setattr(settings, "TEMP_DIR", str(tmp_path))
    monkeypatch.setattr(vj, "LOCK_POLL", 0.05)
    monkeypatch.setattr(vj, "LOCK_WAIT_MAX", 3)
    r = FakeRedis({"vault:chat_id": "-1001"})
    posts, notes = [], []
    dl_delay = {"v": 0.05}

    async def fake_dl(job, out_dir):
        await asyncio.sleep(dl_delay["v"])
        f = Path(out_dir) / "a.mp3"
        f.write_bytes(b"0" * 1000)
        return {"filepath": str(f), "duration": 200, "title": job["title"], "uploader": "u", "webpage_url": job["url"]}, ""
    monkeypatch.setattr(vj, "download_audio", fake_dl)

    def make(name, delay=0.0):
        w = vj.VaultJobs(FakeBot(posts, name, delay), "rediss://x", name=name)
        w.r = r

        async def notify(p):
            notes.append({**p, "worker": name})
            w.stats["done" if p.get("ok") else "fail"] += 1
            return True
        w.notify = notify
        return w
    return SimpleNamespace(r=r, posts=posts, notes=notes, make=make, dl_delay=dl_delay, tmp=tmp_path)


async def _consume(w, n_loops=None, stop=None):
    """حلقه‌ی ساده‌ی مصرف‌کننده (مثل run، بدون heartbeat/تشخیص)."""
    while not (stop and stop.is_set()):
        raw = await w.pop()
        if raw:
            try:
                await w.process_raw(raw)
            finally:
                await w._done_with(raw)


def _run_workers(env, workers, jobs, settle=1.5):
    async def main():
        stop = asyncio.Event()
        tasks = [asyncio.create_task(_consume(w, stop=stop)) for w in workers]
        for j in jobs:
            await env.r.lpush(vj.JOBS_KEY, json.dumps(j))
        t0 = time.monotonic()
        while time.monotonic() - t0 < settle and len(env.notes) < len(jobs):
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.1)
        stop.set()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    old = vj.BLOCK_SECONDS
    vj.BLOCK_SECONDS = 0.2
    try:
        asyncio.run(main())
    finally:
        vj.BLOCK_SECONDS = old


# ───────────── چند مصرف‌کننده ─────────────

def test_three_consumers_each_job_exactly_once(env):
    ws = [env.make("wisp-main"), env.make("wisp-backup"), env.make("hostless", delay=0.1)]
    jobs = [_job(i) for i in range(12)]
    _run_workers(env, ws, jobs, settle=5)
    ids = [n["job_id"] for n in env.notes]
    assert sorted(ids) == sorted(j["job_id"] for j in jobs), "هر job دقیقاً یه گزارش"
    assert len(env.posts) == 12 and len({p[1] for p in env.posts}) == 12, "هر آهنگ دقیقاً یه پست تو انبار"
    assert len({n["worker"] for n in env.notes}) >= 2, "بار بین ورکرها پخش شد"
    assert not any(env.r.lists.get(vj.PROC_PREFIX + w.name) for w in ws), "لیست در حال کار خالی شد"
    assert not any(k.startswith(vj.LOCK_PREFIX) for k in env.r.kv), "قفل‌ها آزاد شدن"


def test_same_song_two_jobs_two_workers_single_vault_post(env):
    """دو کاربر هم‌زمان یه آهنگ تازه رو می‌خوان: دو job با یه key رو دو ورکر می‌گیرن."""
    env.dl_delay["v"] = 0.3
    ws = [env.make("a"), env.make("b")]
    jobs = [_job(1, key="taghdir|shadmehr"), _job(2, key="taghdir|shadmehr")]
    _run_workers(env, ws, jobs, settle=4)
    assert len(env.posts) == 1, "فقط یه پست تو انبار"
    by = {n["job_id"]: n for n in env.notes}
    assert by["j1"]["ok"] and by["j2"]["ok"]
    assert by["j1"]["message_id"] == by["j2"]["message_id"]
    assert sum(1 for n in env.notes if n.get("existing")) == 1


def test_existing_k2m_skips_download(env):
    env.r.h[vj.K2M_KEY] = {"k|p": "55"}
    w = env.make("a")
    asyncio.run(w.handle(_job(9, key="k|p")))
    assert env.notes[-1]["existing"] and env.notes[-1]["message_id"] == 55 and not env.posts


# ───────────── ورکر وسط کار می‌میره ─────────────

def test_worker_dies_mid_job_is_requeued_and_done_once(env):
    env.dl_delay["v"] = 5  # ورکر A وسط دانلود کشته می‌شه
    a, b = env.make("a"), env.make("b")

    async def main():
        vj.BLOCK_SECONDS = 0.2
        await env.r.lpush(vj.JOBS_KEY, json.dumps(_job(1)))
        ta = asyncio.create_task(_consume(a))
        while not env.r.lists.get(vj.PROC_PREFIX + "a"):
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        ta.cancel()  # OOM / kill -9: هیچ گزارشی نمی‌ده
        await asyncio.gather(ta, return_exceptions=True)
        # finally در _consume آیتم رو پاک کرده؟ تو kill -9 واقعی finally اجرا نمی‌شه؛ شبیه‌سازی:
        if not env.r.lists.get(vj.PROC_PREFIX + "a"):
            env.r.lists[vj.PROC_PREFIX + "a"] = [json.dumps(_job(1))]
        assert not env.notes
        # heartbeat ورکر A هیچ‌وقت نوشته نشده (یا منقضی شده) → reaper ورکر B برش می‌گردونه
        await b.beat()
        n = await b.reap()
        assert n == 1
        env.dl_delay["v"] = 0.02
        tb = asyncio.create_task(_consume(b))
        while not env.notes:
            await asyncio.sleep(0.01)
        tb.cancel()
        await asyncio.gather(tb, return_exceptions=True)
    old = vj.BLOCK_SECONDS
    try:
        asyncio.run(main())
    finally:
        vj.BLOCK_SECONDS = old
    assert len(env.notes) == 1 and env.notes[0]["ok"] and env.notes[0]["worker"] == "b"
    assert len(env.posts) == 1


def test_reaper_leaves_live_workers_alone(env):
    a, b = env.make("a"), env.make("b")

    async def main():
        await a.beat()
        env.r.lists[vj.PROC_PREFIX + "a"] = [json.dumps(_job(1))]
        assert await b.reap() == 0
        env.r.expire_now(vj.HBW_PREFIX + "a")
        assert await b.reap() == 1
        assert await b.reap() == 0, "دو reaper یه job رو دوبار برنمی‌گردونن"
    asyncio.run(main())
    assert len(env.r.lists[vj.JOBS_KEY]) == 1
    assert json.loads(env.r.lists[vj.JOBS_KEY][0])["tries"] == 1


def test_poison_job_gives_up_after_max_tries(env):
    """jobی که هر بار ورکر رو می‌کشه (مثلاً OOM روی Hostless) بی‌نهایت برنمی‌گرده."""
    b = env.make("b")

    async def main():
        env.r.lists[vj.PROC_PREFIX + "dead"] = [json.dumps(_job(1, tries=vj.MAX_TRIES))]
        await b.reap()
    asyncio.run(main())
    assert not env.r.lists.get(vj.JOBS_KEY)
    assert env.notes[-1]["ok"] is False and "worker died" in env.notes[-1]["error"]


def test_restart_recovers_own_unfinished_jobs(env):
    a = env.make("a")

    async def main():
        env.r.lists[vj.PROC_PREFIX + "a"] = [json.dumps(_job(1)), json.dumps(_job(2))]
        assert await a.recover_own() == 2
    asyncio.run(main())
    assert len(env.r.lists[vj.JOBS_KEY]) == 2 and not env.r.lists[vj.PROC_PREFIX + "a"]


def test_requeued_job_takes_over_its_own_stale_lock(env):
    """ورکر مرده قفل آهنگ رو نگه داشته؛ همون job روی ورکر دیگه نباید ۸ دقیقه منتظر بمونه."""
    b = env.make("b")

    async def main():
        await env.r.set(vj.LOCK_PREFIX + "song1|artist", "a:j1", ex=900)
        t0 = time.monotonic()
        await b.handle(_job(1))
        return time.monotonic() - t0
    took = asyncio.run(main())
    assert took < 1 and env.notes[-1]["ok"] and len(env.posts) == 1


def test_stale_requeued_job_reports_failure(env):
    b = env.make("b")
    asyncio.run(b.handle(_job(1, age=vj.JOB_MAX_AGE + 5, tries=1)))
    assert env.notes[-1] == {"job_id": "j1", "ok": False, "error": "stale job", "worker": "b"}


# ───────────── heartbeat ─────────────

def test_heartbeat_per_worker_and_shared(env):
    ws = [env.make("wisp-main"), env.make("wisp-backup"), env.make("hostless")]

    async def main():
        for w in ws:
            await w.beat()
    asyncio.run(main())
    assert env.r.kv[vj.HB_KEY]
    for w in ws:
        p = json.loads(env.r.kv[vj.HBW_PREFIX + w.name])
        assert set(p) >= {"ts", "mode", "busy", "done", "fail"}
    assert vj.HB_TTL > 2 * vj.HB_EVERY, "یه heartbeat جاافتاده نباید ورکر رو مرده نشون بده"
    assert vj.HB_TTL >= 180, "Dash AI بعد از ۳ دقیقه بی‌heartbeat لینک می‌ده"


def test_heartbeat_refreshes_song_lock_during_long_job(env):
    w = env.make("a")

    async def main():
        await env.r.set(vj.LOCK_PREFIX + "k", "a:j1", ex=5)
        w.busy_key = "k"
        w.busy_job = "j1"  # واقعاً وسط job ـه؛ بدون این heartbeat قفل رو تمدید نمی‌کنه
        await w.beat()
    asyncio.run(main())
    assert env.r.ttl[vj.LOCK_PREFIX + "k"] - time.time() > vj.LOCK_TTL - 5


def test_upstash_command_budget():
    """پلن رایگان Upstash: ۵۰۰ هزار دستور در ماه. سه ورکر بیکار باید خیلی زیرش باشن."""
    per_day = 86400 / vj.BLOCK_SECONDS + 2 * 86400 / vj.HB_EVERY + 2 * 86400 / vj.REAP_EVERY
    month_3 = per_day * 30 * 3
    assert month_3 < 300_000, month_3


# ───────────── Redis timeout / خطا ─────────────

def test_transient_redis_errors_classified():
    class TimeoutError_(Exception):
        pass
    TimeoutError_.__name__ = "TimeoutError"
    assert vj._is_transient_redis(TimeoutError_("Timeout reading from solid-cat-182703.upstash.io:6379"))
    assert vj._is_transient_redis(Exception("Connection closed by server."))
    assert not vj._is_transient_redis(ValueError("bad"))


def test_run_loop_survives_redis_timeout(env, monkeypatch):
    """«Timeout reading from …upstash.io» وسط BLMOVE: حلقه فوری دوباره وصل می‌شه و job بعدی رو می‌گیره."""
    import redis.exceptions as rexc
    w = env.make("a")
    env.r.fail_next = [("blmove", rexc.TimeoutError("Timeout reading from solid-cat-182703.upstash.io:6379"))]

    async def fake_from_url(*a, **k):
        return env.r

    class FakeMod:
        @staticmethod
        def from_url(*a, **k):
            assert k.get("socket_keepalive") is True
            assert "health_check_interval" not in k, "PINGهای health-check دستور Upstash مصرف می‌کنن"
            assert k["socket_timeout"] > vj.BLOCK_SECONDS
            return env.r
    import redis
    monkeypatch.setattr(redis, "asyncio", FakeMod, raising=False)
    monkeypatch.setitem(sys.modules, "redis.asyncio", FakeMod)
    monkeypatch.setattr(vj.asyncio, "sleep", _fast_sleep)

    async def get_me():
        return SimpleNamespace(id=1, username="b")
    w.bot.get_me = get_me

    async def main():
        vj.BLOCK_SECONDS = 0.2
        t = asyncio.create_task(w.run())
        await env.r.lpush(vj.JOBS_KEY, json.dumps(_job(1)))
        for _ in range(300):
            if env.notes:
                break
            await _real_sleep(0.01)
        t.cancel()
        await asyncio.gather(t, return_exceptions=True)
    old = vj.BLOCK_SECONDS
    try:
        asyncio.run(main())
    finally:
        vj.BLOCK_SECONDS = old
    assert env.notes and env.notes[0]["ok"]
    assert not env.r.fail_next, "timeout واقعاً تو BLMOVE خورده شد"
    assert env.r.calls.count("blmove") >= 2


_real_sleep = asyncio.sleep


async def _fast_sleep(s):
    await _real_sleep(min(s, 0.01))


def test_brpop_fallback_when_blmove_unsupported(env):
    w = env.make("a")
    env.r.fail_next = [("blmove", Exception("ERR unknown command 'BLMOVE'"))]

    async def main():
        vj.BLOCK_SECONDS = 0.2
        await env.r.lpush(vj.JOBS_KEY, "x1")
        try:
            return await w.pop()
        except Exception:
            # اولین بار خطا بالا می‌ره و بعد fallback؛ run دوباره صدا می‌زنه
            return await w.pop()
    old = vj.BLOCK_SECONDS
    try:
        raw = asyncio.run(main())
    finally:
        vj.BLOCK_SECONDS = old
    assert raw == "x1" and w._use_blmove is False
    assert env.r.lists[vj.PROC_PREFIX + "a"] == ["x1"], "حتی با BRPOP تو لیست در حال کار ثبت می‌شه"


# ───────────── فایل‌سیستم read-only (Hostless) ─────────────

def test_ytdlp_writes_only_under_temp_dir(monkeypatch, tmp_path):
    """yt-dlp نباید تو فایل کوکی اصلی بنویسه: --cookies کپی موقت
    nn-cookies-*.txt تو tempdir سیستمه (utils/cookies_file) و کش
    yt-dlp زیر TEMP_DIR می‌مونه."""
    from bot.config import settings
    ro = tmp_path / "ro"
    ro.mkdir()
    ck = ro / "cookies.txt"
    ck.write_text("# Netscape HTTP Cookie File\n")
    ro.chmod(0o555)
    tmpd = tmp_path / "tmpdir"
    monkeypatch.setattr(settings, "TEMP_DIR", str(tmpd))
    monkeypatch.setattr(settings, "YOUTUBE_COOKIE_FILE", str(ck))
    cmds = []

    async def fake_run(cmd, timeout):
        cmds.append(cmd)
        return 1, "", "ERROR: fail"
    monkeypatch.setattr(vj, "_run", fake_run)
    out = tmpd / "vault" / "j1"
    out.mkdir(parents=True)
    try:
        info, err = asyncio.run(vj.download_audio(_job(1), out))
    finally:
        ro.chmod(0o755)
    assert info is None
    import tempfile

    for c in cmds:
        if "--cookies" in c:
            used = c[c.index("--cookies") + 1]
            assert used != str(ck), "کوکیِ اصلی هیچ‌وقت مستقیم به yt-dlp داده نمی‌شه"
            assert os.path.dirname(used) == tempfile.gettempdir()
            assert os.path.basename(used).startswith("nn-cookies-") and used.endswith(".txt")
            with open(used, encoding="utf-8") as fh:
                assert fh.read() == "# Netscape HTTP Cookie File\n"
        if "--cache-dir" in c:
            assert c[c.index("--cache-dir") + 1].startswith(str(tmpd))
    assert any("--cookies" in c for c in cmds) and any("--cache-dir" in c for c in cmds)
    assert ck.read_text() == "# Netscape HTTP Cookie File\n"


def test_download_accepted_when_ytdlp_fails_only_at_cookie_save(monkeypatch, tmp_path):
    from bot.config import settings
    monkeypatch.setattr(settings, "TEMP_DIR", str(tmp_path))
    out = tmp_path / "vault" / "j1"
    out.mkdir(parents=True)
    f = out / "v1.mp3"
    f.write_bytes(b"1" * 10)

    async def fake_run(cmd, timeout):
        return 1, json.dumps({"filepath": str(f), "duration": 1, "title": "t", "uploader": "u", "webpage_url": "w"}), \
            "OSError: [Errno 30] Read-only file system: '/app/cookies.txt'"
    monkeypatch.setattr(vj, "_run", fake_run)
    info, err = asyncio.run(vj.download_audio(_job(1), out))
    assert info and info["filepath"] == str(f)


def test_vault_only_import_is_light_and_never_polls():
    """VAULT_ONLY: aiogram/Celery/SQLAlchemy لود نمی‌شن (Hostless ۲۵۶ مگ) و getUpdates ممنوعه (409)."""
    code = (
        "import sys, vault_worker\n"
        "from worker import vault_jobs, vault_bot\n"
        "heavy=[m for m in ('aiogram','celery','sqlalchemy','worker.tasks','bot.main','aiosqlite') if m in sys.modules]\n"
        "print(heavy)\n"
    )
    env = {**os.environ, "VAULT_ONLY": "1", "BOT_TOKEN": "123456:TEST"}
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "[]", out.stdout
    assert "getUpdates" not in ALLOWED_METHODS


def test_vault_worker_source_has_no_polling():
    import ast
    tree = ast.parse((ROOT / "vault_worker.py").read_text(encoding="utf-8"))
    src = " ".join(n.attr if isinstance(n, ast.Attribute) else n.id for n in ast.walk(tree) if isinstance(n, (ast.Attribute, ast.Name)))
    for bad in ("start_polling", "getUpdates", "get_updates", "Dispatcher"):
        assert bad not in src


def test_run_all_vault_only_spawns_only_vault(monkeypatch):
    import run_all
    monkeypatch.setenv("VAULT_ONLY", "1")
    monkeypatch.setenv("REDIS_URL", "rediss://default:x@solid-cat.upstash.io:6379")
    procs = run_all._build_process_list()
    assert [n for n, _ in procs] == ["vault"]


def test_run_all_logs_to_stdout_when_project_dir_readonly(monkeypatch, tmp_path):
    import run_all
    ro = tmp_path / "app"
    ro.mkdir()
    ro.chmod(0o555)
    monkeypatch.setattr(run_all, "ROOT", ro)
    monkeypatch.delenv("LOG_TO_STDOUT", raising=False)
    try:
        if os.access(ro, os.W_OK):
            pytest.skip("running as root: chmod doesn't make it read-only")
        assert run_all._writable_logs_dir() is None, "لاگِ /tmp روی Hostless دیده نمی‌شه؛ باید stdout باشه"
    finally:
        ro.chmod(0o755)


# ───────────── گاورنر CPU ─────────────

def test_governor_off_on_host_capped_cpu(monkeypatch, tmp_path):
    from utils import cpu_governor as cg
    (tmp_path / "cpu.max").write_text("10000 100000\n")
    assert cg.cgroup_cpu_quota(str(tmp_path)) == pytest.approx(0.1)
    monkeypatch.setattr(cg, "cgroup_cpu_quota", lambda root="/sys/fs/cgroup": 0.1)
    monkeypatch.delenv("CPU_GOV_ENABLED", raising=False)
    g = cg.CpuGovernor()
    assert g.enabled is False and "quota" in g.disabled_reason
    monkeypatch.setenv("CPU_GOV_ENABLED", "1")
    assert cg.CpuGovernor().enabled is True, "CPU_GOV_ENABLED=1 اجباری روشنش می‌کنه"


def test_governor_on_for_wispbyte_quota(monkeypatch, tmp_path):
    from utils import cpu_governor as cg
    (tmp_path / "cpu.max").write_text("35000 100000\n")
    assert cg.cgroup_cpu_quota(str(tmp_path)) == pytest.approx(0.35)
    (tmp_path / "cpu.max").write_text("max 100000\n")
    assert cg.cgroup_cpu_quota(str(tmp_path)) is None
    monkeypatch.setattr(cg, "cgroup_cpu_quota", lambda root="/sys/fs/cgroup": 0.35)
    monkeypatch.delenv("CPU_GOV_ENABLED", raising=False)
    assert cg.CpuGovernor().enabled is True


def test_governor_pause_does_not_outlive_lock_or_heartbeat():
    """مکث سختِ گاورنر (حداکثر CPU_GOV_HARD_MAX ثانیه) باید خیلی کمتر از TTLها باشه."""
    from utils import cpu_governor as cg
    g = cg.CpuGovernor()
    assert g.hard_max < vj.HB_TTL - vj.HB_EVERY
    assert g.hard_max < vj.LOCK_TTL


# ───────────── LiteBot ─────────────

class _Resp:
    def __init__(self, body, code=200):
        self._b, self.status_code = body, code

    def json(self):
        return self._b


class _Client:
    def __init__(self, bodies):
        self.bodies, self.posts = list(bodies), []

    async def post(self, url, data=None, files=None, timeout=None):
        self.posts.append((url, data, {k: v[0] for k, v in (files or {}).items()}))
        return _Resp(self.bodies.pop(0))


def test_litebot_send_audio_multipart_and_errors(tmp_path, monkeypatch):
    f = tmp_path / "a.mp3"
    f.write_bytes(b"x")
    c = _Client([
        {"ok": True, "result": {"message_id": 5, "audio": {"file_id": "F", "file_unique_id": "U", "duration": 3}}},
        {"ok": False, "error_code": 400, "description": "Bad Request: wrong thumbnail"},
        {"ok": False, "error_code": 429, "description": "Too Many", "parameters": {"retry_after": 1}},
        {"ok": True, "result": {"id": 1, "username": "NightNote_DL_bot"}},
    ])
    bot = LiteBot("123:ABC", client=c)
    monkeypatch.setattr(asyncio, "sleep", _fast_sleep)

    async def main():
        m = await bot.send_audio(chat_id=-1001, audio=LiteFile(str(f), "Artist - T.mp3"), title="T", performer=None)
        assert m.message_id == 5 and m.audio.file_unique_id == "U"
        with pytest.raises(LiteBadRequest):
            await bot.send_audio(chat_id=-1001, audio=LiteFile(str(f)), thumbnail=LiteFile(str(f)))
        me = await bot.get_me()
        assert me.username == "NightNote_DL_bot"
        with pytest.raises(LiteTelegramError):
            await bot.call("getUpdates")
    asyncio.run(main())
    url, data, files = c.posts[0]
    assert url.endswith("/sendAudio") and files == {"audio": "Artist - T.mp3"}
    assert "performer" not in data and data["chat_id"] == "-1001"
    assert "BadRequest" in LiteBadRequest.__name__
