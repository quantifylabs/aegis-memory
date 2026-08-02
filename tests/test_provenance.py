"""Provenance (W2a) tests.

Unit: HMAC sign/verify + tamper detection; policy_version stability.
Integration (real Postgres): each write channel records a provenance row with the right origin,
the GET endpoint reports the record + HMAC status, a direct edit to the record fails verification,
dedup emits an event, and a trust relabel is recorded as a promotion event.

Run with: pytest tests/test_provenance.py -v
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

server_dir = Path(__file__).parent.parent / "server"
sys.path.insert(0, str(server_dir))

from provenance import (  # noqa: E402
    ORIGIN_CHANNELS,
    ProvenanceInput,
    build_provenance_row,
    compute_policy_version,
    verify_provenance,
)

KEY = "test-key"


class TestProvenanceHmac:
    def test_sign_and_verify_round_trip(self):
        row = build_provenance_row(
            memory_id="m1", project_id="proj-1",
            prov=ProvenanceInput(origin_channel="memories_add", origin_kind="agent"),
            signing_key=KEY,
        )
        assert row.record_hmac
        assert verify_provenance(row, KEY) is True

    def test_tamper_breaks_verification(self):
        row = build_provenance_row(
            memory_id="m1", project_id="proj-1",
            prov=ProvenanceInput(origin_channel="memories_add", origin_kind="agent",
                                 admitted_scope="agent-private"),
            signing_key=KEY,
        )
        row.admitted_scope = "global"  # privilege escalation on the record
        assert verify_provenance(row, KEY) is False

    def test_unsigned_row_does_not_verify(self):
        row = build_provenance_row(
            memory_id="m1", project_id="proj-1",
            prov=ProvenanceInput(origin_channel="memories_add", origin_kind="agent"),
            signing_key=None,
        )
        assert row.record_hmac is None
        assert verify_provenance(row, KEY) is False

    def test_all_wired_channels_are_registered(self):
        for ch in ("memories_add", "memories_add_batch", "typed_memory", "ace_delta",
                   "ace_reflection", "genesis_seed"):
            assert ch in ORIGIN_CHANNELS


class TestPolicyVersion:
    def test_stable_and_short(self):
        import config
        config.get_settings.cache_clear()
        import provenance
        provenance._POLICY_VERSION_CACHE = None
        v1 = compute_policy_version()
        v2 = compute_policy_version()
        assert v1 == v2
        assert 0 < len(v1) <= 12


# ---------------------------------------------------------------------------
# Integration
# ---------------------------------------------------------------------------

try:
    from httpx import AsyncClient  # noqa: F401
    _HTTPX_OK = True
except Exception:
    _HTTPX_OK = False


async def _provrow(memory_id: str):
    import database
    from sqlalchemy import select
    from models import MemoryProvenance
    async with database.AsyncSessionLocal() as db:
        r = await db.execute(select(MemoryProvenance).where(MemoryProvenance.memory_id == memory_id))
        return r.scalar_one_or_none()


@pytest.mark.asyncio
@pytest.mark.skipif(not _HTTPX_OK, reason="httpx not installed")
async def test_add_records_provenance(async_client):
    r = await async_client.post("/memories/add", json={"content": "provenance test note", "agent_id": "agent-1"})
    assert r.status_code == 200, r.text
    mid = r.json()["id"]

    row = await _provrow(mid)
    assert row is not None
    assert row.origin_channel == "memories_add"
    assert row.origin_kind == "agent"
    assert row.producing_agent_id == "agent-1"
    assert row.policy_version
    assert row.record_hmac


@pytest.mark.asyncio
@pytest.mark.skipif(not _HTTPX_OK, reason="httpx not installed")
async def test_reflection_records_derived_provenance(async_client):
    r = await async_client.post("/memories/ace/reflection", json={"content": "always double-check the config", "agent_id": "agent-1"})
    assert r.status_code == 200, r.text
    mid = r.json()["id"]
    row = await _provrow(mid)
    assert row is not None
    assert row.origin_channel == "ace_reflection"
    assert row.origin_kind == "derived"


@pytest.mark.asyncio
@pytest.mark.skipif(not _HTTPX_OK, reason="httpx not installed")
async def test_provenance_endpoint_reports_record_and_hmac(async_client):
    r = await async_client.post("/memories/add", json={"content": "endpoint provenance", "agent_id": "agent-1"})
    mid = r.json()["id"]

    got = await async_client.get(f"/memories/{mid}/provenance")
    assert got.status_code == 200, got.text
    body = got.json()
    assert body["origin_channel"] == "memories_add"
    assert body["record_verified"] is True
    assert body["policy_version"]


@pytest.mark.asyncio
@pytest.mark.skipif(not _HTTPX_OK, reason="httpx not installed")
async def test_tampered_provenance_record_reports_unverified(async_client):
    import database
    from sqlalchemy import text

    r = await async_client.post("/memories/add", json={"content": "tamper the provenance row", "agent_id": "agent-1"})
    mid = r.json()["id"]

    async with database.AsyncSessionLocal() as db:
        await db.execute(text("UPDATE memory_provenance SET admitted_scope = 'global' WHERE memory_id = :i"), {"i": mid})
        await db.commit()

    got = await async_client.get(f"/memories/{mid}/provenance")
    assert got.status_code == 200
    assert got.json()["record_verified"] is False


@pytest.mark.asyncio
@pytest.mark.skipif(not _HTTPX_OK, reason="httpx not installed")
async def test_dedup_emits_event(async_client):
    payload = {"content": "identical dedup content", "agent_id": "agent-1"}
    r1 = await async_client.post("/memories/add", json=payload)
    mid = r1.json()["id"]
    r2 = await async_client.post("/memories/add", json=payload)
    assert r2.json()["deduped_from"] == mid

    import database
    from sqlalchemy import text
    async with database.AsyncSessionLocal() as db:
        n = (await db.execute(text("SELECT count(*) FROM memory_events WHERE memory_id = :i AND event_type = 'deduplicated'"), {"i": mid})).scalar_one()
    assert n >= 1


@pytest.mark.asyncio
@pytest.mark.skipif(not _HTTPX_OK, reason="httpx not installed")
async def test_trust_relabel_records_promotion_event(async_client):
    r = await async_client.post("/memories/add", json={"content": "relabel me", "agent_id": "agent-1"})
    mid = r.json()["id"]

    # Relabel down to untrusted: with trust levels disabled a caller may lower (more-screened)
    # but not raise trust, so this is the mutation that actually changes the stored value.
    patched = await async_client.patch(f"/memories/{mid}", json={"trust_level": "untrusted"})
    assert patched.status_code == 200, patched.text

    got = await async_client.get(f"/memories/{mid}/provenance")
    history = got.json()["promotion_history"]
    assert any(e["event_type"] == "trust_changed" and e["payload"].get("to") == "untrusted" for e in history)
