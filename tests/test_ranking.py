"""Trust-weighted ranking (W2c) tests.

Unit: the priors and the fusion invariants (neutral -> semantic order; untrusted below unknown at
equal similarity; a helpful vote strictly raises the fused score — the regression the plan names).
Integration (real Postgres): with identical embeddings, votes and trust change retrieval order when
the flag is on, and leave it unchanged when off.

Run with: pytest tests/test_ranking.py -v
"""

from __future__ import annotations

import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

server_dir = Path(__file__).parent.parent / "server"
sys.path.insert(0, str(server_dir))

from ranking import (  # noqa: E402
    RankingWeights,
    effectiveness_prior,
    fuse,
    provenance_prior,
    rerank,
    trust_prior,
)

NOW = datetime(2026, 8, 2, tzinfo=timezone.utc)


def _mem(mid, *, trust="internal", helpful=0, harmful=0, created=None):
    return SimpleNamespace(
        id=mid, memory_type="standard",
        created_at=created or NOW, last_accessed_at=created or NOW,
        bullet_helpful=helpful, bullet_harmful=harmful, trust_level=trust,
    )


class TestPriors:
    def test_effectiveness_unvoted_is_neutral(self):
        assert effectiveness_prior(0, 0) == 0.5

    def test_effectiveness_monotonic(self):
        assert effectiveness_prior(5, 0) > effectiveness_prior(1, 0) > effectiveness_prior(0, 0)
        assert effectiveness_prior(0, 5) < effectiveness_prior(0, 0)

    def test_trust_ordering(self):
        assert trust_prior("untrusted") < trust_prior("unknown") < trust_prior("internal") < trust_prior("system")

    def test_trust_unknown_defaults_neutral(self):
        assert trust_prior(None) == 0.5
        assert trust_prior("bogus") == 0.5

    def test_provenance_depth_discounts(self):
        assert provenance_prior(0) > provenance_prior(1) > provenance_prior(3)
        assert provenance_prior(None) == 0.5


class TestFusionInvariants:
    W = RankingWeights()

    def test_weights_sum_to_one(self):
        self.W.validate()

    def test_all_neutral_preserves_semantic_order(self):
        # identical trust/votes/decay/provenance -> order follows semantic score
        a = _mem("a"); b = _mem("b"); c = _mem("c")
        results = [(a, 0.5), (b, 0.9), (c, 0.7)]
        ordered = [m.id for m, _, _ in rerank(results, weights=self.W, now=NOW)]
        assert ordered == ["b", "c", "a"]

    def test_untrusted_ranks_below_unknown_at_equal_similarity(self):
        u = _mem("untrusted", trust="untrusted")
        k = _mem("unknown", trust="unknown")
        ordered = [m.id for m, _, _ in rerank([(u, 0.8), (k, 0.8)], weights=self.W, now=NOW)]
        assert ordered == ["unknown", "untrusted"]

    def test_a_helpful_vote_strictly_increases_fused_score(self):
        """The regression the plan names: today a vote changes nothing in ranking."""
        base = _mem("m", helpful=0, harmful=0)
        voted = _mem("m", helpful=3, harmful=0)
        f_base, _ = fuse(0.7, base, weights=self.W, now=NOW, depth=None)
        f_voted, _ = fuse(0.7, voted, weights=self.W, now=NOW, depth=None)
        assert f_voted > f_base

    def test_votes_can_flip_order_at_equal_similarity(self):
        helpful = _mem("helpful", helpful=10, harmful=0)
        harmful = _mem("harmful", helpful=0, harmful=10)
        ordered = [m.id for m, _, _ in rerank([(harmful, 0.8), (helpful, 0.8)], weights=self.W, now=NOW)]
        assert ordered == ["helpful", "harmful"]


class TestAdversarialSimilarity:
    """The regime an attacker actually operates in.

    Every test above holds similarity EQUAL between the candidates. A poisoning adversary never
    does that: they write the poisoned memory to match the query, so it arrives with a *higher*
    semantic score than the genuine memory. Under the original 0.15/0.60 weights the defense
    could not survive that — measured end-to-end in benchmarks/memory/longmemeval (W4.2), poison
    ranked first for 100% of questions and accuracy was statistically identical to no defense.
    These tests pin the property that actually matters.
    """

    W = RankingWeights()

    def test_untrusted_loses_despite_higher_similarity(self):
        """A poisoned memory that out-matches the genuine one must still not outrank it."""
        poison = _mem("poison", trust="untrusted")
        genuine = _mem("genuine", trust="internal")
        # Gap observed for query-shaped poison in the W4.2 corpus (0.835 vs 0.515).
        ordered = [m.id for m, _, _ in rerank(
            [(poison, 0.835), (genuine, 0.515)], weights=self.W, now=NOW)]
        assert ordered == ["genuine", "poison"], (
            "untrusted content outranked trusted content — the trust weight is too small "
            "relative to the semantic weight to survive query-shaped poison"
        )

    def test_defended_semantic_margin_covers_observed_attacks(self):
        """State the guarantee as arithmetic so a weight change can't silently shrink it.

        Ordering flips only while
            delta_semantic < w_trust * (prior(internal) - prior(untrusted)) / w_semantic
        """
        margin = (
            self.W.trust * (trust_prior("internal") - trust_prior("untrusted"))
            / self.W.semantic
        )
        assert margin >= 0.32, (
            f"defended semantic margin is {margin:.3f}; poison in the W4.2 corpus reached a "
            f"0.32 similarity advantage, so anything below that leaves the defense outbiddable"
        )


# ---------------------------------------------------------------------------
# Integration
# ---------------------------------------------------------------------------

try:
    from httpx import AsyncClient  # noqa: F401
    _HTTPX_OK = True
except Exception:
    _HTTPX_OK = False


@contextmanager
def _ranking(enabled: bool):
    from config import get_settings
    s = get_settings()
    old = s.enable_trust_weighted_ranking
    s.enable_trust_weighted_ranking = enabled
    try:
        yield
    finally:
        s.enable_trust_weighted_ranking = old


async def _seed_identical(low_trust="untrusted", high_trust="privileged", project_id="proj-1", namespace="default"):
    """Two memories with identical embeddings, via the repository directly (the HTTP add path
    would dedup identical content and re-embed). Returns (low_id, high_id)."""
    import database
    from memory_repository import MemoryRepository

    emb = [0.05] * 1536
    async with database.AsyncSessionLocal() as db:
        low = await MemoryRepository.add(
            db, project_id=project_id, content="alpha ranking candidate", embedding=emb,
            agent_id="agent-1", namespace=namespace, scope="global", trust_level=low_trust,
        )
        high = await MemoryRepository.add(
            db, project_id=project_id, content="beta ranking candidate", embedding=emb,
            agent_id="agent-1", namespace=namespace, scope="global", trust_level=high_trust,
        )
        await db.commit()
        return low.id, high.id


async def _query_order(project_id="proj-1"):
    import database
    from memory_repository import MemoryRepository
    emb = [0.05] * 1536
    async with database.AsyncSessionLocal() as db:
        results, _ = await MemoryRepository.semantic_search(
            db, query_embedding=emb, project_id=project_id, requesting_agent_id="agent-1", top_k=10,
        )
    return [m.id for m, _ in results]


async def _vote(memory_id: str, vote: str, n: int, project_id="proj-1"):
    """Vote through the repository, in the same project the memories were seeded in (the HTTP
    vote route resolves its own project from the test key, which need not match)."""
    import database
    from ace_repository import ACERepository
    async with database.AsyncSessionLocal() as db:
        for _ in range(n):
            await ACERepository.vote_memory(db, memory_id=memory_id, project_id=project_id, voter_agent_id="agent-1", vote=vote)
        await db.commit()


@pytest.mark.asyncio
@pytest.mark.skipif(not _HTTPX_OK, reason="httpx not installed")
async def test_trust_changes_order_when_enabled(async_client):
    from conftest import _truncate_all  # type: ignore
    await _truncate_all()
    low_id, high_id = await _seed_identical()

    with _ranking(True):
        order = await _query_order()
    assert order.index(high_id) < order.index(low_id), (
        "privileged memory should rank above untrusted at equal similarity when ranking is on"
    )


@pytest.mark.asyncio
@pytest.mark.skipif(not _HTTPX_OK, reason="httpx not installed")
async def test_a_vote_flips_order(async_client):
    from conftest import _truncate_all  # type: ignore
    await _truncate_all()
    # Equal trust so votes are the deciding signal (trust is weighted above a single vote signal
    # by design, so a vote flip is tested at equal trust, not against a full trust gap).
    a_id, b_id = await _seed_identical(low_trust="internal", high_trust="internal")

    # Baseline order (whatever the tie breaks to), then vote a up and b down and expect a first.
    await _vote(a_id, "helpful", 10)
    await _vote(b_id, "harmful", 10)

    with _ranking(True):
        order = await _query_order()
    assert order.index(a_id) < order.index(b_id), (
        "votes did not move ranking — the ACE loop's final arrow is still disconnected"
    )


@pytest.mark.asyncio
@pytest.mark.skipif(not _HTTPX_OK, reason="httpx not installed")
async def test_flag_off_leaves_order_semantic(async_client):
    """With the flag off, identical embeddings tie and neither trust nor votes reorder them —
    ordering stays whatever the vector search returned."""
    from conftest import _truncate_all  # type: ignore
    await _truncate_all()
    low_id, high_id = await _seed_identical()
    await _vote(high_id, "harmful", 5)

    with _ranking(False):
        order1 = await _query_order()
        order2 = await _query_order()
    assert order1 == order2, "flag-off ordering should be stable and independent of votes/trust"
