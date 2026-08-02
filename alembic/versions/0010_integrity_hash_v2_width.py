"""Widen memories.integrity_hash for v2 prefixed hashes

v2 integrity hashes are stored as ``"v2:" + <64 hex>`` = 67 chars, which no longer fits the
original ``String(64)`` column. Widen to ``String(80)`` (headroom for a future prefix bump).
Prompts/skills/subagents keep v1 (bare 64-hex) hashes, so their columns are untouched.

Revision ID: 0010_integrity_hash_v2_width
Revises: 0009_memory_depth
Create Date: 2026-08-02
"""
from alembic import op
import sqlalchemy as sa


revision = "0010_integrity_hash_v2_width"
down_revision = "0009_memory_depth"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column(
        "memories",
        "integrity_hash",
        existing_type=sa.String(length=64),
        type_=sa.String(length=80),
        existing_nullable=True,
    )


def downgrade() -> None:
    # Safe only once v2 hashes are removed/re-hashed; kept symmetric for CI round-trip.
    op.alter_column(
        "memories",
        "integrity_hash",
        existing_type=sa.String(length=80),
        type_=sa.String(length=64),
        existing_nullable=True,
    )
