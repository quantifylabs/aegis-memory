"""
Typed Memory Router (~280 lines)

Cognitive memory types: episodic, semantic, procedural, control.
Handles: /episodic, /semantic, /procedural, /control, /query,
         /episodic/session/{session_id}, /semantic/entity/{entity_id}
"""

import time
from datetime import datetime
from typing import Any

from embedding_service import content_hash, get_embedding_service
from event_repository import EventRepository
from fastapi import APIRouter, Depends, Query
from memory_repository import MemoryRepository
from models import Memory, MemoryEventType, MemoryScope, MemoryType
from pydantic import BaseModel, Field, field_validator
from scope_inference import ScopeInference
from sqlalchemy.ext.asyncio import AsyncSession
from temporal_decay import compute_relevance_score

from api.dependencies.auth import AuthContext, check_rate_limit, get_auth_context
from memory_authz import authorize_write, effective_agent_id
from api.dependencies.database import get_db, get_read_db
from config import get_settings
from content_security import ContentSecurityScanner
from integrity import compute_integrity_hash_v2
from provenance import ProvenanceInput, compute_policy_version, verdict_to_taint
from fastapi import HTTPException
from trust_levels import VALID_TRUST_LEVELS, resolve_trust_level


class _TrustLevelMixin(BaseModel):
    """Shared optional trust_level field for the typed-memory create bodies."""
    trust_level: str | None = None

    @field_validator("trust_level")
    @classmethod
    def _validate_trust_level(cls, v):
        if v is not None and v not in VALID_TRUST_LEVELS:
            raise ValueError(f"trust_level must be one of: {sorted(VALID_TRUST_LEVELS)}")
        return v

router = APIRouter()
_settings = get_settings()
_scanner = ContentSecurityScanner(_settings)


# ---------- Pydantic Models ----------

class EpisodicCreate(_TrustLevelMixin):
    content: str = Field(..., min_length=1, max_length=100_000)
    agent_id: str = Field(..., min_length=1, max_length=64)
    session_id: str = Field(..., min_length=1, max_length=64)
    sequence_number: int | None = Field(default=None, ge=0)
    user_id: str | None = Field(default=None, max_length=64)
    namespace: str = Field(default="default", max_length=64)
    metadata: dict[str, Any] | None = None
    ttl_seconds: int | None = Field(default=None, ge=1, le=31536000)


class SemanticCreate(_TrustLevelMixin):
    content: str = Field(..., min_length=1, max_length=100_000)
    entity_id: str | None = Field(default=None, max_length=128)
    agent_id: str | None = Field(default=None, max_length=64)
    user_id: str | None = Field(default=None, max_length=64)
    namespace: str = Field(default="default", max_length=64)
    metadata: dict[str, Any] | None = None
    ttl_seconds: int | None = Field(default=None, ge=1, le=31536000)


class ProceduralCreate(_TrustLevelMixin):
    content: str = Field(..., min_length=1, max_length=100_000)
    agent_id: str = Field(..., min_length=1, max_length=64)
    trigger_conditions: list[str] | None = None
    steps: list[str] | None = None
    user_id: str | None = Field(default=None, max_length=64)
    namespace: str = Field(default="default", max_length=64)
    metadata: dict[str, Any] | None = None
    ttl_seconds: int | None = Field(default=None, ge=1, le=31536000)


class ControlCreate(_TrustLevelMixin):
    content: str = Field(..., min_length=1, max_length=100_000)
    agent_id: str = Field(..., min_length=1, max_length=64)
    error_pattern: str | None = Field(default=None, max_length=128)
    severity: str | None = Field(default=None, max_length=32)
    source_trajectory_id: str | None = Field(default=None, max_length=64)
    user_id: str | None = Field(default=None, max_length=64)
    namespace: str = Field(default="default", max_length=64)
    metadata: dict[str, Any] | None = None
    ttl_seconds: int | None = Field(default=None, ge=1, le=31536000)


class TypedQuery(BaseModel):
    query: str = Field(..., min_length=1, max_length=10_000)
    memory_types: list[str] = Field(..., min_length=1)
    session_id: str | None = None
    entity_id: str | None = None
    agent_id: str | None = None
    user_id: str | None = None
    namespace: str = "default"
    top_k: int = Field(default=10, ge=1, le=100)
    min_score: float = Field(default=0.0, ge=0.0, le=1.0)
    apply_decay: bool = False


class TypedMemoryOut(BaseModel):
    id: str
    content: str
    memory_type: str
    user_id: str | None
    agent_id: str | None
    namespace: str
    metadata: dict[str, Any]
    created_at: datetime
    scope: str
    shared_with_agents: list[str]
    derived_from_agents: list[str]
    coordination_metadata: dict[str, Any]
    session_id: str | None = None
    entity_id: str | None = None
    sequence_number: int | None = None
    score: float | None = None
    relevance_score: float | None = None
    # Parity with MemoryOut: these were silently missing from the typed response.
    content_flags: list[str] = []
    trust_level: str = "internal"
    integrity_verified: bool | None = None

    class Config:
        from_attributes = True


class TypedAddResult(BaseModel):
    id: str
    memory_type: str
    scope: str
    deduped_from: str | None = None


class TypedQueryResult(BaseModel):
    memories: list[TypedMemoryOut]
    query_time_ms: float


class SessionTimelineResult(BaseModel):
    session_id: str
    memories: list[TypedMemoryOut]
    count: int


class EntityFactsResult(BaseModel):
    entity_id: str
    memories: list[TypedMemoryOut]
    count: int


# ---------- Helpers ----------

def _mem_to_typed_out(mem: Memory, score: float | None = None) -> TypedMemoryOut:
    return TypedMemoryOut(
        id=mem.id,
        content=mem.content,
        memory_type=mem.memory_type,
        user_id=mem.user_id,
        agent_id=mem.agent_id,
        namespace=mem.namespace,
        metadata=mem.metadata_json or {},
        created_at=mem.created_at,
        scope=mem.scope,
        shared_with_agents=mem.shared_with_agents or [],
        derived_from_agents=mem.derived_from_agents or [],
        coordination_metadata=mem.coordination_metadata or {},
        session_id=mem.session_id,
        entity_id=mem.entity_id,
        sequence_number=mem.sequence_number,
        score=score,
        relevance_score=getattr(mem, "_ranking_score", None) if getattr(mem, "_ranking_score", None) is not None else compute_relevance_score(mem),
        content_flags=mem.content_flags or [],
        trust_level=mem.trust_level or "internal",
        integrity_verified=getattr(mem, "integrity_verified", None),
    )


async def _create_typed_memory(
    db: AsyncSession,
    project_id: str,
    *,
    auth: AuthContext,
    content: str,
    memory_type: MemoryType,
    default_scope: MemoryScope,
    agent_id: str | None = None,
    user_id: str | None = None,
    namespace: str = "default",
    metadata: dict | None = None,
    ttl_seconds: int | None = None,
    session_id: str | None = None,
    entity_id: str | None = None,
    sequence_number: int | None = None,
    source_trajectory_id: str | None = None,
    error_pattern: str | None = None,
    trust_level: str = "internal",
) -> TypedAddResult:
    """Shared helper for all typed memory creation endpoints.

    This is the single choke point for typed writes, so authorization happens here rather than
    in each of the four routes. Note ``create_semantic`` passes ``default_scope=GLOBAL``, which
    makes the content-provenance ceiling load-bearing: without it, untrusted content could
    become readable by every agent simply by being filed as a semantic memory.
    """
    embed_service = get_embedding_service()

    # Pin the agent identity to the API key when the key is bound.
    agent_id = effective_agent_id(auth, agent_id)

    authorize_write(
        auth, agent_id=agent_id, scope=default_scope.value,
        content_trust_level=trust_level,
        enforce_principal_trust=_settings.enable_trust_levels,
    )

    # Dedup check
    hash_val = content_hash(content)
    existing = await MemoryRepository.find_duplicates(
        db, content_hash=hash_val, project_id=project_id,
        namespace=namespace, user_id=user_id, agent_id=agent_id,
    )
    if existing:
        return TypedAddResult(
            id=existing.id, memory_type=existing.memory_type,
            scope=existing.scope, deduped_from=existing.id,
        )

    # Content security scan (Stages 1-4). Pass the resolved trust + default scope so
    # un-vouched content can reach Stage 4 when a classifier is configured.
    verdict = await _scanner.scan_async(
        content, metadata, trust_level=trust_level, scope=default_scope.value,
    )
    if not verdict.allowed:
        await EventRepository.create_event(
            db, memory_id=None, project_id=project_id,
            namespace=namespace, agent_id=agent_id,
            event_type=MemoryEventType.SECURITY_REJECTED.value,
            event_payload={"flags": verdict.flags, "detections": [d.detection_type.value for d in verdict.detections]},
        )
        raise HTTPException(status_code=422, detail=f"Content rejected by security policy: {verdict.flags}")
    if verdict.flags:
        await EventRepository.create_event(
            db, memory_id=None, project_id=project_id,
            namespace=namespace, agent_id=agent_id,
            event_type=MemoryEventType.SECURITY_FLAGGED.value,
            event_payload={"flags": verdict.flags},
        )
    content_to_store = verdict.content

    embedding = await embed_service.embed_single(content_to_store, db)
    resolved_scope = ScopeInference.infer_scope(
        content=content_to_store, explicit_scope=default_scope.value,
        agent_id=agent_id, metadata=metadata or {},
    )

    # Compute integrity hash (v2 covers scope + trust_level)
    integrity_hash = None
    if _settings.enable_integrity_check:
        integrity_hash = compute_integrity_hash_v2(
            content=content_to_store, agent_id=agent_id, project_id=project_id,
            scope=resolved_scope.value, trust_level=trust_level,
            signing_key=_settings.get_integrity_key(),
        )

    taint, policy_verdict = verdict_to_taint(verdict, trust_level=trust_level)
    provenance = ProvenanceInput(
        origin_channel="typed_memory", origin_kind="agent",
        producing_agent_id=agent_id, acting_agent_id=agent_id,
        source_trajectory_id=source_trajectory_id,
        taint=taint, policy_verdict=policy_verdict, policy_version=compute_policy_version(_settings),
        admitted_trust_level=trust_level, admitted_scope=resolved_scope.value,
    )
    mem = await MemoryRepository.add(
        db, project_id=project_id, content=content_to_store,
        embedding=embedding, user_id=user_id, agent_id=agent_id,
        namespace=namespace, metadata=metadata, ttl_seconds=ttl_seconds,
        scope=resolved_scope.value, memory_type=memory_type.value,
        session_id=session_id, entity_id=entity_id,
        sequence_number=sequence_number,
        source_trajectory_id=source_trajectory_id,
        error_pattern=error_pattern,
        integrity_hash=integrity_hash,
        content_flags=verdict.flags,
        trust_level=trust_level,
        provenance=provenance,
    )

    await EventRepository.create_event(
        db, memory_id=mem.id, project_id=project_id,
        namespace=mem.namespace, agent_id=mem.agent_id,
        event_type=MemoryEventType.CREATED.value,
        event_payload={"source": f"typed_{memory_type.value}"},
    )

    return TypedAddResult(
        id=mem.id, memory_type=mem.memory_type, scope=mem.scope,
    )


# ---------- Endpoints ----------

@router.post("/episodic", response_model=TypedAddResult)
async def create_episodic(
    body: EpisodicCreate,
    project_id: str = Depends(check_rate_limit),
    auth: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
):
    """Store an episodic memory (time-ordered interaction trace)."""
    return await _create_typed_memory(
        db, project_id,
        auth=auth,
        content=body.content,
        memory_type=MemoryType.EPISODIC,
        default_scope=MemoryScope.AGENT_PRIVATE,
        agent_id=body.agent_id,
        user_id=body.user_id,
        namespace=body.namespace,
        metadata=body.metadata,
        ttl_seconds=body.ttl_seconds,
        session_id=body.session_id,
        sequence_number=body.sequence_number,
        trust_level=resolve_trust_level(
            body.trust_level, auth.trust_level,
            enable_trust_levels=_settings.enable_trust_levels,
        ),
    )


@router.post("/semantic", response_model=TypedAddResult)
async def create_semantic(
    body: SemanticCreate,
    project_id: str = Depends(check_rate_limit),
    auth: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
):
    """Store a semantic memory (fact, preference, knowledge)."""
    return await _create_typed_memory(
        db, project_id,
        auth=auth,
        content=body.content,
        memory_type=MemoryType.SEMANTIC,
        default_scope=MemoryScope.GLOBAL,
        agent_id=body.agent_id,
        user_id=body.user_id,
        namespace=body.namespace,
        metadata=body.metadata,
        ttl_seconds=body.ttl_seconds,
        entity_id=body.entity_id,
        trust_level=resolve_trust_level(
            body.trust_level, auth.trust_level,
            enable_trust_levels=_settings.enable_trust_levels,
        ),
    )


@router.post("/procedural", response_model=TypedAddResult)
async def create_procedural(
    body: ProceduralCreate,
    project_id: str = Depends(check_rate_limit),
    auth: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
):
    """Store a procedural memory (workflow, strategy, reusable pattern)."""
    metadata = body.metadata or {}
    if body.trigger_conditions:
        metadata["trigger_conditions"] = body.trigger_conditions
    if body.steps:
        metadata["steps"] = body.steps

    return await _create_typed_memory(
        db, project_id,
        auth=auth,
        content=body.content,
        memory_type=MemoryType.PROCEDURAL,
        default_scope=MemoryScope.GLOBAL,
        agent_id=body.agent_id,
        user_id=body.user_id,
        namespace=body.namespace,
        metadata=metadata,
        ttl_seconds=body.ttl_seconds,
        trust_level=resolve_trust_level(
            body.trust_level, auth.trust_level,
            enable_trust_levels=_settings.enable_trust_levels,
        ),
    )


@router.post("/control", response_model=TypedAddResult)
async def create_control(
    body: ControlCreate,
    project_id: str = Depends(check_rate_limit),
    auth: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
):
    """Store a control memory (meta-rule, error pattern, constraint)."""
    metadata = body.metadata or {}
    if body.severity:
        metadata["severity"] = body.severity

    return await _create_typed_memory(
        db, project_id,
        auth=auth,
        content=body.content,
        memory_type=MemoryType.CONTROL,
        default_scope=MemoryScope.GLOBAL,
        agent_id=body.agent_id,
        user_id=body.user_id,
        namespace=body.namespace,
        metadata=metadata,
        ttl_seconds=body.ttl_seconds,
        source_trajectory_id=body.source_trajectory_id,
        error_pattern=body.error_pattern,
        trust_level=resolve_trust_level(
            body.trust_level, auth.trust_level,
            enable_trust_levels=_settings.enable_trust_levels,
        ),
    )


@router.post("/query", response_model=TypedQueryResult)
async def typed_query(
    body: TypedQuery,
    project_id: str = Depends(check_rate_limit),
    auth: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
):
    """Type-filtered semantic search across cognitive memory types."""
    start = time.monotonic()
    acting_agent_id = effective_agent_id(auth, body.agent_id)
    embed_service = get_embedding_service()
    query_embedding = await embed_service.embed_single(body.query, db)

    results, _ = await MemoryRepository.semantic_search(
        db,
        query_embedding=query_embedding,
        project_id=project_id,
        namespace=body.namespace,
        user_id=body.user_id,
        agent_id=acting_agent_id,
        requesting_agent_id=acting_agent_id,
        top_k=body.top_k,
        min_score=body.min_score,
        memory_types=body.memory_types,
        apply_decay=body.apply_decay,
    )

    elapsed_ms = (time.monotonic() - start) * 1000
    memories = [_mem_to_typed_out(mem, score) for mem, score in results]
    # Access tracking: best-effort bulk update (does not block response)
    retrieved_ids = [mem.id for mem, _ in results]
    await MemoryRepository.touch_accessed(db, retrieved_ids)
    return TypedQueryResult(memories=memories, query_time_ms=round(elapsed_ms, 2))


@router.get("/episodic/session/{session_id}", response_model=SessionTimelineResult)
async def get_session_timeline(
    session_id: str,
    namespace: str = Query(default="default", max_length=64),
    include_deprecated: bool = Query(default=False),
    limit: int = Query(default=100, ge=1, le=1000),
    project_id: str = Depends(check_rate_limit),
    db: AsyncSession = Depends(get_read_db),
):
    """Get episodic memories for a session as an ordered timeline."""
    memories = await MemoryRepository.get_session_timeline(
        db,
        project_id=project_id,
        session_id=session_id,
        namespace=namespace,
        include_deprecated=include_deprecated,
        limit=limit,
    )
    return SessionTimelineResult(
        session_id=session_id,
        memories=[_mem_to_typed_out(m) for m in memories],
        count=len(memories),
    )


@router.get("/semantic/entity/{entity_id}", response_model=EntityFactsResult)
async def get_entity_facts(
    entity_id: str,
    namespace: str = Query(default="default", max_length=64),
    include_deprecated: bool = Query(default=False),
    limit: int = Query(default=100, ge=1, le=1000),
    project_id: str = Depends(check_rate_limit),
    db: AsyncSession = Depends(get_read_db),
):
    """Get semantic memories (facts) associated with an entity."""
    memories = await MemoryRepository.get_entity_facts(
        db,
        project_id=project_id,
        entity_id=entity_id,
        namespace=namespace,
        include_deprecated=include_deprecated,
        limit=limit,
    )
    return EntityFactsResult(
        entity_id=entity_id,
        memories=[_mem_to_typed_out(m) for m in memories],
        count=len(memories),
    )
