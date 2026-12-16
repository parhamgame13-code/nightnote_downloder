"""
تست‌های utils/bot_api_server.py (راه‌اندازی خودکار Local Bot API Server) - بدون شبکه
و بدون اجرای پروسه‌ی واقعی: دانلود، Popen و چک سلامت mock می‌شن.
"""
import io
import json
import os
import tarfile
from types import SimpleNamespace

os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN-DO-NOT-USE")

import pytest

from utils import bot_api_server as bas


# ------------------------------------------------------------------ کمکی‌ها
def _layer(entries) -> bytes:
    """entries: [(name, bytes|None, linkname|None)] -> tar.gz"""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data, link in entries:
            ti = tarfile.TarInfo(name)
            if link is not None:
                ti.type = tarfile.SYMTYPE
                ti.linkname = link
                tf.addfile(ti)
            else:
                ti.size = len(data)
                tf.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


class FakeProc:
    def __init__(self, alive=True):
        self.alive = alive
        self.killed = False

    def poll(self):
        return None if self.alive else 1

    def kill(self):
        self.killed = True
        self.alive = False


class Recorder:
    def __init__(self, procs=None):
        self.calls = []
        self.procs = list(procs or [])

    def __call__(self, cmd, **kw):
        self.calls.append((cmd, kw))
        return self.procs.pop(0) if self.procs else FakeProc()


def _fake_downloader(calls):
    def dl(arch, dest, image):
        calls.append((arch, str(dest), image))
        (dest / "usr/local/bin").mkdir(parents=True)
        (dest / "lib").mkdir()
        (dest / "usr/local/bin/telegram-bot-api").write_text("bin")
        (dest / "lib/ld-musl-x86_64.so.1").write_text("ld")
        (dest / ".complete").write_text(image)
        return dest
    return dl


@pytest.fixture(autouse=True)
def _no_native(monkeypatch):
    monkeypatch.setattr(bas.shutil, "which", lambda name: None)
    monkeypatch.setattr(bas.time, "sleep", lambda s: None)
    monkeypatch.setattr(bas, "_server", None)


# ------------------------------------------------------------------ تست‌ها
def test_detect_arch():
    assert bas.detect_arch("x86_64", "Linux") == "amd64"
    assert bas.detect_arch("aarch64", "Linux") == "arm64"
    assert bas.detect_arch("armv7l", "Linux") is None
    assert bas.detect_arch("x86_64", "Darwin") is None


def test_disabled_does_nothing():
    env = {"USE_LOCAL_BOT_API_SERVER": "false"}
    assert bas.ensure_local_bot_api(env, health=lambda u: pytest.fail("no check")) == "disabled"


def test_already_running_reuses_server(tmp_path):
    env = {"DATA_DIR": str(tmp_path)}
    pop = Recorder()
    assert bas.ensure_local_bot_api(env, health=lambda u: True, popen=pop) == "running"
    assert pop.calls == []
    assert env["NN_BOT_API_ENSURED"] == "1"


def test_downloads_launches_and_waits(tmp_path):
    env = {"DATA_DIR": str(tmp_path), "LOCAL_BOT_API_URL": "http://127.0.0.1:8081"}
    dl_calls, pop = [], Recorder()
    states = iter([False, False, True])
    res = bas.ensure_local_bot_api(env, arch="amd64", downloader=_fake_downloader(dl_calls),
                                   popen=pop, health=lambda u: next(states, True),
                                   supervise=False, wait_seconds=5)
    assert res == "started"
    assert dl_calls and dl_calls[0][0] == "amd64"
    cmd, kw = pop.calls[0]
    assert cmd[0].endswith("ld-musl-x86_64.so.1") and "--library-path" in cmd
    assert "--local" in cmd and "--http-port=8081" in cmd and "--http-ip-address=127.0.0.1" in cmd
    # api_id/hash عمومی پیش‌فرض، و توکن بات به پروسه‌ی سرور نمی‌ره
    assert kw["env"]["TELEGRAM_API_ID"] == bas.PUBLIC_API_ID
    assert kw["env"]["TELEGRAM_API_HASH"] == bas.PUBLIC_API_HASH
    assert "BOT_TOKEN" not in kw["env"]
    assert kw["start_new_session"] is True
    assert env.get("USE_LOCAL_BOT_API_SERVER") != "false"
    assert env["BOT_API_LOCAL_FILES_DIR"]


def test_api_id_env_override_and_binary_cached(tmp_path):
    env = {"DATA_DIR": str(tmp_path), "TELEGRAM_API_ID": "999", "TELEGRAM_API_HASH": "h" * 32}
    dl_calls = []
    pop = Recorder()
    states = iter([False, True])
    bas.ensure_local_bot_api(env, arch="amd64", downloader=_fake_downloader(dl_calls), popen=pop,
                             health=lambda u: next(states, True), supervise=False, wait_seconds=5)
    assert pop.calls[0][1]["env"]["TELEGRAM_API_ID"] == "999"
    # دفعه‌ی دوم: باینری کش‌شده، دانلود دوباره نه
    states2 = iter([False, True])
    bas.ensure_local_bot_api(dict(env, NN_BOT_API_ENSURED=""), arch="amd64",
                             downloader=_fake_downloader(dl_calls), popen=Recorder(),
                             health=lambda u: next(states2, True), supervise=False, wait_seconds=5)
    assert len(dl_calls) == 1


def test_unsupported_arch_falls_back_to_cloud(tmp_path):
    env = {"DATA_DIR": str(tmp_path), "MAX_FILE_SIZE_MB": "2000"}
    res = bas.ensure_local_bot_api(env, arch="", health=lambda u: False, popen=Recorder(), wait_seconds=1)
    assert res == "fallback"
    assert env["USE_LOCAL_BOT_API_SERVER"] == "false"
    assert env["MAX_FILE_SIZE_MB"] == "50"


def test_download_failure_falls_back_never_raises(tmp_path):
    def boom(*a, **k):
        raise OSError("network down")
    env = {"DATA_DIR": str(tmp_path)}
    assert bas.ensure_local_bot_api(env, arch="amd64", downloader=boom, health=lambda u: False,
                                    popen=Recorder(), wait_seconds=1) == "fallback"
    assert env["USE_LOCAL_BOT_API_SERVER"] == "false"


def test_process_dies_on_start_falls_back(tmp_path):
    env = {"DATA_DIR": str(tmp_path)}
    pop = Recorder([FakeProc(alive=False)])
    assert bas.ensure_local_bot_api(env, arch="amd64", downloader=_fake_downloader([]), popen=pop,
                                    health=lambda u: False, wait_seconds=1) == "fallback"


def test_remote_url_only_waits_no_download(tmp_path):
    env = {"DATA_DIR": str(tmp_path), "LOCAL_BOT_API_URL": "http://telegram-bot-api:8081"}
    states = iter([False, False, True])
    res = bas.ensure_local_bot_api(env, arch="amd64",
                                   downloader=lambda *a: pytest.fail("no download for remote"),
                                   popen=lambda *a, **k: pytest.fail("no launch for remote"),
                                   health=lambda u: next(states, True), wait_seconds=30)
    assert res == "running"


def test_supervisor_restarts_dead_server(tmp_path):
    pop = Recorder()
    up = {"v": False}
    srv = bas.LocalBotApiServer({}, "http://127.0.0.1:8081", tmp_path, ["tba"], popen=pop,
                                health=lambda u: up["v"])
    srv.proc = FakeProc(alive=False)

    def popen_and_heal(cmd, **kw):
        up["v"] = True
        return Recorder.__call__(pop, cmd, **kw)
    srv._popen = popen_and_heal
    assert srv.check_once() is True
    assert srv.restarts == 1 and len(pop.calls) == 1
    # سالم: کاری نمی‌کنه
    assert srv.check_once() is True and srv.restarts == 1


def test_apply_to_settings_flips_on_fallback(tmp_path, monkeypatch):
    s = SimpleNamespace(USE_LOCAL_BOT_API_SERVER=True, LOCAL_BOT_API_URL="http://localhost:8081",
                        DATA_DIR=str(tmp_path), BOT_API_LOCAL_FILES_DIR=str(tmp_path / "f"),
                        MAX_FILE_SIZE_MB=2000)
    monkeypatch.setattr(bas, "ensure_local_bot_api", lambda env: "fallback")
    assert bas.apply_to_settings(s, {}) == "fallback"
    assert s.USE_LOCAL_BOT_API_SERVER is False and s.MAX_FILE_SIZE_MB == 50
    # لانچر قبلاً چک کرده: دوباره کاری نمی‌کنه
    s2 = SimpleNamespace(USE_LOCAL_BOT_API_SERVER=True)
    assert bas.apply_to_settings(s2, {"NN_BOT_API_ENSURED": "1"}) == "ensured"


def test_extract_layer_is_safe(tmp_path):
    blob = _layer([
        ("usr/local/bin/telegram-bot-api", b"BIN", None),
        ("lib/ld-musl-x86_64.so.1", b"LD", None),
        ("lib/libc.musl-x86_64.so.1", None, "ld-musl-x86_64.so.1"),
        ("usr/lib/libz.so.1", None, "libz.so.1.3"),
        ("usr/lib/libz.so.1.3", b"Z", None),
        ("usr/lib/evil.so", None, "/etc/passwd"),      # لینک مطلق: رد
        ("../escape.so", b"X", None),                   # بیرون از پوشه: رد
        ("etc/passwd", b"root", None),                  # لازم نیست: رد
        ("bin/sh", None, "/bin/busybox"),
    ])
    n = bas.extract_layer(blob, tmp_path)
    assert (tmp_path / "usr/local/bin/telegram-bot-api").read_bytes() == b"BIN"
    assert os.readlink(tmp_path / "lib/libc.musl-x86_64.so.1") == "ld-musl-x86_64.so.1"
    assert (tmp_path / "usr/lib/libz.so.1").read_bytes() == b"Z"
    assert not (tmp_path / "usr/lib/evil.so").exists()
    assert not (tmp_path / "etc").exists() and not (tmp_path.parent / "escape.so").exists()
    assert n == 5


def test_download_image_picks_arch_manifest(tmp_path):
    layer = _layer([("usr/local/bin/telegram-bot-api", b"BIN", None),
                    ("lib/ld-musl-aarch64.so.1", b"LD", None)])
    seen = []

    def http_get(url, headers=None, timeout=120):
        seen.append(url)
        if "auth.docker.io" in url:
            return json.dumps({"token": "t"}).encode()
        if url.endswith("/manifests/latest"):
            return json.dumps({"manifests": [
                {"digest": "sha256:amd", "platform": {"os": "linux", "architecture": "amd64"}},
                {"digest": "sha256:arm7", "platform": {"os": "linux", "architecture": "arm", "variant": "v7"}},
                {"digest": "sha256:arm64", "platform": {"os": "linux", "architecture": "arm64"}},
            ]}).encode()
        if url.endswith("/manifests/sha256:arm64"):
            return json.dumps({"layers": [{"digest": "sha256:l1"}]}).encode()
        if url.endswith("/blobs/sha256:l1"):
            return layer
        raise AssertionError(url)

    root = bas.download_image("arm64", tmp_path / "bin-arm64", http_get=http_get)
    assert (root / ".complete").exists()
    prefix = bas.launcher_prefix(root)
    assert prefix[0].endswith("ld-musl-aarch64.so.1") and prefix[-1].endswith("telegram-bot-api")
    assert not any("sha256:amd" in u for u in seen)


def test_load_dotenv_keys_only(tmp_path):
    (tmp_path / ".env").write_text("BOT_TOKEN=secret\nUSE_LOCAL_BOT_API_SERVER=true\nTELEGRAM_API_ID='5'\n")
    env = {"TELEGRAM_API_ID": "7"}
    bas._load_dotenv_into(env, tmp_path / ".env")
    assert "BOT_TOKEN" not in env
    assert env["USE_LOCAL_BOT_API_SERVER"] == "true" and env["TELEGRAM_API_ID"] == "7"


def test_local_login_refused_falls_back_before_cloud_logout(tmp_path):
    # API_ID_PUBLISHED_FLOOD: سرور محلی بالاست ولی getMe با 401 رد می‌شه → ابری بمون
    env = {"DATA_DIR": str(tmp_path), "LOCAL_BOT_API_URL": "http://127.0.0.1:8081",
           "BOT_TOKEN": "123:abc", "MAX_FILE_SIZE_MB": "900"}
    seen = []
    res = bas.ensure_local_bot_api(env, arch="amd64", downloader=_fake_downloader([]),
                                   popen=Recorder(), health=lambda u: True, supervise=False,
                                   wait_seconds=1, login_check=lambda u, t: seen.append(t) or True)
    assert res == "fallback"
    assert seen == ["123:abc"]
    assert env["USE_LOCAL_BOT_API_SERVER"] == "false"
    assert env["MAX_FILE_SIZE_MB"] == "50"


def test_local_login_ok_keeps_local(tmp_path):
    env = {"DATA_DIR": str(tmp_path), "BOT_TOKEN": "123:abc"}
    assert bas.ensure_local_bot_api(env, health=lambda u: True, popen=Recorder(),
                                    login_check=lambda u, t: False) == "running"
    assert env.get("USE_LOCAL_BOT_API_SERVER") != "false"


def test_login_refused_only_on_401(monkeypatch):
    import urllib.error

    class Op:
        def __init__(self, exc):
            self.exc = exc

        def open(self, *a, **k):
            raise self.exc

    for exc, want in ((urllib.error.HTTPError("u", 401, "x", {}, None), True),
                      (urllib.error.HTTPError("u", 502, "x", {}, None), False),
                      (OSError("down"), False)):
        monkeypatch.setattr(bas.urllib.request, "build_opener", lambda *a, e=exc: Op(e))
        assert bas.login_refused("http://127.0.0.1:8081", "1:x") is want
    assert bas.login_refused("http://127.0.0.1:8081", "") is False


def test_public_pair_rotation_on_refused_login(tmp_path):
    # جفت اول (Android) رد شد → جفت دوم امتحان می‌شه و همون می‌مونه، بدون fallback
    env = {"DATA_DIR": str(tmp_path), "BOT_TOKEN": "123:abc", "MAX_FILE_SIZE_MB": "400"}
    stale = tmp_path / "w" / "123:abc"
    stale.mkdir(parents=True)
    env["BOT_API_LOCAL_FILES_DIR"] = str(tmp_path / "w")
    answers = iter([True, False])
    pop = Recorder()
    health = iter([False, True, False, True])  # اول خالی، بالا، بعد kill آزاد، دوباره بالا
    res = bas.ensure_local_bot_api(env, arch="amd64", downloader=_fake_downloader([]), popen=pop,
                                   health=lambda u: next(health, True), supervise=False,
                                   wait_seconds=1, login_check=lambda u, t: next(answers))
    assert res == "started"
    ids = [kw["env"]["TELEGRAM_API_ID"] for _, kw in pop.calls]
    assert ids == [bas.PUBLIC_API_PAIRS[0][0], bas.PUBLIC_API_PAIRS[1][0]]
    assert not stale.exists()  # دیتابیس TDLib جفت قبلی پاک شد
    assert env["MAX_FILE_SIZE_MB"] == "400" and env.get("USE_LOCAL_BOT_API_SERVER") != "false"


def test_personal_pair_is_not_rotated(tmp_path):
    env = {"DATA_DIR": str(tmp_path), "BOT_TOKEN": "123:abc",
           "TELEGRAM_API_ID": "999", "TELEGRAM_API_HASH": "h" * 32}
    pop = Recorder()
    health = iter([False, True])
    res = bas.ensure_local_bot_api(env, arch="amd64", downloader=_fake_downloader([]), popen=pop,
                                   health=lambda u: next(health, True), supervise=False,
                                   wait_seconds=1, login_check=lambda u, t: True)
    assert res == "fallback" and len(pop.calls) == 1


def test_api_pairs_order():
    assert [p[0] for p in bas.api_pairs({})] == [p[0] for p in bas.PUBLIC_API_PAIRS]
    assert bas.api_pairs({"TELEGRAM_API_ID": "17349", "TELEGRAM_API_HASH": "x"})[0][0] == "17349"
    assert len(bas.api_pairs({"TELEGRAM_API_ID": "17349", "TELEGRAM_API_HASH": "x"})) == len(bas.PUBLIC_API_PAIRS)
    assert bas.api_pairs({"TELEGRAM_API_ID": "5", "TELEGRAM_API_HASH": "y"}) == [("5", "y", "personal")]
