"""Tests for signing completeness: the backfill and the consolidation re-sign.

- Backfill (integration, real Postgres): unsigned and legacy-v1 rows are upgraded to v2, the
  run is idempotent, and --project-id scopes it.
- Consolidation re-sign (unit): merging rewrites the keeper's content, so its stored HMAC must
  be recomputed or verify-on-read would flag a legitimate memory as tampered.

Run with: pytest tests/test_integrity_backfill.py -v
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

server_dir = Path(__file__).parent.parent / "server"
scripts_dir = Path(__file__).parent.parent / "scripts"
sys.path.insert(0, str(server_dir))
sys.path.insert(0, str(scripts_dir))

from integrity import (  # noqa: E402
    V2_PREFIX,
    compute_integrity_hash,
    verify_integrity,
)

KEY_ENV = "test-key"  # matches conftest AEGIS_API_KEY -> get_integrity_key() fallback


# ---------------------------------------------------------------------------
# Backfill (integration)
# ---------------------------------------------------------------------------

async def _insert(db, **kw):
    from models import Memory

    m = Memory(
        id=kw["id"],
        project_id=kw.get("project_id", "proj-1"),
        agent_id=kw.get("agent_id", "agent-1"),
        content=kw["content"],
        content_hash="h" + kw["id"],
        embedding=[0.0] * 1536,
        scope=kw.get("scope", "agent-private"),
        trust_level=kw.get("trust_level", "internal"),
        integrity_hash=kw.get("integrity_hash"),
    )
    db.add(m)
    return m


@pytest.mark.asyncio
async def test_backfill_upgrades_unsigned_and_v1_and_is_idempotent(_integration_env):
    from sqlalchemy import select

    import database
    from config import get_settings
    from models import Memory
    import backfill_integrity

    from conftest import _truncate_all  # type: ignore
    await _truncate_all()

    key = get_settings().get_integrity_key()

    # Seed: one unsigned, one legacy-v1, one already-v2.
    async with database.AsyncSessionLocal() as db:
        await _insert(db, id="m_unsigned", content="alpha", integrity_hash=None)
        v1 = compute_integrity_hash("beta", "agent-1", "proj-1", key)
        await _insert(db, id="m_v1", content="beta", integrity_hash=v1)
        # already-v2 via a real repository-style sign
        from integrity import sign_memory
        m3 = await _insert(db, id="m_v2", content="gamma")
        m3.integrity_hash = sign_memory(m3, key)
        await db.commit()

    counts = await backfill_integrity.backfill(dry_run=False, project_id=None, batch_size=100)
    assert counts["signed_unsigned"] == 1
    assert counts["upgraded_v1"] == 1
    assert counts["already_v2"] == 1

    # Every row now verifies as v2.
    async with database.AsyncSessionLocal() as db:
        rows = (await db.execute(select(Memory))).scalars().all()
        assert len(rows) == 3
        for m in rows:
            assert m.integrity_hash.startswith(V2_PREFIX), f"{m.id} not v2"
            assert verify_integrity(m, key) is True

    # Idempotent: a second run signs nothing.
    counts2 = await backfill_integrity.backfill(dry_run=False, project_id=None, batch_size=100)
    assert counts2["signed_unsigned"] == 0
    assert counts2["upgraded_v1"] == 0
    assert counts2["already_v2"] == 3


@pytest.mark.asyncio
async def test_backfill_dry_run_writes_nothing(_integration_env):
    from sqlalchemy import select

    import database
    from models import Memory
    import backfill_integrity

    from conftest import _truncate_all  # type: ignore
    await _truncate_all()

    async with database.AsyncSessionLocal() as db:
        await _insert(db, id="m_unsigned", content="alpha", integrity_hash=None)
        await db.commit()

    counts = await backfill_integrity.backfill(dry_run=True, project_id=None, batch_size=100)
    assert counts["signed_unsigned"] == 1

    async with database.AsyncSessionLocal() as db:
        m = (await db.execute(select(Memory).where(Memory.id == "m_unsigned"))).scalar_one()
        assert m.integrity_hash is None, "dry-run mutated the row"


# ---------------------------------------------------------------------------
# Consolidation re-sign (unit)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_consolidation_resigns_the_keeper(monkeypatch):
    """After a merge the keeper's content changed, so its hash must be recomputed."""
    from config import get_settings
    import consolidation
    from consolidation import SemanticConsolidator
    from integrity import sign_memory
    from models import Memory

    key = get_settings().get_integrity_key()

    keeper = Memory(
        id="keep", project_id="proj-1", agent_id="agent-1",
        content="original keeper", content_hash="h1", embedding=[0.0] * 1536,
        scope="agent-private", trust_level="internal", bullet_helpful=5, bullet_harmful=0,
        namespace="default",
    )
    keeper.integrity_hash = sign_memory(keeper, key)
    loser = Memory(
        id="lose", project_id="proj-1", agent_id="agent-1",
        content="original loser", content_hash="h2", embedding=[0.0] * 1536,
        scope="agent-private", trust_level="internal", bullet_helpful=0, bullet_harmful=0,
        namespace="default",
    )
    loser.integrity_hash = sign_memory(loser, key)

    # keeper has higher effectiveness, so heuristic keeps it and its content is unchanged
    # in the heuristic path -- force an LLM merge so the content actually changes.
    class _LLM:
        async def merge(self, contents):
            return "merged canonical content"

    monkeypatch.setattr(consolidation.EventRepository, "create_event", AsyncMock())
    db = MagicMock()
    db.flush = AsyncMock()

    consolidator = SemanticConsolidator(similarity_threshold=0.9, llm=_LLM())
    plan = await consolidator.consolidate_pair(db, memory_a=keeper, memory_b=loser, dry_run=False)

    assert plan["applied"] is True
    assert keeper.content == "merged canonical content"
    # The stored hash must match the NEW content, not the old one.
    assert verify_integrity(keeper, key) is True
    assert keeper.integrity_hash.startswith(V2_PREFIX)


@pytest.mark.asyncio
async def test_consolidation_refuses_tampered_input(monkeypatch):
    """A tamper-detected input must not be consolidated: re-signing the merge would launder the
    tampering (the merged keeper would then pass verify-on-read)."""
    from config import get_settings
    import consolidation
    from consolidation import SemanticConsolidator
    from integrity import sign_memory
    from models import Memory

    key = get_settings().get_integrity_key()

    good = Memory(
        id="good", project_id="proj-1", agent_id="agent-1",
        content="legit content", content_hash="h1", embedding=[0.0] * 1536,
        scope="agent-private", trust_level="internal", bullet_helpful=5, bullet_harmful=0,
        namespace="default",
    )
    good.integrity_hash = sign_memory(good, key)
    tampered = Memory(
        id="tampered", project_id="proj-1", agent_id="agent-1",
        content="original", content_hash="h2", embedding=[0.0] * 1536,
        scope="agent-private", trust_level="internal", bullet_helpful=0, bullet_harmful=0,
        namespace="default",
    )
    tampered.integrity_hash = sign_memory(tampered, key)
    tampered.content = "TAMPERED after signing"  # stored hash no longer matches

    monkeypatch.setattr(consolidation.EventRepository, "create_event", AsyncMock())
    db = MagicMock()
    db.flush = AsyncMock()

    consolidator = SemanticConsolidator(similarity_threshold=0.9, llm=None)
    plan = await consolidator.consolidate_pair(db, memory_a=good, memory_b=tampered, dry_run=False)

    assert plan["applied"] is False
    assert plan["strategy"] == "skipped_integrity_mismatch"
    assert "tampered" in plan["tampered_memory_ids"]
    # The tampered row is left as-is (not re-signed into looking valid).
    assert verify_integrity(tampered, key) is False
