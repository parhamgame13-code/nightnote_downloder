"""run_all: سرور جدا‌ی لینک مستقیم فقط وقتی بالا میاد که
DIRECT_LINK_ENABLED فعال و وب‌اپ خاموش باشه (وب‌اپ خودش /dl/ رو سرو می‌کنه)."""
import run_all


def _names(monkeypatch, **env):
    monkeypatch.setenv("REDIS_URL", "rediss://default:x@solid-cat.upstash.io:6379")
    monkeypatch.setenv("LITE_MODE", "1")
    monkeypatch.setenv("RUN_BOT", "0")
    monkeypatch.delenv("VAULT_ONLY", raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    return [n for n, _ in run_all._build_process_list()]


def test_directlink_starts_when_enabled_and_web_off(monkeypatch):
    names = _names(monkeypatch, RUN_WEB="0", DIRECT_LINK_ENABLED="true")
    assert names == ["directlink"]


def test_directlink_not_started_when_web_on(monkeypatch):
    names = _names(monkeypatch, RUN_WEB="1", DIRECT_LINK_ENABLED="true")
    assert names == ["web"]


def test_directlink_not_started_when_disabled(monkeypatch):
    names = _names(monkeypatch, RUN_WEB="0", DIRECT_LINK_ENABLED="false")
    assert names == []
