"""install.sh (نصب یک‌خطی) + nightnote + uninstall + توکن نامعتبر + مستندسازی کامل .env.example."""
import asyncio
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN-DO-NOT-USE")

ROOT = Path(__file__).resolve().parent.parent
DEPLOY = ROOT / "deploy" / "deploy.sh"
FAKE = "1234567890:AAFakeFakeFakeFakeFakeFakeFakeFake123"

needs_bash = pytest.mark.skipif(shutil.which("bash") is None, reason="bash لازمه")


def _dry(tmp_path, *args, extra=None, env_file_content=None):
    env = {
        **os.environ,
        "INSTALL_DIR": str(ROOT), "DATA_DIR": str(tmp_path / "data"), "TMPDIR": str(tmp_path),
        "BOT_TOKEN": FAKE, "SKIP_TOKEN_CHECK": "1", "NONINTERACTIVE": "1",
        **(extra or {}),
    }
    for k in ("ADMIN_IDS", "VAULT_CHAT_ID", "CHANNEL_USERNAME"):
        if k not in (extra or {}):
            env.pop(k, None)
    out = subprocess.run(["bash", str(DEPLOY), "--dry-run", *args], env=env, capture_output=True,
                         text=True, timeout=120)
    assert out.returncode == 0, out.stdout[-3000:] + out.stderr[-2000:]
    m = re.search(r"\.env نمونه: (\S+)\)", out.stdout)
    assert m
    path = Path(m.group(1))
    kv = {}
    for line in path.read_text().splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            kv[k.strip()] = v.strip()
    shutil.rmtree(path.parent, ignore_errors=True)
    return out, kv


@needs_bash
@pytest.mark.parametrize("script", ["install.sh", "deploy/nightnote", "deploy/uninstall.sh", "deploy/deploy.sh"])
def test_scripts_parse(script):
    assert subprocess.run(["bash", "-n", str(ROOT / script)]).returncode == 0
    assert os.access(ROOT / script, os.X_OK), f"{script} باید executable باشه"


@needs_bash
def test_defaults_vault_channel_and_admin_hint(tmp_path):
    out, env = _dry(tmp_path, extra={"VAULT_CHAT_ID": "-1001234567890", "CHANNEL_USERNAME": "@NightNote_official"})
    assert env["ADMIN_IDS"] == "8263223680"          # پیش‌فرض ادمین وقتی داده نشه
    assert env["VAULT_CHAT_ID"] == "-1001234567890"
    assert env["CHANNEL_USERNAME"] == "NightNote_official"
    assert env["YTDLP_JS_RUNTIMES"].startswith("node:")
    assert env["DEPLOY_MODE"] == "normal" and env["LITE_MODE"] == "0" and env["MAX_FILE_SIZE_MB"] == "2000"
    assert "RestartPreventExitStatus=78" in out.stdout


@needs_bash
def test_bad_vault_id_is_dropped(tmp_path):
    _out, env = _dry(tmp_path, extra={"VAULT_CHAT_ID": "12345", "ADMIN_IDS": "1"})
    assert env.get("VAULT_CHAT_ID", "") == ""


def test_normal_mode_has_no_token_relay():
    """سرور معمولی هیچ‌وقت توکن رو از رله (Worker/BOT_TOKEN_URL) نمی‌گیره؛ فقط از نصب‌کننده."""
    src = (ROOT / "install.sh").read_text() + DEPLOY.read_text() + (ROOT / "deploy" / "nightnote").read_text()
    assert "workers.dev" not in src and "tgp-" not in src
    assert re.search(r"for k in BOT_TOKEN_URL NN_KEY", DEPLOY.read_text())


def test_env_example_documents_every_variable():
    names = set()
    pats = [
        re.compile(r"(?:os\.environ\.get|os\.getenv|environ\.get|_env|env\.get)\(\s*[\"']([A-Z][A-Z0-9_]+)[\"']"),
        re.compile(r"os\.environ\[\s*[\"']([A-Z][A-Z0-9_]+)[\"']\s*\]"),
        re.compile(r"_flag\(\w+,\s*[\"']([A-Z][A-Z0-9_]+)[\"']"),
        re.compile(r"_flag\(\s*[\"']([A-Z][A-Z0-9_]+)[\"']"),
        re.compile(r"_cfg\(\s*[\"']([A-Z][A-Z0-9_]+)[\"']"),
    ]
    for p in ROOT.rglob("*.py"):
        rel = p.relative_to(ROOT).as_posix()
        if rel.startswith(("tests/", "venv/", ".venv/", "migrations/")) or "site-packages" in rel:
            continue
        t = p.read_text(errors="ignore")
        for r in pats:
            names.update(r.findall(t))
    cfg = (ROOT / "bot" / "config.py").read_text()
    names.update(re.findall(r"^    ([A-Z][A-Z0-9_]+)\s*:", cfg[cfg.index("class Settings"):], re.M))
    doc = set(re.findall(r"^#?\s*([A-Z][A-Z0-9_]+)=", (ROOT / ".env.example").read_text(), re.M))
    ignore = {"PATH", "HOME", "PORT_", "PYTHONPATH"}
    missing = sorted(n for n in names - doc - ignore if not n.startswith("_"))
    assert not missing, f"تو .env.example مستند نشدن: {missing}"


def test_env_example_has_no_real_secret():
    t = (ROOT / ".env.example").read_text()
    for line in t.splitlines():
        if line.startswith("BOT_TOKEN="):
            assert line == "BOT_TOKEN=123456:ABC-your-token-here"
    assert not re.search(r"\b\d{8,10}:AA[A-Za-z0-9_-]{30,}", t)


def test_invalid_token_exits_78_with_persian_message(tmp_path, monkeypatch):
    import bot.main as m

    monkeypatch.setattr(m.settings, "DATA_DIR", str(tmp_path), raising=False)

    class _S:
        async def close(self):
            return None

    monkeypatch.setattr(m.bot, "session", _S(), raising=False)
    with pytest.raises(SystemExit) as ei:
        asyncio.run(m._exit_invalid_token())
    assert ei.value.code == 78 == m.INVALID_TOKEN_EXIT_CODE
    marker = (tmp_path / ".token_invalid").read_text(encoding="utf-8")
    assert "توکن" in marker and "nightnote config" in marker


@needs_bash
def test_normal_mode_local_redis_cloud_goes_to_vault(tmp_path):
    """باگ واقعی VPS: REDIS_URL=Upstash → Celery db 2 → «Only 0th database» → حلقه‌ی ری‌استارت."""
    cloud = "rediss://default:secret@example.upstash.io:6379"
    out, env = _dry(tmp_path, extra={"ADMIN_IDS": "1", "REDIS_URL": cloud})
    assert env["REDIS_URL"] == "redis://127.0.0.1:6379/0"
    assert env["VAULT_REDIS_URL"] == cloud
    assert env["CPU_GOV_ENABLED"] == "0"                       # گاورنر CPU هیچ‌وقت روی VPS
    assert env["YTDLP_JS_RUNTIMES"].startswith("node:")        # Node برای یوتیوب
    assert "EnvironmentFile=-" in out.stdout                   # .env تو os.environ سرویس‌ها


@needs_bash
def test_normal_mode_local_redis_without_cloud(tmp_path):
    _out, env = _dry(tmp_path, extra={"ADMIN_IDS": "1", "REDIS_URL": "redis://127.0.0.1:6379/0"})
    assert env["REDIS_URL"] == "redis://127.0.0.1:6379/0"
    assert env.get("VAULT_REDIS_URL", "") == ""
