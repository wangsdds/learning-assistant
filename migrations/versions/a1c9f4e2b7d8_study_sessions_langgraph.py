"""add study sessions and workflow events

Revision ID: a1c9f4e2b7d8
Revises: d4f1a9c2e870
Create Date: 2026-11-27
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "a1c9f4e2b7d8"
down_revision: Union[str, Sequence[str], None] = "d4f1a9c2e870"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "study_sessions",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("document_id", sa.Integer(), nullable=False),
        sa.Column("focus", sa.Text(), nullable=True),
        sa.Column(
            "status",
            sa.String(length=24),
            server_default="created",
            nullable=False,
        ),
        sa.Column("step_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column(
            "revision_count",
            sa.Integer(),
            server_default="0",
            nullable=False,
        ),
        sa.Column("draft_json", sa.Text(), nullable=True),
        sa.Column("question_id", sa.Integer(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint(
            "status IN ('created','running','waiting_user','completed','cancelled','failed')",
            name="chk_study_sessions_status",
        ),
        sa.ForeignKeyConstraint(["document_id"], ["documents.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["question_id"], ["question.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["user_id"], ["users.user_id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_study_sessions_document_id"),
        "study_sessions",
        ["document_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_study_sessions_question_id"),
        "study_sessions",
        ["question_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_study_sessions_user_id"),
        "study_sessions",
        ["user_id"],
        unique=False,
    )

    op.create_table(
        "study_session_events",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("session_id", sa.Integer(), nullable=False),
        sa.Column("event_type", sa.String(length=40), nullable=False),
        sa.Column("payload_json", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["session_id"],
            ["study_sessions.id"],
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_study_session_events_session_id"),
        "study_session_events",
        ["session_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        op.f("ix_study_session_events_session_id"),
        table_name="study_session_events",
    )
    op.drop_table("study_session_events")
    op.drop_index(op.f("ix_study_sessions_user_id"), table_name="study_sessions")
    op.drop_index(
        op.f("ix_study_sessions_question_id"),
        table_name="study_sessions",
    )
    op.drop_index(
        op.f("ix_study_sessions_document_id"),
        table_name="study_sessions",
    )
    op.drop_table("study_sessions")
