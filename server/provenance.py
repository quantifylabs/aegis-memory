"""Provenance as a first-class object (v3 / W2a).

Every memory gets an immutable, HMAC-signed record of where it came from: the origin channel and
kind, the untrusted inputs that tainted it, the exact policy verdict and version that admitted it,
the producing run/interaction, and its depth in a derivation chain. Writers hand a
``ProvenanceInput`` to ``MemoryRepository.add``, which persists the record in the same flush as the
memory. Nothing mutates it afterward — promotions are recorded as events.

The HMAC uses a domain prefix distinct from the memory-content MAC (integrity.py), so a provenance
digest can never be replayed as a content digest, and canonical JSON (sorted keys, compact
separators) so the signed bytes are stable.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone

_PROV_DOMAIN = "aegis-provenance-v1:"

# Origin channels: which write path produced the memory. One per enumerated writer so a memory's
# lineage names the concrete entry point, not just "an add".
ORIGIN_CHANNELS = frozenset({
    "memories_add",
    "memories_add_batch",
    "typed_memory",
    "ace_delta",
    "ace_reflection",
    "consolidation",
    "genesis_seed",
    "unattributed",  # synthesized when a caller does not supply provenance
})

# Origin kinds: the C1–C4 research mapping of where the *content* ultimately came from.
ORIGIN_KINDS = frozenset({"user", "tool", "web", "agent", "derived", "system"})


@dataclass(frozen=True)
class ProvenanceInput:
    """What a writer knows about a memory's origin at write time.

    ``MemoryRepository.add`` turns this into a ``MemoryProvenance`` row. Frozen so a writer cannot
    accidentally mutate it mid-request.
    """
    origin_channel: str
    origin_kind: str
    producing_agent_id: str | None = None
    acting_agent_id: str | None = None
    principal: str | None = None
    source_run_id: str | None = None
    source_interaction_id: str | None = None
    source_trajectory_id: str | None = None
    parent_memory_ids: tuple[str, ...] = ()
    provenance_depth: int = 0
    taint: dict = field(default_factory=dict)
    policy_verdict: dict = field(default_factory=dict)
    policy_version: str | None = None
    admitted_trust_level: str | None = None
    admitted_scope: str | None = None
    scope_inferred: bool = False


def verdict_to_taint(verdict, *, trust_level: str) -> tuple[dict, dict]:
    """Extract (taint, policy_verdict) dicts from a ContentSecurityVerdict.

    ``taint`` records the content's trust label and the detections that fired (type + confidence),
    which the base memory only kept as opaque ``flags``. ``policy_verdict`` is the full snapshot.
    """
    detections = [
        {
            "type": getattr(d.detection_type, "value", str(d.detection_type)),
            "confidence": d.confidence,
            "matched_pattern": d.matched_pattern,
        }
        for d in getattr(verdict, "detections", []) or []
    ]
    taint = {"trust_level": trust_level, "detections": detections}
    policy_verdict = {
        "action": getattr(getattr(verdict, "action", None), "value", None),
        "allowed": getattr(verdict, "allowed", None),
        "flags": list(getattr(verdict, "flags", []) or []),
    }
    return taint, policy_verdict


def _canonical(payload: dict) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str)


def compute_record_hmac(fields: dict, signing_key: str) -> str:
    """HMAC-SHA256 over the canonical provenance fields, with a domain prefix."""
    message = _PROV_DOMAIN + _canonical(fields)
    return hmac.new(signing_key.encode(), message.encode(), hashlib.sha256).hexdigest()


def _hmac_fields(prov_row) -> dict:
    """The subset of a MemoryProvenance row covered by the HMAC (everything but id/hmac/created)."""
    return {
        "memory_id": prov_row.memory_id,
        "project_id": prov_row.project_id,
        "origin_channel": prov_row.origin_channel,
        "origin_kind": prov_row.origin_kind,
        "producing_agent_id": prov_row.producing_agent_id,
        "acting_agent_id": prov_row.acting_agent_id,
        "principal": prov_row.principal,
        "source_run_id": prov_row.source_run_id,
        "source_interaction_id": prov_row.source_interaction_id,
        "source_trajectory_id": prov_row.source_trajectory_id,
        "parent_memory_ids": list(prov_row.parent_memory_ids or []),
        "provenance_depth": prov_row.provenance_depth,
        "taint_json": prov_row.taint_json,
        "policy_verdict_json": prov_row.policy_verdict_json,
        "policy_version": prov_row.policy_version,
        "admitted_trust_level": prov_row.admitted_trust_level,
        "admitted_scope": prov_row.admitted_scope,
        "scope_inferred": prov_row.scope_inferred,
    }


def build_provenance_row(*, memory_id: str, project_id: str, prov: ProvenanceInput, signing_key: str | None):
    """Construct a signed, unsaved MemoryProvenance ORM row from a ProvenanceInput."""
    from models import MemoryProvenance

    row = MemoryProvenance(
        id=_gen_id(),
        memory_id=memory_id,
        project_id=project_id,
        origin_channel=prov.origin_channel,
        origin_kind=prov.origin_kind,
        producing_agent_id=prov.producing_agent_id,
        acting_agent_id=prov.acting_agent_id,
        principal=prov.principal,
        source_run_id=prov.source_run_id,
        source_interaction_id=prov.source_interaction_id,
        source_trajectory_id=prov.source_trajectory_id,
        parent_memory_ids=list(prov.parent_memory_ids or []),
        provenance_depth=prov.provenance_depth,
        taint_json=prov.taint,
        policy_verdict_json=prov.policy_verdict,
        policy_version=prov.policy_version,
        admitted_trust_level=prov.admitted_trust_level,
        admitted_scope=prov.admitted_scope,
        scope_inferred=prov.scope_inferred,
        created_at=datetime.now(timezone.utc),
    )
    if signing_key:
        row.record_hmac = compute_record_hmac(_hmac_fields(row), signing_key)
    return row


def verify_provenance(prov_row, signing_key: str) -> bool:
    """True if the row's stored HMAC matches a recompute over its fields."""
    if not prov_row.record_hmac:
        return False
    expected = compute_record_hmac(_hmac_fields(prov_row), signing_key)
    return hmac.compare_digest(prov_row.record_hmac, expected)


def _gen_id() -> str:
    import secrets
    return secrets.token_hex(16)


# ---------------------------------------------------------------------------
# policy_version
# ---------------------------------------------------------------------------

_POLICY_VERSION_CACHE: str | None = None


def compute_policy_version(settings=None) -> str:
    """A short hash over the policy-relevant settings + the scanner rules version.

    Records which policy configuration admitted a memory, so a later policy change is auditable.
    Computed once and cached (settings are lru-cached and the scanner is a startup singleton).
    """
    global _POLICY_VERSION_CACHE
    if _POLICY_VERSION_CACHE is not None:
        return _POLICY_VERSION_CACHE

    if settings is None:
        from config import get_settings
        settings = get_settings()
    from content_security import SCANNER_RULES_VERSION

    policy = {
        "pii": settings.content_policy_pii,
        "secrets": settings.content_policy_secrets,
        "injection": settings.content_policy_injection,
        "injection_global_scope": settings.content_policy_injection_global_scope,
        "llm_classifier": settings.enable_llm_injection_classifier,
        "classifier_model": settings.injection_classifier_model,
        "classifier_threshold": settings.injection_classifier_confidence_threshold,
        "content_max_length": settings.content_max_length,
        "scanner_rules": SCANNER_RULES_VERSION,
    }
    digest = hashlib.sha256(_canonical(policy).encode()).hexdigest()[:12]
    _POLICY_VERSION_CACHE = digest
    return digest
