"""relax NOT NULL / widen columns so migration-built DB matches models

چرا: migration 001 چند ستون رو NOT NULL ساخته بود درحالی‌که مدل‌ها
nullable‌ان و کد واقعاً NULL می‌نویسه — روی نصب تازه‌ی Postgres اولین
تنظیم ادمین (BotConfigCRUD.set با label_fa=None) و جاب بدون کیفیت
(selected_quality=None) و کش بدون حجم (file_size_mb=None) با
NotNullViolation کرش می‌کردن. 009 فقط ستون/جدول جاافتاده رو اضافه
می‌کرد و nullableها رو دست نمی‌زد.

همین‌طور چند VARCHAR تو 001 از مدل کوتاه‌ترن (username 128 در برابر
255 و...) که روی Postgres با StringDataRightTruncation کرش می‌کنن، و
created_atها timestamptz‌ان درحالی‌که مدل DateTime ساده‌ست و کد با
datetime.utcnow() (بدون tz) کار می‌کنه.

این migration inspect-محور و idempotent هست: فقط جایی که اسکیمای
واقعی با مدل فرق داره ALTER می‌زنه. روی SQLite پروداکشن که با
create_all ساخته شده (nullableها از قبل درستن) عملاً no-op هست و هیچ
بازسازی جدولی انجام نمی‌شه. فقط شل‌کردن (relax/widen) انجام می‌شه؛
NOT NULL جدید یا باریک‌کردن ستون هرگز — داده‌ی موجود نباید بشکنه.

Revision ID: 011
Revises: 010
Create Date: 2026-12-15 00:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "011"
down_revision: Union[str, None] = "010"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


# فهرست استاتیک mismatchهای 001 برای حالت offline (--sql) که inspect ممکن نیست
_OFFLINE_RELAX = [
    ("bot_config", "label_fa"), ("bot_config", "value_type"),
    ("bot_config", "updated_at"), ("file_cache", "file_size_mb"),
    ("file_cache", "hit_count"), ("file_cache", "created_at"),
    ("file_cache", "last_used_at"), ("users", "is_banned"),
    ("users", "daily_download_count"), ("users", "created_at"),
    ("download_jobs", "selected_quality"), ("download_jobs", "status"),
    ("download_jobs", "created_at"),
]
_OFFLINE_WIDEN = [
    ("bot_config", "key", sa.String(255)),
    ("bot_config", "value_type", sa.String(50)),
    ("file_cache", "url_hash", sa.String(255)),
    ("file_cache", "quality", sa.String(100)),
    ("users", "username", sa.String(255)),
    ("download_jobs", "detected_site", sa.String(100)),
    ("download_jobs", "selected_quality", sa.String(50)),
    ("download_jobs", "celery_task_id", sa.String(255)),
    ("download_jobs", "playlist_id", sa.String(255)),
]
_OFFLINE_DETZ = [
    ("bot_config", "updated_at"), ("file_cache", "created_at"),
    ("file_cache", "last_used_at"), ("users", "created_at"),
    ("download_jobs", "created_at"), ("download_jobs", "finished_at"),
]


def _upgrade_offline(is_pg: bool) -> None:
    if not is_pg:
        return  # SQLite offline: بازسازی جدول بدون inspect ممکن نیست؛ آنلاین انجام می‌شه
    for table_name, column_name in _OFFLINE_RELAX:
        op.alter_column(table_name, column_name, nullable=True)
    for table_name, column_name, type_ in _OFFLINE_WIDEN:
        op.alter_column(table_name, column_name, type_=type_)
    for table_name, column_name in _OFFLINE_DETZ:
        op.execute(
            sa.text(
                f'ALTER TABLE "{table_name}" ALTER COLUMN "{column_name}" '
                f"TYPE TIMESTAMP USING \"{column_name}\" AT TIME ZONE 'UTC'"
            )
        )


def upgrade() -> None:
    from db.models import Base

    bind = op.get_bind()
    is_pg = bind.dialect.name == "postgresql"
    if op.get_context().as_sql:  # حالت offline (--sql): inspect ممکن نیست
        _upgrade_offline(is_pg)
        return
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())

    for table in Base.metadata.sorted_tables:
        if table.name not in existing_tables:
            continue
        db_cols = {c["name"]: c for c in inspector.get_columns(table.name)}

        relax = []  # (model_col, db_col) — NOT NULL دیتابیس، nullable مدل
        widen = []  # فقط Postgres: VARCHAR کوتاه‌تر از مدل / int به‌جای bigint
        detz = []  # فقط Postgres: timestamptz در برابر DateTime ساده‌ی مدل
        for col in table.columns:
            db_col = db_cols.get(col.name)
            if db_col is None:
                continue
            if not db_col["nullable"] and col.nullable:
                relax.append((col, db_col))
            if not is_pg:
                continue
            db_type, model_type = db_col["type"], col.type
            if (
                isinstance(db_type, sa.String)
                and not isinstance(db_type, sa.Text)
                and isinstance(model_type, sa.String)
                and db_type.length
                and model_type.length
                and db_type.length < model_type.length
            ):
                widen.append(col)
            elif isinstance(model_type, sa.BigInteger) and not isinstance(
                db_type, sa.BigInteger
            ):
                widen.append(col)
            if (
                isinstance(db_type, sa.DateTime)
                and getattr(db_type, "timezone", False)
                and isinstance(model_type, sa.DateTime)
                and not getattr(model_type, "timezone", False)
            ):
                detz.append(col)

        if is_pg:
            for col, _db_col in relax:
                op.alter_column(table.name, col.name, nullable=True)
            for col in widen:
                op.alter_column(table.name, col.name, type_=col.type)
            for col in detz:
                # مقدارهای موجود با قرارداد utcnow ذخیره شدن؛ AT TIME ZONE
                # 'UTC' همون ساعت دیواری UTC رو نگه می‌داره
                op.execute(
                    sa.text(
                        f'ALTER TABLE "{table.name}" ALTER COLUMN "{col.name}" '
                        f"TYPE TIMESTAMP USING \"{col.name}\" AT TIME ZONE 'UTC'"
                    )
                )
        elif relax:
            # SQLite: تغییر nullable یعنی بازسازی جدول (batch)؛ فقط وقتی
            # واقعاً mismatch هست (پروداکشن create_all این‌جا نمی‌رسه)
            with op.batch_alter_table(table.name) as batch:
                for col, db_col in relax:
                    batch.alter_column(
                        col.name, existing_type=db_col["type"], nullable=True
                    )


def downgrade() -> None:
    # برگردوندن NOT NULL/باریک‌کردن ستون داده‌ی NULL/بلند موجود رو
    # می‌شکنه - عمداً no-op (مثل 008/009).
    pass
