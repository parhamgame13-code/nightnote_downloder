"""
migrationها باید دقیقاً همون اسکیمای db/models.py رو بسازن - هم روی دیتابیس
تازه، هم روی دیتابیس قدیمی‌ای که با create_all (بدون alembic) ساخته شده.
(قبلاً نصب تازه با «no such column: bot_config.description» کرش می‌کرد.)
اجرا در زیرپروسه تا fileConfig داخل env.py لاگرهای تست رو دست نزنه.
"""
import os
import subprocess
import sys
from pathlib import Path

from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import create_engine

ROOT = Path(__file__).resolve().parent.parent


def _run(code: str, db_path: Path) -> subprocess.CompletedProcess:
    env = {
        **os.environ,
        "BOT_TOKEN": "123456:TEST-TOKEN-DO-NOT-USE",
        "DATABASE_URL": f"sqlite+aiosqlite:///{db_path}",
        "PYTHONPATH": str(ROOT),
    }
    return subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)


def _missing_schema(db_path: Path) -> list:
    from db.models import Base

    engine = create_engine(f"sqlite:///{db_path}")
    try:
        with engine.connect() as conn:
            diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    finally:
        engine.dispose()
    return [d for d in diff if isinstance(d, tuple) and d[0] in ("add_column", "add_table")]


def test_fresh_database_matches_models(tmp_path):
    db = tmp_path / "fresh.db"
    res = _run("from db.migrate import migrate; print(migrate())", db)
    assert res.returncode == 0, res.stderr[-2000:]
    assert _missing_schema(db) == []
    # استارت بات (create_all + seed) نباید روی اسکیمای migration کرش کنه
    res = _run("import asyncio; from db.session import init_db; asyncio.run(init_db())", db)
    assert res.returncode == 0, res.stderr[-2000:]


def test_legacy_create_all_database_is_adopted(tmp_path):
    db = tmp_path / "legacy.db"
    res = _run("import asyncio; from db.session import init_db; asyncio.run(init_db())", db)
    assert res.returncode == 0, res.stderr[-2000:]
    res = _run("from db.migrate import migrate; print(migrate())", db)
    assert res.returncode == 0, res.stderr[-2000:]
    assert "stamp+upgrade" in res.stdout
    # اجرای دوباره idempotent
    res = _run("from db.migrate import migrate; print(migrate())", db)
    assert res.returncode == 0 and "upgrade" in res.stdout
