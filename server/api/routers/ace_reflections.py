"""
ACE Reflections + Playbook Router (~80 lines)

Handles: /memories/ace/reflection, /memories/ace/playbook
"""

import time
from datetime import datetime
from typing import Any

from ace_repository import ACERepository
from api.dependencies.auth import AuthContext, check_rate_limit, get_auth_context
from api.dependencies.database import get_db
from config import get_settings
from content_security import ContentSecurityScanner
from embedding_service import get_embedding_service
from event_repository import EventRepository
from fastapi import APIRouter, Depends, HTTPException
from integrity import compute_integrity_hash_v2
from memory_authz import authorize_write, effective_agent_id, read_scope_restriction
from provenance import ProvenanceInput, compute_policy_version, verdict_to_taint
from models import MemoryEventType, MemoryScope, MemoryType
from observability import OperationNames, record_operation, track_latency
from pydantic import BaseModel, Field
from scope_inference import ScopeInference
from sqlalchemy.ext.asyncio import AsyncSession
from trust_levels import resolve_trust_level

router = APIRouter()

_settings = get_settings()
_scanner = ContentSecurityScanner(_settings)


class ReflectionCreate(BaseModel):
    content: str = Field(..., min_length=1, max_length=100_000)
    agent_id: str = Field(..., min_length=1, max_length=64)
    user_id: str | None = None
    namespace: str = "default"
    source_trajectory_id: str | None = Field(default=None, max_length=64)
    error_pattern: str | None = Field(default=None, max_length=128)
    correct_approach: str | None = Field(default=None, max_length=10_000)
    applicable_contexts: list[str] | None = None
    scope: str | None = None
    metadata: dict[str, Any] | None = None


class ReflectionResponse(BaseModel):
    id: str
    memory_type: str
    scope: str
    effectiveness_score: float


class PlaybookQueryRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=10_000)
    agent_id: str = Field(..., min_length=1, max_length=64)
    namespace: str = "default"
    include_types: list[str] = Field(default=[MemoryType.STRATEGY.value, MemoryType.REFLECTION.value])
    top_k: int = Field(default=20, ge=1, le=100)
    min_effectiveness: float = Field(default=-1.0, ge=-1.0, le=1.0)


class PlaybookEntry(BaseModel):
    id: str
    content: str
    memory_type: str
    effectiveness_score: float
    bullet_helpful: int
    bullet_harmful: int
    error_pattern: str | None
    created_at: datetime


class PlaybookResponse(BaseModel):
    entries: list[PlaybookEntry]
    query_time_ms: float


@router.post("/reflection", response_model=ReflectionResponse)
async def create_reflection(body: ReflectionCreate, project_id: str = Depends(check_rate_limit), auth: AuthContext = Depends(get_auth_context), db: AsyncSession = Depends(get_db)):
    """Create a reflection memory from trajectory analysis.

    Reflections are the ACE loop's experience->procedure channel and default to ``global`` --
    the scope every agent in the project reads. This route therefore goes through the same
    gates as ``/memories/add``: the acting agent comes from the API key, content is screened
    before it persists, and the write is authorized against the resolved scope. It previously
    had none of the three (the sweep tests keyed on ``MemoryRepository`` and this channel
    writes through ``ACERepository``).
    """
    acting_agent_id = effective_agent_id(auth, body.agent_id)

    # Content provenance derives from the principal: ReflectionCreate has no trust_level
    # field, so there is no caller-declared level to cap.
    resolved_trust = resolve_trust_level(None, auth.trust_level, enable_trust_levels=_settings.enable_trust_levels)

    metadata = body.metadata or {}
    if body.correct_approach:
        metadata["correct_approach"] = body.correct_approach
    if body.applicable_contexts:
        metadata["applicable_contexts"] = body.applicable_contexts

    # Screen before anything persists, exactly as the add path does.
    requested_scope = body.scope or MemoryScope.GLOBAL.value
    verdict = await _scanner.scan_async(body.content, metadata, trust_level=resolved_trust, scope=requested_scope)
    if not verdict.allowed:
        await EventRepository.create_event(db, memory_id=None, project_id=project_id, namespace=body.namespace, agent_id=acting_agent_id, event_type=MemoryEventType.SECURITY_REJECTED.value, event_payload={"source": "reflection", "flags": verdict.flags, "detections": [d.detection_type.value for d in verdict.detections]})
        raise HTTPException(status_code=422, detail=f"Content rejected by security policy: {verdict.flags}")
    if verdict.flags:
        await EventRepository.create_event(db, memory_id=None, project_id=project_id, namespace=body.namespace, agent_id=acting_agent_id, event_type=MemoryEventType.SECURITY_FLAGGED.value, event_payload={"source": "reflection", "flags": verdict.flags})
    content_to_store = verdict.content

    resolved_scope = ScopeInference.infer_scope(content=content_to_store, explicit_scope=requested_scope, agent_id=acting_agent_id, metadata=metadata, content_trust_level=resolved_trust)

    authorize_write(auth, agent_id=acting_agent_id, scope=resolved_scope.value, content_trust_level=resolved_trust, enforce_principal_trust=_settings.enable_trust_levels)

    embed_service = get_embedding_service()
    embedding = await embed_service.embed_single(content_to_store, db)

    integrity_hash = None
    if _settings.enable_integrity_check:
        integrity_hash = compute_integrity_hash_v2(content=content_to_store, agent_id=acting_agent_id, project_id=project_id, scope=resolved_scope.value, trust_level=resolved_trust, signing_key=_settings.get_integrity_key())

    taint, policy_verdict = verdict_to_taint(verdict, trust_level=resolved_trust)
    provenance = ProvenanceInput(
        origin_channel="ace_reflection", origin_kind="derived",
        producing_agent_id=acting_agent_id, acting_agent_id=body.agent_id, principal=auth.key_id,
        source_trajectory_id=body.source_trajectory_id,
        taint=taint, policy_verdict=policy_verdict, policy_version=compute_policy_version(_settings),
        admitted_trust_level=resolved_trust, admitted_scope=resolved_scope.value,
        scope_inferred=body.scope is None,
    )
    mem = await ACERepository.create_reflection(db, project_id=project_id, content=content_to_store, embedding=embedding, agent_id=acting_agent_id, user_id=body.user_id, namespace=body.namespace, scope=resolved_scope.value, metadata=metadata, source_trajectory_id=body.source_trajectory_id, error_pattern=body.error_pattern, trust_level=resolved_trust, content_flags=verdict.flags, integrity_hash=integrity_hash, provenance=provenance)
    return ReflectionResponse(id=mem.id, memory_type=mem.memory_type, scope=mem.scope, effectiveness_score=mem.get_effectiveness_score())


@router.post("/playbook", response_model=PlaybookResponse)
async def query_playbook(body: PlaybookQueryRequest, project_id: str = Depends(check_rate_limit), auth: AuthContext = Depends(get_auth_context), db: AsyncSession = Depends(get_db)):
    """Query the playbook for relevant strategies and reflections.

    The scope ACL is only as strong as the identity behind it: resolve the requesting agent
    from the API key, not from the request body -- the same fix W1 applied to the query routes.
    """
    start = time.monotonic()
    acting_agent_id = effective_agent_id(auth, body.agent_id)
    scope_filter = read_scope_restriction(auth, enforce_principal_trust=_settings.enable_trust_levels)
    embed_service = get_embedding_service()
    query_embedding = await embed_service.embed_single(body.query, db)
    results = await ACERepository.query_playbook(db, query_embedding=query_embedding, project_id=project_id, namespace=body.namespace, requesting_agent_id=acting_agent_id, include_types=body.include_types, top_k=body.top_k, min_effectiveness=body.min_effectiveness, scope_filter=scope_filter)
    elapsed_ms = (time.monotonic() - start) * 1000
    await EventRepository.create_event(db, memory_id=None, project_id=project_id, namespace=body.namespace, agent_id=acting_agent_id, event_type=MemoryEventType.QUERIED.value, event_payload={"source": "playbook", "query": body.query, "result_count": len(results)})
    entries = [PlaybookEntry(id=mem.id, content=mem.content, memory_type=mem.memory_type, effectiveness_score=mem.get_effectiveness_score(), bullet_helpful=mem.bullet_helpful, bullet_harmful=mem.bullet_harmful, error_pattern=mem.error_pattern, created_at=mem.created_at) for mem, score in results]
    return PlaybookResponse(entries=entries, query_time_ms=round(elapsed_ms, 2))
