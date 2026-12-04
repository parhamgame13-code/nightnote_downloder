"""reconcile schema with models (missing columns/tables/indexes + enum labels)

چرا: migrationهای 001..008 هیچ‌وقت با db/models.py هم‌گام نشده بودن. روی
نصبِ تازه (که deploy اول «alembic upgrade head» می‌زنه و بعد بات init_db رو)
جدول‌ها از روی migrationها ساخته می‌شدن و create_all دیگه ستونی به جدول
موجود اضافه نمی‌کنه - نتیجه: بات همون استارت اول با
«no such column: bot_config.description» کرش می‌کرد. ستون‌های جاافتاده:
bot_config.description، download_jobs.(message_id, status_message_id,
file_type, title, artist, album, duration, thumbnail_url, telegram_file_id,
started_at)، file_cache.(title, artist, album, duration)،
users.(ban_reason, is_admin, updated_at).

روی PostgreSQL هم enum «downloadstatus» تو 001 با مقادیر حروف‌کوچیک و بدون
DETECTING ساخته شده بود، درحالی‌که SQLAlchemy اسم عضوها (PENDING, ...) رو
ذخیره می‌کنه - هر insert شکست می‌خورد. این‌جا برچسب‌های لازم اضافه می‌شن.

این migration idempotent هست: فقط چیزی که *نیست* رو اضافه می‌کنه، پس روی
دیتابیس‌هایی که قبلاً با create_all ساخته شدن هم بی‌خطره.

تغییرات بعدیِ مدل‌ها باید migration جدید خودشون رو داشته باشن (این فایل
عمداً فقط ستون‌هایی که همین الان تو مدل‌ها هست رو هم‌گام می‌کنه).

Revision ID: 009
Revises: 008
Create Date: 2026-12-04 00:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "009"
down_revision: Union[str, None] = "008"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _ensure_pg_enum(bind, enum_type: sa.Enum) -> None:
    """نوع enum رو (اگه نیست) می‌سازه و برچسب‌های جاافتاده رو اضافه می‌کنه."""
    enum_type.create(bind, checkfirst=True)
    existing = {
        row[0]
        for row in bind.execute(
            sa.text(
                "SELECT e.enumlabel FROM pg_enum e JOIN pg_type t ON t.oid = e.enumtypid "
                "WHERE t.typname = :name"
            ),
            {"name": enum_type.name},
        )
    }
    missing = [label for label in enum_type.enums if label not in existing]
    if missing:
        # ADD VALUE قبل از PG12 داخل تراکنش مجاز نیست و تو همون تراکنش هم قابل
        # استفاده نیست - تو یه بلاک autocommit جدا اجرا می‌شه
        with op.get_context().autocommit_block():
            for label in missing:
                op.execute(sa.text(f"ALTER TYPE {enum_type.name} ADD VALUE IF NOT EXISTS '{label}'"))


def _column_for_add(col: sa.Column, is_pg: bool) -> sa.Column:
    """کپیِ ستون مدل برای add_column: همیشه nullable (ردیف‌های قبلی مقدار
    ندارن) و server_default فقط اگه خودِ مدل داشته باشه."""
    col_type = col.type
    if is_pg and isinstance(col_type, sa.Enum):
        from sqlalchemy.dialects.postgresql import ENUM

        # نوع رو بالاتر (_ensure_pg_enum) ساختیم؛ add_column نباید دوباره CREATE TYPE بزنه
        col_type = ENUM(*col_type.enums, name=col_type.name, create_type=False)
    return sa.Column(
        col.name,
        col_type,
        nullable=True,
        server_default=col.server_default.arg if col.server_default is not None else None,
    )


def upgrade() -> None:
    from db.models import Base

    bind = op.get_bind()
    is_pg = bind.dialect.name == "postgresql"
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())

    if is_pg:
        for table in Base.metadata.sorted_tables:
            for col in table.columns:
                if isinstance(col.type, sa.Enum) and col.type.name:
                    _ensure_pg_enum(bind, col.type)

    for table in Base.metadata.sorted_tables:
        if table.name not in existing_tables:
            table.create(bind, checkfirst=True)
            continue

        existing_cols = {c["name"] for c in inspector.get_columns(table.name)}
        missing = [c for c in table.columns if c.name not in existing_cols]
        if missing:
            with op.batch_alter_table(table.name) as batch:
                for col in missing:
                    batch.add_column(_column_for_add(col, is_pg))

        existing_indexes = {ix["name"] for ix in inspector.get_indexes(table.name)}
        for index in table.indexes:
            if index.name in existing_indexes:
                continue
            if index.unique:
                # یونیک‌ها رو فقط وقتی می‌سازیم که داده‌ی تکراری مانعش نشه؛
                # ستون‌های یونیکِ اصلی از قبل UniqueConstraint دارن (001)
                continue
            op.create_index(index.name, table.name, [c.name for c in index.columns])


def downgrade() -> None:
    # ستون‌ها مال مدل‌های فعلی‌ان؛ حذف‌شون بات رو خراب می‌کنه - عمداً no-op
    pass
