"""Verify-on-read: keep tamper-detected memories out of result sets (W2b, SMSR Component 1).

Signing on write (integrity.py) is only half the control — nothing checked the HMAC on the way
back out, so a row edited directly in the database was returned as if trusted. This module is the
read-side gate: it classifies each retrieved memory and, depending on ``INTEGRITY_READ_MODE``,
drops the tampered ones and records a security event.

Three read modes (``INTEGRITY_READ_MODE``):

- ``off``   — return everything (pre-W2b behavior).
- ``warn``  — annotate ``integrity_verified`` on each row and emit an event for failures, but
              return everything. Use while validating the rollout.
- ``drop``  — exclude a row whose stored hash MISMATCHES the recomputed one, and emit an event.

Unsigned/legacy rows (no hash) are a separate axis: they are dropped only when
``INTEGRITY_REQUIRE_SIGNED`` is on. That makes ``drop`` safe to enable before
``scripts/backfill_integrity.py`` has signed the existing corpus — a mismatch is an active tamper
signal, while an absent hash is merely un-upgraded. The hardened end state is
``drop`` + ``require_signed=true`` once the backfill has run.

Events are emitted on a **dedicated write session**, never the caller's: the query routes that
need this most (``hybrid_query``, ``get_memory``, ``export``) run on ``get_read_db``, which never
commits and may point at a read replica, so an event written on that session would be lost or fail.
Emission is best-effort — a logging failure never blocks a read.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Callable, Literal

from integrity import verify_integrity

logger = logging.getLogger(__name__)

IntegrityStatus = Literal["verified", "unsigned", "mismatched"]


@dataclass
class DropRecord:
    memory_id: str
    project_id: str
    agent_id: str | None
    namespace: str
    reason: str  # "mismatched" | "unsigned"


def _identity(x):
    return x


def classify(memory, signing_key: str) -> IntegrityStatus:
    """Classify a single memory's integrity: verified, unsigned (no hash), or mismatched.

    A memory-like object lacking an ``integrity_hash`` attribute is treated as unsigned.
    """
    if not getattr(memory, "integrity_hash", None):
        return "unsigned"
    return "verified" if verify_integrity(memory, signing_key) else "mismatched"


def apply_read_integrity(
    results: list,
    *,
    signing_key: str,
    mode: str,
    require_signed: bool,
    key_of: Callable = _identity,
) -> tuple[list, list[DropRecord]]:
    """Pure partition of ``results`` into (kept, failures) by integrity status.

    ``results`` is a list of arbitrary elements; ``key_of`` extracts the ``Memory`` from each
    (identity by default; ``lambda t: t[0]`` for ``(mem, score)`` tuples). Kept rows are annotated
    with ``integrity_verified`` (True/False/None) so callers can surface it.

    The second return value is every **failure** worth an audit event — a mismatched row (always),
    or an unsigned row when ``require_signed`` — *independent* of whether it was excluded. In
    ``warn`` mode failures stay in ``kept`` but are still returned here so an event is emitted;
    in ``drop`` mode they are excluded. This is why failures are tracked separately from the
    keep/drop decision. No I/O.
    """
    if mode == "off":
        return results, []

    kept: list = []
    failures: list[DropRecord] = []
    for item in results:
        mem = key_of(item)
        status = classify(mem, signing_key)

        # A "failure" is a mismatch (always) or an unsigned row under require_signed. Unsigned
        # without require_signed is merely unproven, not a failure — no event, still returned.
        is_failure = status == "mismatched" or (status == "unsigned" and require_signed)
        if is_failure:
            failures.append(
                DropRecord(
                    memory_id=mem.id,
                    project_id=mem.project_id,
                    agent_id=mem.agent_id,
                    namespace=getattr(mem, "namespace", "default"),
                    reason=status,
                )
            )

        # Annotate every kept row (transient attribute; not persisted).
        try:
            mem.integrity_verified = status == "verified"
        except (AttributeError, TypeError):
            pass

        # Only drop mode excludes failures; warn keeps them (already annotated + event-logged).
        if is_failure and mode == "drop":
            continue
        kept.append(item)

    return kept, failures


async def emit_integrity_events(dropped: list[DropRecord], *, source: str) -> None:
    """Emit one INTEGRITY_FAILED security event per dropped row, on a dedicated write session.

    Best-effort: never raises into the read path. Uses ``database.AsyncSessionLocal`` directly so
    the event is committed even when the request itself ran on a non-committing read session.
    """
    if not dropped:
        return
    try:
        import database
        from event_repository import EventRepository
        from models import MemoryEventType

        async with database.AsyncSessionLocal() as db:
            for d in dropped:
                await EventRepository.log_security_event(
                    db,
                    project_id=d.project_id,
                    namespace=d.namespace,
                    agent_id=d.agent_id,
                    event_type=MemoryEventType.INTEGRITY_FAILED.value,
                    memory_id=d.memory_id,
                    details={"source": source, "reason": d.reason},
                )
            await db.commit()
    except Exception:  # noqa: BLE001 — observability must never block a read
        logger.warning("failed to emit integrity-drop events (source=%s)", source, exc_info=True)


async def screen_read(results: list, *, source: str, key_of: Callable = _identity) -> list:
    """Read config, partition results by integrity, emit failure events, return the kept list.

    The single entry point retrieval paths call. Reads ``INTEGRITY_READ_MODE`` /
    ``INTEGRITY_REQUIRE_SIGNED`` / the signing key from settings each call (settings are cached).
    Events are emitted for every detected failure — in both warn and drop mode — so warn mode
    still gives operators audit telemetry even though it returns the row.
    """
    from config import get_settings

    settings = get_settings()
    mode = settings.integrity_read_mode
    if mode == "off" or not results:
        return results

    kept, failures = apply_read_integrity(
        results,
        signing_key=settings.get_integrity_key(),
        mode=mode,
        require_signed=settings.integrity_require_signed,
        key_of=key_of,
    )
    if failures:
        await emit_integrity_events(failures, source=source)
    return kept
