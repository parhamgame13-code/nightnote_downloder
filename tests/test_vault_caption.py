"""آینه‌ی انبار (NightNote Vault) با کپشن کامل اطلاعات + ثبت استفاده‌ی دوباره از کش."""
import asyncio
import os

os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN-DO-NOT-USE")

from worker import vault_jobs as vj  # noqa: E402

INFO = {
    "user_id": 8263223680, "username": "parham", "first_name": "Parham", "last_name": "Game",
    "url": "https://www.youtube.com/watch?v=abc", "site": "youtube", "title": "Some <Video>",
    "quality": "720p", "fmt": "mp4", "size_mb": 12.34, "duration": 3725, "when": "2026-12-16 20:54 (تهران)",
    "kind": "video", "_enriched": True,
}


def test_caption_has_every_field():
    c = vj.build_vault_caption(INFO)
    for part in ("<code>8263223680</code>", "@parham", "Parham Game", "https://www.youtube.com/watch?v=abc",
                 "youtube", "Some &lt;Video&gt;", "720p / mp4", "12.3 MB", "1:02:05", "2026-12-16 20:54 (تهران)"):
        assert part in c, part
    assert len(c) <= 1024


def test_caption_always_fits_1024():
    big = dict(INFO, title="T" * 3000, url="https://x.com/" + "a" * 3000, first_name="N" * 500)
    c = vj.build_vault_caption(big)
    assert len(c) <= 1024
    assert "<code>8263223680</code>" in c and "720p" in c and "(تهران)" in c


def test_tehran_time_format():
    assert vj.tehran_now(0).startswith("1970-01-01 03:30") and vj.tehran_now(0).endswith("(تهران)")


class FakeRedis:
    def __init__(self):
        self.h, self.s = {}, set()

    async def hmget(self, key, keys):
        return [self.h.get(k) for k in keys]

    async def hset(self, key, mapping):
        self.h.update(mapping)

    async def smismember(self, key, keys):
        return [k in self.s for k in keys]

    async def sadd(self, key, *vals):
        self.s.update(vals)

    async def get(self, key):
        return "-100123"

    async def set(self, key, val, ex=None):
        self.h["__set__" + key] = (val, ex)


class FakeBot:
    def __init__(self):
        self.calls = []
        self.n = 500

    async def get_chat(self, cid):
        raise RuntimeError("not needed")

    def _m(self):
        self.n += 1
        return type("M", (), {"message_id": self.n})()

    async def send_video(self, cid, fid, **kw):
        self.calls.append(("video", cid, fid, kw))
        return self._m()

    async def send_message(self, cid, text, **kw):
        self.calls.append(("text", cid, text, kw))
        return self._m()


class VidMsg:
    chat = type("C", (), {"id": 8263223680})()
    video = type("V", (), {"file_unique_id": "AgADxyz", "file_id": "FILEID", "duration": 61,
                           "file_size": 5 * 1024 * 1024, "mime_type": "video/mp4"})()


def test_first_send_posts_full_caption_then_reuse_replies(monkeypatch):
    r = FakeRedis()
    bot = FakeBot()

    async def fake_r():
        return r

    monkeypatch.setattr(vj, "_mirror_r", fake_r)
    monkeypatch.setattr(vj, "mirror_enabled", lambda: True)
    monkeypatch.delenv("VAULT_CHAT_ID", raising=False)
    vj._mirror_cfg.clear()

    assert asyncio.run(vj.mirror_media(bot, VidMsg(), dict(INFO))) is True
    kind, cid, fid, kw = bot.calls[0]
    assert kind == "video" and cid == -100123 and fid == "FILEID"
    assert "@parham" in kw["caption"] and len(kw["caption"]) <= 1024
    assert r.h["u:AgADxyz"] == "501"
    import json as _json
    last, ex = r.h["__set__" + vj.LAST_POST_KEY]
    last = _json.loads(last)
    assert last["message_id"] == 501 and "@parham" in last["caption"] and ex == 3600

    other = dict(INFO, user_id=42, username="ali", first_name="Ali", last_name=None, reuse=True)
    assert asyncio.run(vj.mirror_media(bot, VidMsg(), other)) is True
    kind, cid, text, kw = bot.calls[1]
    assert kind == "text" and kw["reply_to_message_id"] == 501
    assert "<code>42</code>" in text and "@ali" in text and len(bot.calls) == 2


def test_adult_never_reaches_vault(monkeypatch):
    bot = FakeBot()
    monkeypatch.setattr(vj, "mirror_enabled", lambda: True)
    adult = dict(INFO, url="https://www.pornhub.com/view_video.php?viewkey=1")
    assert asyncio.run(vj.mirror_media(bot, VidMsg(), adult)) is False
    assert bot.calls == []


def test_cached_send_logs_reuse_with_requester():
    from pathlib import Path
    src = (Path(__file__).resolve().parent.parent / "bot" / "main.py").read_text()
    assert src.count("_send_cached_file(callback.message, cached, requester=callback.from_user)") == 2
    assert "_send_cached_file(message, cached, requester=message.from_user)" in src
    fn = src[src.index("async def _send_cached_file(target, cached, requester=None)"):]
    fn = fn[:fn.index("async def _send_cached_file_inner")]
    assert "reuse=True" in fn and "_adult(" in fn


def test_vault_post_survives_redis_outage(monkeypatch):
    """Redis (اتصال تازه) در دسترس نیست: پست انبار با کپشن کامل باز هم می‌ره."""
    class DeadRedis:
        async def _boom(self, *a, **k):
            raise ConnectionError("Timeout connecting to server")
        hmget = hset = get = smismember = sadd = _boom

    bot = FakeBot()

    async def fake_r():
        return DeadRedis()

    monkeypatch.setattr(vj, "_mirror_r", fake_r)
    monkeypatch.setattr(vj, "mirror_enabled", lambda: True)
    monkeypatch.delenv("VAULT_CHAT_ID", raising=False)
    vj._mirror_cfg.clear()
    vj._mirror_cfg["chat"] = (0.0, "-100777")       # از تشخیص کانال موقع استارت (منقضی ولی معتبر)
    assert asyncio.run(vj.mirror_media(bot, VidMsg(), dict(INFO))) is True
    kind, cid, fid, kw = bot.calls[0]
    assert kind == "video" and cid == -100777 and "@parham" in kw["caption"]


def test_worker_thread_loop_posts_before_job_returns(monkeypatch):
    """LITE_MODE: لوپ thread جاب با run_until_complete فقط تا آخر جاب می‌چرخه؛
    پست انبار باید قبل از برگشتن جاب انجام بشه (نه تسک پس‌زمینه‌ی معطل)."""
    r = FakeRedis()
    bot = FakeBot()

    async def fake_r():
        return r

    monkeypatch.setattr(vj, "_mirror_r", fake_r)
    monkeypatch.setattr(vj, "mirror_enabled", lambda: True)
    monkeypatch.delenv("VAULT_CHAT_ID", raising=False)
    vj._mirror_cfg.clear()

    async def job():
        return await vj.mirror_media_now(bot, VidMsg(), dict(INFO))

    loop = asyncio.new_event_loop()
    try:
        assert loop.run_until_complete(job()) is True
    finally:
        loop.close()
    assert bot.calls and bot.calls[0][0] == "video"


def test_mirror_media_now_times_out_quietly(monkeypatch):
    async def slow(*a, **k):
        await asyncio.sleep(5)
        return True

    monkeypatch.setattr(vj, "mirror_media", slow)
    assert asyncio.run(vj.mirror_media_now(None, None, {}, timeout=0.05)) is False


def test_mirror_redis_client_per_event_loop(monkeypatch):
    """کلاینت Redis بین لوپ‌های threadهای مختلف شریک نمی‌شه (RuntimeError different loop)."""
    import threading
    monkeypatch.setenv("VAULT_REDIS_URL", "redis://example.invalid:6379/0")
    vj._mirror_redis.clear()
    got = []

    loops = []

    def run_new():
        lp = asyncio.new_event_loop()
        loops.append(lp)  # لوپ زنده بمونه (مثل لوپ thread جاب)
        got.append(lp.run_until_complete(vj._mirror_r()))
        got.append(lp.run_until_complete(vj._mirror_r()))

    def in_thread():
        run_new()

    run_new()
    t = threading.Thread(target=in_thread)
    t.start()
    t.join()
    assert all(g is not None for g in got)
    assert got[0] is got[1] and got[2] is got[3] and got[0] is not got[2]
    for lp in loops:
        lp.close()
    vj._mirror_redis.clear()
