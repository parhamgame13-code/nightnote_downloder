"""انتقال به Hostless رایگان: لفافه‌ی بات‌چک یوتیوب + اسنپ‌شات دیتابیس در Redis."""
import os
import sqlite3

os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN-DO-NOT-USE")

from utils import ytdlp_wrap as w  # noqa: E402


def test_variants_only_for_youtube():
    assert w.variants(["--dump-json", "https://soundcloud.com/a/b"], "socks5h://x:1") == [[]]
    v = w.variants(["--dump-json", "https://youtu.be/abc"], "socks5h://x:1")
    assert v[0] == [] and ["--proxy", "socks5h://x:1"] in v and len(v) == 4
    assert w.variants(["ytsearch5:foo audio"], None) == [[], ["--extractor-args", w._CLIENTS]]


def test_variants_respect_caller_client_and_proxy():
    args = ["--proxy", "socks5h://p:1", "--extractor-args", "youtube:player_client=tv", "https://youtube.com/watch?v=x"]
    assert w.variants(args, "socks5h://x:1") == [[]]


def test_bot_check_detection():
    assert w.is_bot_check("ERROR: [youtube] x: Sign in to confirm you’re not a bot. This helps")
    assert not w.is_bot_check("ERROR: Sign in to confirm your age")
    assert not w.is_bot_check("HTTP Error 403: Forbidden")


class _FakeRedis:
    def __init__(self):
        self.d = {}

    def set(self, k, v):
        self.d[k] = v if isinstance(v, bytes) else str(v).encode()

    def get(self, k):
        return self.d.get(k)


def test_db_snapshot_roundtrip(tmp_path, monkeypatch):
    from utils import db_snapshot as s
    from bot.config import settings

    db = tmp_path / "data" / "bot.db"
    db.parent.mkdir()
    con = sqlite3.connect(db)
    con.execute("create table t(x)")
    con.execute("insert into t values (42)")
    con.commit()
    con.close()
    cookie = tmp_path / "cookies" / "cookies.txt"
    cookie.parent.mkdir()
    cookie.write_text("# Netscape HTTP Cookie File\n")
    fake = _FakeRedis()
    monkeypatch.setenv("DB_SNAPSHOT", "1")
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{db}")
    monkeypatch.setattr(settings, "COOKIES_FILE", str(cookie))
    monkeypatch.setattr(s, "_client", lambda: fake)
    monkeypatch.setattr(s, "_last_hash", None)
    assert s.snapshot_now() == "saved"
    assert s.snapshot_now() == "unchanged"
    db.unlink()
    cookie.unlink()
    assert s.restore() == "restored"
    assert sqlite3.connect(db).execute("select x from t").fetchone() == (42,)
    assert cookie.read_text().startswith("# Netscape")
    assert s.restore() == "exists"


def test_db_snapshot_off_by_default(monkeypatch):
    from utils import db_snapshot as s

    monkeypatch.delenv("DB_SNAPSHOT", raising=False)
    assert s.snapshot_now() == "skip" and s.restore() == "skip"
