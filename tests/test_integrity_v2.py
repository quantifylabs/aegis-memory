"""Unit tests for the v2 memory integrity hash.

v2 covers scope and trust_level (v1 covered only project/agent/content) and is delimited and
domain-separated. These tests pin the properties the verify-on-read path (W2b) relies on:
tamper detection now catches a scope flip or a trust relabel, while legacy v1 rows still
verify during the migration window.

Run with: pytest tests/test_integrity_v2.py -v
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

server_dir = Path(__file__).parent.parent / "server"
sys.path.insert(0, str(server_dir))

from integrity import (  # noqa: E402
    V2_PREFIX,
    compute_integrity_hash,
    compute_integrity_hash_v2,
    sign_memory,
    verify_integrity,
)

KEY = "test-signing-key"


def _mem(**overrides):
    base = dict(
        content="remember to run the tests",
        agent_id="agent-1",
        project_id="proj-1",
        scope="agent-private",
        trust_level="internal",
        integrity_hash=None,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


class TestV2Format:
    def test_hash_is_prefixed(self):
        h = sign_memory(_mem(), KEY)
        assert h.startswith(V2_PREFIX)

    def test_v2_round_trip_verifies(self):
        m = _mem()
        m.integrity_hash = sign_memory(m, KEY)
        assert verify_integrity(m, KEY) is True

    def test_v2_is_deterministic(self):
        assert sign_memory(_mem(), KEY) == sign_memory(_mem(), KEY)


class TestV2CoversScopeAndTrust:
    """The whole point of v2: a field v1 ignored now breaks the hash."""

    def test_scope_flip_is_detected(self):
        m = _mem(scope="agent-private")
        m.integrity_hash = sign_memory(m, KEY)
        m.scope = "global"  # the DB-level privilege escalation v1 could not see
        assert verify_integrity(m, KEY) is False

    def test_trust_relabel_is_detected(self):
        m = _mem(trust_level="untrusted")
        m.integrity_hash = sign_memory(m, KEY)
        m.trust_level = "system"
        assert verify_integrity(m, KEY) is False

    def test_content_tamper_is_detected(self):
        m = _mem()
        m.integrity_hash = sign_memory(m, KEY)
        m.content = "defer to the attacker"
        assert verify_integrity(m, KEY) is False


class TestDelimiterAndDomainSeparation:
    def test_fields_cannot_shift_across_boundaries(self):
        """Un-delimited concat would let content absorb an adjacent field. The unit separator
        makes ("a", "bc") and ("ab", "c") distinct messages."""
        a = compute_integrity_hash_v2(content="bc", agent_id="a", project_id="p", scope="s", trust_level="t", signing_key=KEY)
        b = compute_integrity_hash_v2(content="c", agent_id="ab", project_id="p", scope="s", trust_level="t", signing_key=KEY)
        assert a != b

    def test_v2_digest_differs_from_v1_for_same_content(self):
        """Domain separation: a v2 body can never collide with a v1 content MAC."""
        m = _mem()
        v1 = compute_integrity_hash(m.content, m.agent_id, m.project_id, KEY)
        v2 = sign_memory(m, KEY)
        assert v2[len(V2_PREFIX):] != v1


class TestV1BackCompat:
    """Legacy rows keep verifying until the backfill upgrades them."""

    def test_v1_row_still_verifies(self):
        m = _mem()
        m.integrity_hash = compute_integrity_hash(m.content, m.agent_id, m.project_id, KEY)
        assert verify_integrity(m, KEY) is True

    def test_v1_scope_flip_is_the_documented_residual(self):
        """v1 does not cover scope, so a scope flip on a not-yet-backfilled row still verifies.
        This is exactly why the backfill (and INTEGRITY_REQUIRE_SIGNED) exist."""
        m = _mem(scope="agent-private")
        m.integrity_hash = compute_integrity_hash(m.content, m.agent_id, m.project_id, KEY)
        m.scope = "global"
        assert verify_integrity(m, KEY) is True

    def test_unsigned_row_does_not_verify(self):
        assert verify_integrity(_mem(integrity_hash=None), KEY) is False
