"""Ответ модели, проверка обоснования и время событий.

Добавляющая миграция: существующие строки не изменяются, новые столбцы у них остаются пустыми,
карточки показываются по сохранённому тексту.

- analyses: model_class, model_cause, model_text, model_fact_ids, grounding
- hypotheses: cause, text_source
- facts: event_created_at, event_finished_at, estimate

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-22
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: Union[str, None] = "0002"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("analyses", sa.Column("model_class", sa.String(length=32), nullable=True))
    op.add_column("analyses", sa.Column("model_cause", sa.String(length=64), nullable=True))
    op.add_column("analyses", sa.Column("model_text", sa.Text(), nullable=True))
    op.add_column("analyses", sa.Column("model_fact_ids", sa.JSON(), nullable=True))
    op.add_column("analyses", sa.Column("grounding", sa.JSON(), nullable=True))
    op.add_column("hypotheses", sa.Column("cause", sa.String(length=64), nullable=True))
    op.add_column("hypotheses", sa.Column("text_source", sa.String(length=16), nullable=True))
    op.add_column("facts", sa.Column("event_created_at", sa.DateTime(), nullable=True))
    op.add_column("facts", sa.Column("event_finished_at", sa.DateTime(), nullable=True))
    op.add_column("facts", sa.Column("estimate", sa.Boolean(), nullable=True))


def downgrade() -> None:
    for table, columns in (
        ("facts", ("estimate", "event_finished_at", "event_created_at")),
        ("hypotheses", ("text_source", "cause")),
        ("analyses", ("grounding", "model_fact_ids", "model_text", "model_cause", "model_class")),
    ):
        with op.batch_alter_table(table) as batch:
            for column in columns:
                batch.drop_column(column)
