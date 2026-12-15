import asyncio
import os
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("BOT_TOKEN", "123456:TEST")

from worker import vault_jobs as vj  # noqa: E402


def test_helpers():
    assert vj.is_spotify_track("https://open.spotify.com/track/abc?si=1")
    assert not vj.is_spotify_track("https://open.spotify.com/album/abc")
    assert vj.audio_filename("Taghdir", "Shadmehr Aghili") == "Shadmehr Aghili - Taghdir.mp3"
    assert vj.audio_filename('a/b:c"', "") == "abc.mp3"
    assert vj.search_src("Taghdir", "Shadmehr", "scsearch1") == "scsearch1:Shadmehr Taghdir audio"


def test_build_cmd_and_parse(tmp_path):
    cmd = vj.build_cmd(["yt-dlp"], "https://www.youtube.com/watch?v=x", tmp_path, ["--foo"])
    assert cmd[:3] == ["yt-dlp", "--foo", "https://www.youtube.com/watch?v=x"]
    assert "-x" in cmd and "--no-playlist" in cmd and f"{vj.max_audio_mb()}M" in cmd
    out = 'noise\n{"filepath": "/tmp/a.mp3", "duration": 245.0, "title": "T", "uploader": "U", "webpage_url": "u"}\n'
    assert vj.parse_print(out)["duration"] == 245.0
    assert vj.parse_print("nothing") is None


class FakeRedis:
    def __init__(self, data):
        self.data, self.h = dict(data), {}

    async def get(self, k):
        return self.data.get(k)

    async def hget(self, k, f):
        return self.h.get((k, f))

    async def hset(self, k, f, v):
        self.h[(k, f)] = v


class FakeBot:
    def __init__(self):
        self.sent = []

    async def send_audio(self, **kw):
        self.sent.append(kw)
        return SimpleNamespace(message_id=77, audio=SimpleNamespace(file_unique_id="FU", file_id="FI", file_name="x.mp3", duration=245))


def _jobs(monkeypatch, tmp_path, redis_data):
    from bot.config import settings
    monkeypatch.setattr(settings, "TEMP_DIR", str(tmp_path))
    j = vj.VaultJobs(FakeBot(), "rediss://x")
    j.r = FakeRedis(redis_data)
    sent = []

    async def notify(p):
        sent.append(p)
        return True
    j.notify = notify
    return j, sent


def test_handle_uploads_and_notifies(monkeypatch, tmp_path):
    j, sent = _jobs(monkeypatch, tmp_path, {"vault:chat_id": "-1001"})

    async def fake_dl(job, out_dir):
        f = Path(out_dir) / "abc.mp3"
        f.write_bytes(b"0" * 2000)
        return {"filepath": str(f), "duration": 245, "title": "yt title", "uploader": "ch", "webpage_url": "https://youtu.be/abc"}, ""
    monkeypatch.setattr(vj, "download_audio", fake_dl)
    import time
    job = {"job_id": "j1", "url": "https://www.youtube.com/watch?v=abc", "title": "Taghdir", "performer": "Shadmehr", "key": "taghdir|shadmehr", "ts": time.time() * 1000}
    asyncio.run(j.handle(job))
    assert j.bot.sent[0]["chat_id"] == -1001 and j.bot.sent[0]["title"] == "Taghdir"
    assert sent[0]["ok"] and sent[0]["message_id"] == 77 and sent[0]["file_unique_id"] == "FU"
    assert j.r.h[("vault:k2m", "taghdir|shadmehr")] == "77"
    assert not (tmp_path / "vault" / "j1").exists(), "temp dir cleaned"


def test_handle_existing_and_stale(monkeypatch, tmp_path):
    import time
    j, sent = _jobs(monkeypatch, tmp_path, {"vault:chat_id": "-1001"})
    j.r.h[("vault:k2m", "k|p")] = "55"
    asyncio.run(j.handle({"job_id": "j2", "url": "u", "key": "k|p", "ts": time.time() * 1000}))
    assert sent[-1] == {"job_id": "j2", "ok": True, "existing": True, "message_id": 55}
    asyncio.run(j.handle({"job_id": "j3", "url": "u", "key": "x|y", "ts": (time.time() - 3600) * 1000}))
    assert sent[-1]["ok"] is False and sent[-1]["error"] == "stale job"


def test_handle_no_vault(monkeypatch, tmp_path):
    import time
    j, sent = _jobs(monkeypatch, tmp_path, {})
    asyncio.run(j.handle({"job_id": "j4", "url": "u", "key": "x|y", "ts": time.time() * 1000}))
    assert sent[-1]["error"] == "no vault chat id"
