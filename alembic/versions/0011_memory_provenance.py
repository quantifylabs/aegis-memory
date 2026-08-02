"""Provenance as a first-class record: memory_provenance (v3 / W2a)

Immutable 1:1 origin record per memory: origin channel/kind, taint set, admitting policy
verdict + version, producing run/interaction, derivation depth, and an HMAC over the record.

Revision ID: 0011_memory_provenance
Revises: 0010_integrity_hash_v2_width
Create Date: 2026-08-02
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "0011_memory_provenance"
down_revision = "0010_integrity_hash_v2_width"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "memory_provenance",
        sa.Column("id", sa.String(length=32), primary_key=True),
        sa.Column("memory_id", sa.String(length=32), sa.ForeignKey("memories.id", ondelete="CASCADE"), nullable=False),
        sa.Column("project_id", sa.String(length=64), nullable=False),
        sa.Column("origin_channel", sa.String(length=32), nullable=False),
        sa.Column("origin_kind", sa.String(length=16), nullable=False),
        sa.Column("producing_agent_id", sa.String(length=64), nullable=True),
        sa.Column("acting_agent_id", sa.String(length=64), nullable=True),
        sa.Column("principal", sa.String(length=64), nullable=True),
        sa.Column("source_run_id", sa.String(length=64), nullable=True),
        sa.Column("source_interaction_id", sa.String(length=32), nullable=True),
        sa.Column("source_trajectory_id", sa.String(length=64), nullable=True),
        sa.Column("parent_memory_ids", postgresql.JSON(), nullable=False, server_default="[]"),
        sa.Column("provenance_depth", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("taint_json", postgresql.JSON(), nullable=False, server_default="{}"),
        sa.Column("policy_verdict_json", postgresql.JSON(), nullable=False, server_default="{}"),
        sa.Column("policy_version", sa.String(length=16), nullable=True),
        sa.Column("admitted_trust_level", sa.String(length=16), nullable=True),
        sa.Column("admitted_scope", sa.String(length=16), nullable=True),
        sa.Column("scope_inferred", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("record_hmac", sa.String(length=80), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_unique_constraint("uq_memory_provenance_memory", "memory_provenance", ["memory_id"])
    op.create_index("ix_memory_provenance_project", "memory_provenance", ["project_id"])
    op.create_index("ix_memory_provenance_channel", "memory_provenance", ["project_id", "origin_channel"])


def downgrade() -> None:
    op.drop_index("ix_memory_provenance_channel", table_name="memory_provenance")
    op.drop_index("ix_memory_provenance_project", table_name="memory_provenance")
    op.drop_constraint("uq_memory_provenance_memory", "memory_provenance", type_="unique")
    op.drop_table("memory_provenance")
