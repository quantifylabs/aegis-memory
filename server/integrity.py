"""
HMAC-SHA256 Memory Integrity

Signs memory content at storage time and verifies on retrieval/audit.
Provides tamper detection for stored memories.

Two hash formats coexist:

- **v1** (bare hex digest): ``HMAC(project_id : agent_id : content)``. Un-delimited
  concatenation over three fields, content last. Still produced for Context Hub rows
  (prompts/skills/subagents) and still verified for any legacy row.
- **v2** (``"v2:"`` prefix): ``HMAC(domain \\x1f project_id \\x1f agent_id \\x1f scope
  \\x1f trust_level \\x1f content)``. Delimited with the unit separator so no field's
  contents can be crafted to look like the next field's, domain-separated so a memory MAC
  can never be replayed as some other protocol's MAC, and — crucially — it covers ``scope``
  and ``trust_level``. Under v1 a DB-level scope flip (agent-private -> global) or a trust
  relabel verified clean; under v2 it does not. All memory writers produce v2.

``verify_integrity`` dispatches on the stored prefix, so both formats verify correctly during
the migration window; ``scripts/backfill_integrity.py`` upgrades v1/unsigned rows to v2.
"""

from __future__ import annotations

import hashlib
import hmac

V2_PREFIX = "v2:"
_V2_DOMAIN = "aegis-mem-v2"
_SEP = "\x1f"  # ASCII unit separator; cannot appear in normal text fields


def compute_integrity_hash(
    content: str,
    agent_id: str | None,
    project_id: str,
    signing_key: str,
) -> str:
    """
    v1 HMAC-SHA256 over the canonical message ``"{project_id}:{agent_id or ''}:{content}"``.

    Retained for Context Hub rows (prompts/skills/subagents) and for verifying legacy
    memories. New memory writes use :func:`compute_integrity_hash_v2`.
    """
    message = f"{project_id}:{agent_id or ''}:{content}"
    return hmac.new(
        signing_key.encode(), message.encode(), hashlib.sha256
    ).hexdigest()


def compute_integrity_hash_v2(
    *,
    content: str,
    agent_id: str | None,
    project_id: str,
    scope: str | None,
    trust_level: str | None,
    signing_key: str,
) -> str:
    """
    v2 HMAC-SHA256 covering scope and trust_level, returned with the ``"v2:"`` prefix.

    Fields are joined with the unit separator so a variable-length field cannot masquerade
    as the next, and the message opens with a domain constant so the digest cannot be reused
    as a v1 content MAC or (later) a provenance-record MAC.
    """
    message = _SEP.join(
        [_V2_DOMAIN, project_id, agent_id or "", scope or "", trust_level or "", content]
    )
    digest = hmac.new(signing_key.encode(), message.encode(), hashlib.sha256).hexdigest()
    return V2_PREFIX + digest


def sign_memory(memory, signing_key: str) -> str:
    """Compute the v2 integrity hash for a memory-like object.

    Reads ``content``/``agent_id``/``project_id``/``scope``/``trust_level`` off ``memory``.
    Use this from mutators that already hold a ``Memory`` instance (consolidation, update);
    writers that only have loose values call :func:`compute_integrity_hash_v2` directly.
    """
    return compute_integrity_hash_v2(
        content=memory.content,
        agent_id=memory.agent_id,
        project_id=memory.project_id,
        scope=getattr(memory, "scope", None),
        trust_level=getattr(memory, "trust_level", None),
        signing_key=signing_key,
    )


def verify_integrity(
    memory,
    signing_key: str,
) -> bool:
    """
    Verify a stored integrity_hash matches the recomputed hash, dispatching on format.

    Returns False if the memory has been tampered with or has no hash (legacy/unsigned row).
    Uses ``hmac.compare_digest`` for timing-safe comparison.
    """
    stored = memory.integrity_hash
    if not stored:
        return False  # legacy/unsigned row without hash
    if stored.startswith(V2_PREFIX):
        expected = compute_integrity_hash_v2(
            content=memory.content,
            agent_id=memory.agent_id,
            project_id=memory.project_id,
            scope=getattr(memory, "scope", None),
            trust_level=getattr(memory, "trust_level", None),
            signing_key=signing_key,
        )
    else:
        expected = compute_integrity_hash(
            memory.content, memory.agent_id, memory.project_id, signing_key
        )
    return hmac.compare_digest(stored, expected)
