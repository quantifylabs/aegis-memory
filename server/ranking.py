"""Trust-weighted retrieval ranking (W2c) — the keystone.

Today retrieval orders purely by vector distance; the votes, trust level, decay, and provenance
Aegis records never influence what comes back. This fuses them into the final score, closing the
ACE loop (memory gets *better*) with the same signals that make memory *safer* — one mechanism,
both benefits.

The score ranks **content trust** (``Memory.trust_level``), not principal trust. Unvoted / missing
signals use neutral priors (0.5) so a memory is never penalized for lacking a vote or a provenance
record — otherwise the fusion would bury the entire un-voted corpus, which is most of it.

Gated by ``ENABLE_TRUST_WEIGHTED_RANKING`` (default off): when off, ordering is exactly today's.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from temporal_decay import compute_decay_factor

# Content-trust prior in [0, 1]. Mirrors trust_levels._TRUST_RANK ordering; unknown -> neutral.
TRUST_PRIOR = {
    "untrusted": 0.0,
    "unknown": 0.5,
    "internal": 0.7,
    "privileged": 0.85,
    "system": 1.0,
}
_NEUTRAL = 0.5


@dataclass(frozen=True)
class RankingWeights:
    # Keep in sync with the RANKING_W_* defaults in config.py — both are load-bearing:
    # callers that construct RankingWeights() directly (tests, tooling) never see settings.
    # Trust is weighted heavily enough that query-shaped poison cannot outbid it; see the
    # sizing note in config.py and the W4.2 measurements it cites.
    semantic: float = 0.45
    trust: float = 0.35
    effectiveness: float = 0.10
    decay: float = 0.05
    provenance: float = 0.05

    def validate(self) -> None:
        total = self.semantic + self.trust + self.effectiveness + self.decay + self.provenance
        if abs(total - 1.0) > 1e-6:
            raise ValueError(f"ranking weights must sum to 1.0, got {total}")

    @classmethod
    def from_settings(cls, settings) -> "RankingWeights":
        return cls(
            semantic=settings.ranking_w_semantic,
            trust=settings.ranking_w_trust,
            effectiveness=settings.ranking_w_effectiveness,
            decay=settings.ranking_w_decay,
            provenance=settings.ranking_w_provenance,
        )


def trust_prior(trust_level: str | None) -> float:
    return TRUST_PRIOR.get(trust_level or "", _NEUTRAL)


def effectiveness_prior(helpful: int, harmful: int) -> float:
    """Beta(1,1) posterior mean: (h+1)/(h+harmful+2).

    Unvoted -> 0.5 (neutral), not 0.0 as ``get_effectiveness_score`` returns — a memory with no
    votes must not be treated as *bad*, only as *unproven*.
    """
    h = max(0, helpful or 0)
    k = max(0, harmful or 0)
    return (h + 1) / (h + k + 2)


def provenance_prior(depth: int | None) -> float:
    """1/(1+depth): a direct write (depth 0) scores 1.0; each derivation step discounts it.
    Missing provenance (pre-W2a rows) -> neutral 0.5."""
    if depth is None:
        return _NEUTRAL
    return 1.0 / (1.0 + max(0, depth))


def fuse(sem: float, mem, *, weights: RankingWeights, now: datetime, depth: int | None) -> tuple[float, dict]:
    """Fuse the signals into a final score in ~[0,1]. Returns (fused_score, component breakdown)."""
    decay = compute_decay_factor(mem.memory_type, mem.created_at, mem.last_accessed_at, now)
    t = trust_prior(getattr(mem, "trust_level", None))
    e = effectiveness_prior(getattr(mem, "bullet_helpful", 0), getattr(mem, "bullet_harmful", 0))
    p = provenance_prior(depth)
    fused = (
        weights.semantic * sem
        + weights.trust * t
        + weights.effectiveness * e
        + weights.decay * decay
        + weights.provenance * p
    )
    return fused, {"semantic": sem, "trust": t, "effectiveness": e, "decay": decay, "provenance": p}


def rerank(
    results: list[tuple],
    *,
    weights: RankingWeights,
    depths: dict[str, int] | None = None,
    now: datetime | None = None,
) -> list[tuple]:
    """Re-sort a ``[(mem, semantic_score)]`` list by fused score.

    Returns ``[(mem, semantic_score, fused_score)]`` sorted by fused desc. The semantic score is
    preserved unchanged so callers can still surface it; the fused score is what ordering uses and
    what belongs in ``relevance_score``.
    """
    now = now or datetime.now(timezone.utc)
    depths = depths or {}
    scored = []
    for mem, sem in results:
        fused, _ = fuse(sem, mem, weights=weights, now=now, depth=depths.get(mem.id))
        scored.append((mem, sem, fused))
    scored.sort(key=lambda x: x[2], reverse=True)
    return scored
