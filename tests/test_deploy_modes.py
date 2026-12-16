"""deploy.sh: حالت normal پیش‌فرضه و هیچ ترفند هاست رایگانی تو .env نمی‌ذاره."""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "deploy" / "deploy.sh"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="bash لازمه")


def _dry_run(tmp_path, *args, extra_env=None):
    env = {
        **os.environ,
        "INSTALL_DIR": str(ROOT), "DATA_DIR": str(tmp_path / "data"),
        "BOT_TOKEN": "1234567890:AAFakeFakeFakeFakeFakeFakeFakeFake123", "ADMIN_IDS": "1",
        "TELEGRAM_API_ID": "123456", "TELEGRAM_API_HASH": "0123456789abcdef0123456789abcdef",
        "SKIP_TOKEN_CHECK": "1", "NONINTERACTIVE": "1", "TMPDIR": str(tmp_path),
        **(extra_env or {}),
    }
    out = subprocess.run(["bash", str(SCRIPT), "--dry-run", *args], env=env, capture_output=True,
                         text=True, timeout=120)
    return out


def _env_of(out) -> dict:
    import re

    m = re.search(r"\.env نمونه: (\S+)\)", out.stdout)
    assert m, "مسیر .env dry-run تو خروجی نیست"
    path = Path(m.group(1))
    kv = {}
    for line in path.read_text().splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            kv[k.strip()] = v.strip()
    shutil.rmtree(path.parent, ignore_errors=True)
    return kv


def test_normal_mode_is_default_and_clean(tmp_path):
    out = _dry_run(tmp_path)
    assert out.returncode == 0, out.stdout[-2000:] + out.stderr[-2000:]
    env = _env_of(out)
    assert env["DEPLOY_MODE"] == "normal"
    assert env["LITE_MODE"] == "0" and env["DB_SNAPSHOT"] == "0" and env["SELFTEST_QUEUE"] == "0"
    assert env["WARP_PROXY"] == "0"
    assert env["USE_LOCAL_BOT_API_SERVER"] == "true" and env["MAX_FILE_SIZE_MB"] == "2000"
    assert env["BOT_API_AUTOSTART"] == "0"
    assert "telegram-bot-api.service" in out.stdout
    assert "downloader-worker@" in out.stdout and "logrotate" in out.stdout


def test_warp_only_with_flag(tmp_path):
    out = _dry_run(tmp_path, "--warp")
    assert out.returncode == 0
    assert _env_of(out)["WARP_PROXY"] == "1"


def test_bot_api_off_means_cloud_50mb(tmp_path):
    out = _dry_run(tmp_path, "--bot-api", "off")
    assert out.returncode == 0
    env = _env_of(out)
    assert env["USE_LOCAL_BOT_API_SERVER"] == "false" and env["MAX_FILE_SIZE_MB"] == "50"


def test_unknown_mode_rejected(tmp_path):
    out = _dry_run(tmp_path, "--mode", "weird")
    assert out.returncode == 2


def test_free_host_script_requires_explicit_mode():
    out = subprocess.run(["bash", str(ROOT / "deploy" / "free_host.sh")], capture_output=True, text=True, timeout=30)
    assert out.returncode == 2
