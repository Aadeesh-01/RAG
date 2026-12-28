"""Finished answers about public repositories, kept so repeated questions cost no LLM quota.

  answers    key = a hash of the index, question and options; no question text, no user

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-28
"""

import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "answers",
        sa.Column("key", sa.String(64), primary_key=True),
        sa.Column("repo_id", sa.String(200), nullable=False),
        sa.Column("events", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("last_used_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_answers_repo_id", "answers", ["repo_id"])
    op.create_index("ix_answers_last_used_at", "answers", ["last_used_at"])


def downgrade():
    op.drop_table("answers")
