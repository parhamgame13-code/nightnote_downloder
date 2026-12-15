"""
اعمال امن migrationها - هم روی دیتابیس تازه، هم روی دیتابیسی که قبلاً با
create_all (استارت بات بدون alembic) ساخته شده و جدول alembic_version نداره.

قبلاً اسکریپت نصب فقط «alembic upgrade head» می‌زد: روی دیتابیس create_all
با «table already exists» شکست می‌خورد و فقط یه هشدار می‌داد (دیتابیس هیچ‌وقت
به‌روز نمی‌شد). حالا:
  - جدول alembic_version هست      → upgrade head
  - جدول‌ها هستن ولی نسخه نیست     → stamp 008 + upgrade head (009 هر ستون
                                      جاافتاده رو idempotent اضافه می‌کنه)
  - دیتابیس خالی                    → upgrade head

اجرا (از ریشه‌ی پروژه):  python -m db.migrate
"""
import sys
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect
from sqlalchemy.engine.url import make_url

ROOT = Path(__file__).resolve().parent.parent
_LEGACY_BASELINE = "008"


def _sync_url(url: str) -> str:
    parsed = make_url(url)
    driver = parsed.drivername
    if driver.startswith("sqlite"):
        parsed = parsed.set(drivername="sqlite")
    elif driver.startswith("postgresql"):
        parsed = parsed.set(drivername="postgresql+psycopg2") if _has_psycopg2() else None
    return parsed.render_as_string(hide_password=False) if parsed is not None else ""


def _has_psycopg2() -> bool:
    try:
        import psycopg2  # noqa: F401
        return True
    except ImportError:
        return False


def _async_url(url: str) -> str:
    """URL رو برای create_async_engine آماده می‌کنه (درایور async + رمز سالم).

    بدون این، DATABASE_URL ساده‌ی «postgresql://...» وقتی psycopg2 نصب
    نیست (تو requirements هم نیست) این‌جا با ModuleNotFoundError کرش
    می‌کرد و نصب تازه‌ی Postgres اصلاً به migration نمی‌رسید."""
    parsed = make_url(url)
    if parsed.drivername == "sqlite":
        parsed = parsed.set(drivername="sqlite+aiosqlite")
    elif parsed.drivername in ("postgresql", "postgres"):
        parsed = parsed.set(drivername="postgresql+asyncpg")
    return parsed.render_as_string(hide_password=False)


async def _tables_async(url: str) -> set[str]:
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(_async_url(url))
    try:
        async with engine.connect() as conn:
            return set(await conn.run_sync(lambda c: inspect(c).get_table_names()))
    finally:
        await engine.dispose()


def existing_tables(url: str) -> set[str]:
    sync_url = _sync_url(url)
    if sync_url:
        engine = create_engine(sync_url)
        try:
            with engine.connect() as conn:
                return set(inspect(conn).get_table_names())
        finally:
            engine.dispose()
    import asyncio

    return asyncio.run(_tables_async(url))


def migrate(url: str | None = None) -> str:
    if url is None:
        from bot.config import settings

        url = settings.DATABASE_URL
    import os

    os.environ["DATABASE_URL"] = url
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    tables = existing_tables(url)
    action = "upgrade"
    if "alembic_version" not in tables and "users" in tables:
        command.stamp(cfg, _LEGACY_BASELINE)
        action = "stamp+upgrade"
    command.upgrade(cfg, "head")
    return action


if __name__ == "__main__":
    import os

    os.chdir(ROOT)
    result = migrate()
    print(f"migrations OK ({result})")
    sys.exit(0)
