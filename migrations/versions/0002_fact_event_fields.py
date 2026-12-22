"""События GitLab: вид, статус и описание отдельными столбцами facts.

Добавляющая миграция: существующие строки не изменяются, у них новые столбцы остаются пустыми,
а карточка показывает их по сохранённому тексту.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-22
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: Union[str, None] = "0001"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("facts", sa.Column("kind", sa.String(length=64), nullable=True))
    op.add_column("facts", sa.Column("status", sa.String(length=64), nullable=True))
    op.add_column("facts", sa.Column("detail", sa.Text(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("facts") as batch:
        batch.drop_column("kind")
        batch.drop_column("status")
        batch.drop_column("detail")
