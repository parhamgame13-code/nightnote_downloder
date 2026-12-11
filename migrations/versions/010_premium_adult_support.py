"""users.is_premium + users.adult_confirmed + جدول support_messages

- is_premium: کاربر پرمیوم سقف دانلود روزانه نداره
- adult_confirmed: تأیید یک‌باره‌ی «۱۸+» قبل از اولین استفاده از بخش بزرگسال
- support_messages: پیام‌های پشتیبانی تا ادمین دیده‌نشده‌ها رو از پنل ببینه

idempotent (مثل 009): روی دیتابیسی که قبلاً با create_all یا با 009 (که از
روی مدل‌های فعلی می‌سازه) این‌ها رو گرفته، کاری نمی‌کنه.

Revision ID: 010
Revises: 009
Create Date: 2026-12-11 00:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "010"
down_revision: Union[str, None] = "009"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "users" in tables:
        cols = {c["name"] for c in inspector.get_columns("users")}
        new_cols = [
            sa.Column(name, sa.Boolean(), nullable=True, server_default=sa.false())
            for name in ("is_premium", "adult_confirmed")
            if name not in cols
        ]
        if new_cols:
            with op.batch_alter_table("users") as batch:
                for col in new_cols:
                    batch.add_column(col)

    if "support_messages" not in tables:
        op.create_table(
            "support_messages",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("user_telegram_id", sa.BigInteger(), nullable=False),
            sa.Column("username", sa.String(255), nullable=True),
            sa.Column("full_name", sa.String(255), nullable=True),
            sa.Column("text", sa.Text(), nullable=False),
            sa.Column("seen", sa.Boolean(), nullable=True, server_default=sa.false()),
            sa.Column("created_at", sa.DateTime(), nullable=True),
        )
        for col in ("id", "user_telegram_id", "seen", "created_at"):
            op.create_index(f"ix_support_messages_{col}", "support_messages", [col])


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "support_messages" in set(inspector.get_table_names()):
        op.drop_table("support_messages")
    cols = {c["name"] for c in inspector.get_columns("users")}
    drop = [c for c in ("is_premium", "adult_confirmed") if c in cols]
    if drop:
        with op.batch_alter_table("users") as batch:
            for name in drop:
                batch.drop_column(name)
