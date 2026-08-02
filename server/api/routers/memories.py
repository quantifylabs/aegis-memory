"""
Memory CRUD + Export Router (~250 lines)

Handles: /memories/add, /add_batch, /query, /query_cross_agent, /{id}, /export
"""

import json
import time
from datetime import datetime
from typing import Any

from api.dependencies.auth import AuthContext, check_rate_limit, get_auth_context
from memory_authz import authorize_delete, authorize_read, authorize_write, effective_agent_id, read_scope_restriction
from api.dependencies.database import get_db, get_read_db
from embedding_service import content_hash, get_embedding_service
from event_repository import EventRepository
from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import StreamingResponse
from memory_repository import MemoryRepository
from models import Memory, MemoryEventType, MemoryScope
from observability import OperationNames, record_memory_stored_scope, record_operation, record_query_execution, track_latency
from pydantic import BaseModel, Field, field_validator
from scope_inference import ScopeInference
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from temporal_decay import compute_relevance_score
from config import get_settings
from content_security import ContentSecurityScanner, InjectionClassifier
from integrity import compute_integrity_hash_v2
from provenance import ProvenanceInput, compute_policy_version, verdict_to_taint, verify_provenance
from read_integrity import classify, screen_read
from trust_levels import VALID_TRUST_LEVELS, resolve_trust_level

router = APIRouter()
_settings = get_settings()
_scanner = ContentSecurityScanner(_settings)

if _settings.enable_llm_injection_classifier:
    from aegis_memory.extractors import AnthropicAdapter, OpenAIAdapter
    _cls_api_key = _settings.injection_classifier_api_key or _settings.openai_api_key
    if _settings.injection_classifier_provider == "openai":
        _cls_adapter = OpenAIAdapter(api_key=_cls_api_key, model=_settings.injection_classifier_model, temperature=0)
    else:
        _cls_adapter = AnthropicAdapter(api_key=_cls_api_key, model=_settings.injection_classifier_model, temperature=0)
    _scanner.set_classifier(InjectionClassifier(_cls_adapter, threshold=_settings.injection_classifier_confidence_threshold))


# ---------- Request/Response Models ----------

class MemoryCreate(BaseModel):
    content: str = Field(..., min_length=1, max_length=100_000)
    user_id: str | None = Field(default=None, max_length=64)
    agent_id: str | None = Field(default=None, max_length=64)
    namespace: str = Field(default="default", max_length=64)
    metadata: dict[str, Any] | None = None
    ttl_seconds: int | None = Field(default=None, ge=1, le=31536000)
    scope: str | None = None
    trust_level: str | None = None
    shared_with_agents: list[str] | None = None
    derived_from_agents: list[str] | None = None
    coordination_metadata: dict[str, Any] | None = None

    @field_validator("scope")
    @classmethod
    def validate_scope(cls, v):
        if v is not None:
            valid = [s.value for s in MemoryScope]
            if v not in valid:
                raise ValueError(f"scope must be one of: {valid}")
        return v

    @field_validator("trust_level")
    @classmethod
    def validate_trust_level(cls, v):
        if v is not None and v not in VALID_TRUST_LEVELS:
            raise ValueError(f"trust_level must be one of: {sorted(VALID_TRUST_LEVELS)}")
        return v


class MemoryUpdate(BaseModel):
    """Partial update for an existing memory. All fields optional."""
    content: str | None = Field(default=None, min_length=1, max_length=100_000)
    metadata: dict[str, Any] | None = None
    trust_level: str | None = None

    @field_validator("trust_level")
    @classmethod
    def validate_trust_level(cls, v):
        if v is not None and v not in VALID_TRUST_LEVELS:
            raise ValueError(f"trust_level must be one of: {sorted(VALID_TRUST_LEVELS)}")
        return v


class MemoryCreateBatch(BaseModel):
    items: list[MemoryCreate] = Field(..., min_length=1, max_length=100)


class MemoryQuery(BaseModel):
    query: str = Field(..., min_length=1, max_length=10_000)
    user_id: str | None = None
    agent_id: str | None = None
    task_id: str | None = Field(default=None, max_length=128)
    selected_memory_ids: list[str] | None = None
    scope: str | None = None
    namespace: str = "default"
    top_k: int = Field(default=10, ge=1, le=100)
    min_score: float = Field(default=0.0, ge=0.0, le=1.0)
    memory_types: list[str] | None = None
    apply_decay: bool = False


class MemoryHybridQuery(BaseModel):
    query: str = Field(..., min_length=1, max_length=10_000)
    user_id: str | None = None
    agent_id: str | None = None
    namespace: str = "default"
    top_k: int = Field(default=10, ge=1, le=100)
    candidate_pool: int = Field(default=40, ge=10, le=200)
    apply_decay: bool = False


class CrossAgentQuery(BaseModel):
    query: str = Field(..., min_length=1, max_length=10_000)
    requesting_agent_id: str = Field(..., min_length=1, max_length=64)
    target_agent_ids: list[str] | None = None
    user_id: str | None = None
    task_id: str | None = Field(default=None, max_length=128)
    selected_memory_ids: list[str] | None = None
    scope: str | None = None
    namespace: str = "default"
    top_k: int = Field(default=10, ge=1, le=100)
    min_score: float = Field(default=0.0, ge=0.0, le=1.0)
    apply_decay: bool = False


class MemoryOut(BaseModel):
    id: str
    content: str
    memory_type: str = "standard"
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
    content_flags: list[str] = []
    trust_level: str = "internal"
    # Verify-on-read (W2b): True/False when a mode is active, None when integrity checking is off.
    integrity_verified: bool | None = None

    class Config:
        from_attributes = True


class AddResult(BaseModel):
    id: str
    deduped_from: str | None = None
    inferred_scope: str | None = None


class AddBatchResult(BaseModel):
    results: list[AddResult]
    embeddings_cached: int
    total_time_ms: float


class QueryResult(BaseModel):
    memories: list[MemoryOut]
    query_time_ms: float
    retrieval_event_id: str | None = None


class ExportRequest(BaseModel):
    namespace: str | None = None
    agent_id: str | None = None
    format: str = Field(default="jsonl", pattern="^(jsonl|json)$")
    include_embeddings: bool = False
    limit: int | None = Field(default=None, ge=1, le=100000)


def _mem_to_out(mem: Memory, score: float | None = None) -> MemoryOut:
    return MemoryOut(
        id=mem.id, content=mem.content,
        memory_type=mem.memory_type or "standard",
        user_id=mem.user_id,
        agent_id=mem.agent_id, namespace=mem.namespace,
        metadata=mem.metadata_json or {}, created_at=mem.created_at,
        scope=mem.scope, shared_with_agents=mem.shared_with_agents or [],
        derived_from_agents=mem.derived_from_agents or [],
        coordination_metadata=mem.coordination_metadata or {},
        session_id=mem.session_id,
        entity_id=mem.entity_id,
        sequence_number=mem.sequence_number,
        score=score,
        # When trust-weighted ranking (or decay) reordered the results, that fused score is the
        # value that actually determined order; surface it. Otherwise fall back to the
        # query-independent effectiveness×decay relevance.
        relevance_score=getattr(mem, "_ranking_score", None) if getattr(mem, "_ranking_score", None) is not None else compute_relevance_score(mem),
        content_flags=mem.content_flags or [],
        trust_level=mem.trust_level or "internal",
        integrity_verified=getattr(mem, "integrity_verified", None),
    )


async def _emit(db, *, project_id, namespace, event_type, memory_id=None, agent_id=None, payload=None, task_id=None, selected_memory_ids=None):
    return await EventRepository.create_event(
        db, memory_id=memory_id, project_id=project_id, namespace=namespace,
        agent_id=agent_id, event_type=event_type, event_payload=payload or {},
        task_id=task_id, selected_memory_ids=selected_memory_ids,
    )


# ---------- Endpoints ----------

@router.post("/add", response_model=AddResult)
async def add_memory(body: MemoryCreate, project_id: str = Depends(check_rate_limit), auth: AuthContext = Depends(get_auth_context), db: AsyncSession = Depends(get_db)):
    """Add a single memory with automatic scope inference and deduplication."""
    try:
        with track_latency(OperationNames.MEMORY_ADD):
            # Pin the agent identity to the API key when the key is bound; a request may not
            # claim to be a different agent.
            acting_agent_id = effective_agent_id(auth, body.agent_id)
            embed_service = get_embedding_service()
            hash_val = content_hash(body.content)
            existing = await MemoryRepository.find_duplicates(db, content_hash=hash_val, project_id=project_id, namespace=body.namespace, user_id=body.user_id, agent_id=acting_agent_id)
            if existing:
                # The first write's provenance stands; record the collision so a second,
                # differently-originated write (possibly claiming higher trust) is auditable.
                await _emit(db, project_id=project_id, memory_id=existing.id, namespace=body.namespace, agent_id=acting_agent_id, event_type=MemoryEventType.DEDUPLICATED.value, payload={"existing_memory_id": existing.id, "origin_channel": "memories_add", "producing_agent_id": acting_agent_id, "declared_trust_level": body.trust_level})
                record_operation(OperationNames.MEMORY_ADD, "success")
                return AddResult(id=existing.id, deduped_from=existing.id)

            # Resolve the effective trust level (body -> principal -> conservative default).
            resolved_trust = resolve_trust_level(
                body.trust_level, auth.trust_level,
                enable_trust_levels=_settings.enable_trust_levels,
            )

            # Content security scan (Stages 1-4)
            verdict = await _scanner.scan_async(
                body.content, body.metadata,
                trust_level=resolved_trust,
                scope=body.scope or "agent-private",
            )
            if not verdict.allowed:
                await _emit(db, project_id=project_id, namespace=body.namespace, event_type=MemoryEventType.SECURITY_REJECTED.value, payload={"flags": verdict.flags, "detections": [d.detection_type.value for d in verdict.detections]})
                raise HTTPException(status_code=422, detail=f"Content rejected by security policy: {verdict.flags}")
            if verdict.flags:
                await _emit(db, project_id=project_id, namespace=body.namespace, event_type=MemoryEventType.SECURITY_FLAGGED.value, payload={"flags": verdict.flags})
            content_to_store = verdict.content

            # Memory quota check
            if acting_agent_id and _settings.agent_memory_limit:
                count = await MemoryRepository.count_agent_memories(db, project_id, acting_agent_id)
                if count >= _settings.agent_memory_limit:
                    raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=f"Agent '{acting_agent_id}' has reached memory limit ({_settings.agent_memory_limit}). Deprecate old memories to free quota.")

            embedding = await embed_service.embed_single(content_to_store, db)
            resolved_scope = ScopeInference.infer_scope(content=content_to_store, explicit_scope=body.scope, agent_id=acting_agent_id, metadata=body.metadata or {}, content_trust_level=resolved_trust)

            # Authorize the write: content provenance ceiling (always) + principal trust (gated).
            authorize_write(
                auth, agent_id=acting_agent_id, scope=resolved_scope.value,
                content_trust_level=resolved_trust,
                enforce_principal_trust=_settings.enable_trust_levels,
            )

            # Compute integrity hash (v2 covers scope + trust_level, not just content)
            integrity_hash = None
            if _settings.enable_integrity_check:
                integrity_hash = compute_integrity_hash_v2(content=content_to_store, agent_id=acting_agent_id, project_id=project_id, scope=resolved_scope.value, trust_level=resolved_trust, signing_key=_settings.get_integrity_key())

            taint, policy_verdict = verdict_to_taint(verdict, trust_level=resolved_trust)
            provenance = ProvenanceInput(
                origin_channel="memories_add", origin_kind="agent",
                producing_agent_id=acting_agent_id, acting_agent_id=body.agent_id,
                principal=auth.key_id,
                taint=taint, policy_verdict=policy_verdict,
                policy_version=compute_policy_version(_settings),
                admitted_trust_level=resolved_trust, admitted_scope=resolved_scope.value,
                scope_inferred=body.scope is None,
            )
            mem = await MemoryRepository.add(db, project_id=project_id, content=content_to_store, embedding=embedding, user_id=body.user_id, agent_id=acting_agent_id, namespace=body.namespace, metadata=body.metadata, ttl_seconds=body.ttl_seconds, scope=resolved_scope.value, shared_with_agents=body.shared_with_agents, derived_from_agents=body.derived_from_agents, coordination_metadata=body.coordination_metadata, integrity_hash=integrity_hash, content_flags=verdict.flags, trust_level=resolved_trust, provenance=provenance)
            record_memory_stored_scope(resolved_scope.value)
            await _emit(db, project_id=project_id, memory_id=mem.id, namespace=mem.namespace, agent_id=mem.agent_id, event_type=MemoryEventType.CREATED.value, payload={"source": "add"})
            record_operation(OperationNames.MEMORY_ADD, "success")
            return AddResult(id=mem.id, inferred_scope=resolved_scope.value if body.scope is None else None)
    except HTTPException:
        raise
    except Exception:
        record_operation(OperationNames.MEMORY_ADD, "error")
        raise


@router.post("/add_batch", response_model=AddBatchResult)
async def add_memory_batch(body: MemoryCreateBatch, project_id: str = Depends(check_rate_limit), auth: AuthContext = Depends(get_auth_context), db: AsyncSession = Depends(get_db)):
    """Add multiple memories efficiently with batched embedding."""
    start = time.monotonic()
    embed_service = get_embedding_service()
    texts = [item.content for item in body.items]
    embeddings = await embed_service.embed_batch(texts, db)
    results = []
    to_insert = []
    for i, item in enumerate(body.items):
        # Resolve the effective trust level per item (body -> principal -> default).
        resolved_trust = resolve_trust_level(
            item.trust_level, auth.trust_level,
            enable_trust_levels=_settings.enable_trust_levels,
        )

        # Content security scan (Stages 1-4)
        verdict = await _scanner.scan_async(
            item.content, item.metadata,
            trust_level=resolved_trust,
            scope=item.scope or "agent-private",
        )
        if not verdict.allowed:
            await _emit(db, project_id=project_id, namespace=item.namespace, event_type=MemoryEventType.SECURITY_REJECTED.value, payload={"flags": verdict.flags, "detections": [d.detection_type.value for d in verdict.detections], "source": "add_batch"})
            raise HTTPException(status_code=422, detail=f"Batch item {i} rejected by security policy: {verdict.flags}")
        if verdict.flags:
            await _emit(db, project_id=project_id, namespace=item.namespace, event_type=MemoryEventType.SECURITY_FLAGGED.value, payload={"flags": verdict.flags, "source": "add_batch"})
        content_to_store = verdict.content

        acting_agent_id = effective_agent_id(auth, item.agent_id)
        hash_val = content_hash(content_to_store)
        existing = await MemoryRepository.find_duplicates(db, content_hash=hash_val, project_id=project_id, namespace=item.namespace, user_id=item.user_id, agent_id=acting_agent_id)
        if existing:
            results.append(AddResult(id=existing.id, deduped_from=existing.id))
            continue
        resolved_scope = ScopeInference.infer_scope(content=content_to_store, explicit_scope=item.scope, agent_id=acting_agent_id, metadata=item.metadata or {}, content_trust_level=resolved_trust)
        authorize_write(
            auth, agent_id=acting_agent_id, scope=resolved_scope.value,
            content_trust_level=resolved_trust,
            enforce_principal_trust=_settings.enable_trust_levels,
        )
        # Sign each item: batch inserts were the one write path that never computed a hash,
        # so every batch-added memory was unsigned (and would drop out under verify-on-read).
        batch_integrity_hash = None
        if _settings.enable_integrity_check:
            batch_integrity_hash = compute_integrity_hash_v2(content=content_to_store, agent_id=acting_agent_id, project_id=project_id, scope=resolved_scope.value, trust_level=resolved_trust, signing_key=_settings.get_integrity_key())
        taint, policy_verdict = verdict_to_taint(verdict, trust_level=resolved_trust)
        item_provenance = ProvenanceInput(
            origin_channel="memories_add_batch", origin_kind="agent",
            producing_agent_id=acting_agent_id, acting_agent_id=item.agent_id, principal=auth.key_id,
            taint=taint, policy_verdict=policy_verdict, policy_version=compute_policy_version(_settings),
            admitted_trust_level=resolved_trust, admitted_scope=resolved_scope.value,
            scope_inferred=item.scope is None,
        )
        to_insert.append({"project_id": project_id, "content": content_to_store, "embedding": embeddings[i], "user_id": item.user_id, "agent_id": acting_agent_id, "namespace": item.namespace, "metadata": item.metadata, "ttl_seconds": item.ttl_seconds, "scope": resolved_scope.value, "shared_with_agents": item.shared_with_agents, "derived_from_agents": item.derived_from_agents, "coordination_metadata": item.coordination_metadata, "integrity_hash": batch_integrity_hash, "content_flags": verdict.flags, "trust_level": resolved_trust, "provenance": item_provenance})
        results.append(None)
    if to_insert:
        memories = await MemoryRepository.add_batch(db, to_insert)
        for item in to_insert:
            record_memory_stored_scope(item["scope"])
        for mem in memories:
            await _emit(db, project_id=project_id, memory_id=mem.id, namespace=mem.namespace, agent_id=mem.agent_id, event_type=MemoryEventType.CREATED.value, payload={"source": "add_batch"})
        mem_iter = iter(memories)
        for i in range(len(results)):
            if results[i] is None:
                mem = next(mem_iter)
                results[i] = AddResult(id=mem.id)
    elapsed_ms = (time.monotonic() - start) * 1000
    stats = embed_service.get_stats()
    return AddBatchResult(results=results, embeddings_cached=stats["cache_hits"], total_time_ms=round(elapsed_ms, 2))


@router.post("/query", response_model=QueryResult)
async def query_memories(body: MemoryQuery, project_id: str = Depends(check_rate_limit), auth: AuthContext = Depends(get_auth_context), db: AsyncSession = Depends(get_db)):
    """Semantic search over memories."""
    start = time.monotonic()
    try:
        with track_latency(OperationNames.MEMORY_QUERY):
            # The scope ACL is only as strong as the identity behind it: resolve the requesting
            # agent from the API key, not from the request body.
            acting_agent_id = effective_agent_id(auth, body.agent_id)
            # Search returns rows in bulk and never passes through authorize_read, so the
            # principal-trust ceiling has to be applied as a filter here.
            scope_filter = read_scope_restriction(auth, enforce_principal_trust=_settings.enable_trust_levels) or body.scope
            embed_service = get_embedding_service()
            query_embedding = await embed_service.embed_single(body.query, db)
            results, query_meta = await MemoryRepository.semantic_search(db, query_embedding=query_embedding, project_id=project_id, namespace=body.namespace, user_id=body.user_id, agent_id=acting_agent_id, requesting_agent_id=acting_agent_id, top_k=body.top_k, min_score=body.min_score, requested_scope=scope_filter, memory_types=body.memory_types, apply_decay=body.apply_decay)
        elapsed_ms = (time.monotonic() - start) * 1000
        memories = [_mem_to_out(mem, score) for mem, score in results]
        retrieved_ids = [mem.id for mem, _ in results]
        event = await _emit(db, project_id=project_id, namespace=body.namespace, agent_id=acting_agent_id, event_type=MemoryEventType.QUERIED.value, payload={"query": body.query, "result_count": len(memories), "top_k": body.top_k}, task_id=body.task_id, selected_memory_ids=body.selected_memory_ids or retrieved_ids)
        # Access tracking: best-effort bulk update (does not block response)
        await MemoryRepository.touch_accessed(db, retrieved_ids)
        record_operation(OperationNames.MEMORY_QUERY, "success")
        return QueryResult(memories=memories, query_time_ms=round(elapsed_ms, 2), retrieval_event_id=event.event_id)
    except Exception:
        record_operation(OperationNames.MEMORY_QUERY, "error")
        raise


@router.post("/hybrid_query")
async def hybrid_query(body: MemoryHybridQuery, project_id: str = Depends(check_rate_limit), auth: AuthContext = Depends(get_auth_context), db: AsyncSession = Depends(get_read_db)):
    """Hybrid retrieval: dense + sparse + RRF fusion (Memory Depth v2.4.0)."""
    start = time.monotonic()
    try:
        with track_latency(OperationNames.MEMORY_QUERY):
            acting_agent_id = effective_agent_id(auth, body.agent_id)
            embed_service = get_embedding_service()
            query_embedding = await embed_service.embed_single(body.query, db)
            results, meta = await MemoryRepository.hybrid_search(
                db,
                query=body.query,
                query_embedding=query_embedding,
                project_id=project_id,
                namespace=body.namespace,
                requesting_agent_id=acting_agent_id,
                top_k=body.top_k,
                candidate_pool=body.candidate_pool,
                apply_decay=body.apply_decay,
            )
            # hybrid_search has no requested_scope parameter (it filters in Python against
            # can_access after fusion), so the principal-trust ceiling is applied here for
            # parity with semantic_search. Post-filtering can shrink the page below top_k --
            # acceptable, because the alternative is returning rows this principal may not read.
            scope_filter = read_scope_restriction(auth, enforce_principal_trust=_settings.enable_trust_levels)
            if scope_filter is not None:
                results = [(m, s) for m, s in results if (m.scope or "agent-private") == scope_filter]
        elapsed_ms = (time.monotonic() - start) * 1000
        record_operation(OperationNames.MEMORY_QUERY, "success")
        return {
            "results": [
                {
                    "id": m.id, "content": m.content, "score": s,
                    "memory_type": m.memory_type, "scope": m.scope,
                    "effectiveness": m.get_effectiveness_score(),
                    "agent_id": m.agent_id,
                } for m, s in results
            ],
            "meta": meta,
            "query_time_ms": round(elapsed_ms, 2),
        }
    except Exception:
        record_operation(OperationNames.MEMORY_QUERY, "error")
        raise


@router.post("/query_cross_agent", response_model=QueryResult)
async def query_cross_agent(body: CrossAgentQuery, project_id: str = Depends(check_rate_limit), auth: AuthContext = Depends(get_auth_context), db: AsyncSession = Depends(get_db)):
    """Cross-agent semantic search with scope-aware access control."""
    start = time.monotonic()
    # Cross-agent reads are exactly where a spoofed requester would pay off: the scope ACL
    # decides what agent-shared content is visible based on who is asking.
    acting_agent_id = effective_agent_id(auth, body.requesting_agent_id)
    embed_service = get_embedding_service()
    query_embedding = await embed_service.embed_single(body.query, db)
    scope_filter = read_scope_restriction(auth, enforce_principal_trust=_settings.enable_trust_levels) or body.scope
    results, query_meta = await MemoryRepository.semantic_search(db, query_embedding=query_embedding, project_id=project_id, namespace=body.namespace, user_id=body.user_id, requesting_agent_id=acting_agent_id, target_agent_ids=body.target_agent_ids, top_k=body.top_k, min_score=body.min_score, requested_scope=scope_filter, apply_decay=body.apply_decay)
    elapsed_ms = (time.monotonic() - start) * 1000
    memories = [_mem_to_out(mem, score) for mem, score in results]
    retrieved_ids = [mem.id for mem, _ in results]
    event = await _emit(db, project_id=project_id, namespace=body.namespace, agent_id=acting_agent_id, event_type=MemoryEventType.QUERIED.value, payload={"source": "query_cross_agent", "query": body.query, "result_count": len(memories), "top_k": body.top_k, "target_agent_ids": body.target_agent_ids or []}, task_id=body.task_id, selected_memory_ids=body.selected_memory_ids or retrieved_ids)
    # Access tracking: best-effort bulk update (does not block response)
    await MemoryRepository.touch_accessed(db, retrieved_ids)
    return QueryResult(memories=memories, query_time_ms=round(elapsed_ms, 2), retrieval_event_id=event.event_id)


@router.get("/{memory_id}", response_model=MemoryOut)
async def get_memory(memory_id: str, project_id: str = Depends(check_rate_limit), auth: AuthContext = Depends(get_auth_context), db: AsyncSession = Depends(get_read_db)):
    """Get a single memory by ID."""
    mem = await MemoryRepository.get_by_id(db, memory_id, project_id)
    if not mem:
        raise HTTPException(status_code=404, detail=f"Memory not found: {memory_id}")
    # Project scoping alone is not the agent boundary — a bound key may only read what its
    # scope allows.
    authorize_read(auth, mem, enforce_principal_trust=_settings.enable_trust_levels)
    # Verify-on-read (W2b). Screened at the route, not in get_by_id, because get_by_id also
    # serves mutation and /security/verify, which must still fetch a tampered row. In drop mode
    # a tampered memory reads as not-found (and emits an event); in warn mode it is annotated.
    kept = await screen_read([mem], source="get_memory")
    if not kept:
        raise HTTPException(status_code=404, detail=f"Memory not found: {memory_id}")
    return _mem_to_out(kept[0])


@router.get("/{memory_id}/provenance")
async def get_memory_provenance(memory_id: str, project_id: str = Depends(check_rate_limit), auth: AuthContext = Depends(get_auth_context), db: AsyncSession = Depends(get_read_db)):
    """Return a memory's immutable provenance record, its HMAC verification status, and its
    promotion history (scope/trust changes) from the event log."""
    mem = await MemoryRepository.get_by_id(db, memory_id, project_id)
    if not mem:
        raise HTTPException(status_code=404, detail=f"Memory not found: {memory_id}")
    authorize_read(auth, mem, enforce_principal_trust=_settings.enable_trust_levels)
    prov = await MemoryRepository.get_provenance(db, memory_id, project_id)
    if not prov:
        raise HTTPException(status_code=404, detail="No provenance record for this memory")
    hmac_ok = verify_provenance(prov, _settings.get_integrity_key())
    promotion_events = await EventRepository.get_memory_timeline(
        db, project_id=project_id, memory_id=memory_id,
        event_types=[MemoryEventType.SCOPE_CHANGED.value, MemoryEventType.TRUST_CHANGED.value, MemoryEventType.PROMOTED.value],
    )
    promotions = [
        {"event_type": e.event_type, "payload": e.event_payload, "created_at": e.created_at.isoformat() if e.created_at else None}
        for e in promotion_events
    ]
    return {
        "memory_id": prov.memory_id,
        "origin_channel": prov.origin_channel,
        "origin_kind": prov.origin_kind,
        "producing_agent_id": prov.producing_agent_id,
        "acting_agent_id": prov.acting_agent_id,
        "principal": prov.principal,
        "source_run_id": prov.source_run_id,
        "source_interaction_id": prov.source_interaction_id,
        "source_trajectory_id": prov.source_trajectory_id,
        "parent_memory_ids": prov.parent_memory_ids or [],
        "provenance_depth": prov.provenance_depth,
        "taint": prov.taint_json,
        "policy_verdict": prov.policy_verdict_json,
        "policy_version": prov.policy_version,
        "admitted_trust_level": prov.admitted_trust_level,
        "admitted_scope": prov.admitted_scope,
        "scope_inferred": prov.scope_inferred,
        "record_verified": hmac_ok,
        "created_at": prov.created_at.isoformat() if prov.created_at else None,
        "promotion_history": promotions,
    }


@router.delete("/{memory_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_memory(memory_id: str, project_id: str = Depends(check_rate_limit), auth: AuthContext = Depends(get_auth_context), db: AsyncSession = Depends(get_db)):
    """Delete a memory by ID."""
    mem = await MemoryRepository.get_by_id(db, memory_id, project_id)
    if not mem:
        raise HTTPException(status_code=404, detail=f"Memory not found: {memory_id}")
    authorize_delete(auth, mem, enforce_principal_trust=_settings.enable_trust_levels)
    deleted = await MemoryRepository.delete(db, memory_id, project_id)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Memory not found: {memory_id}")
    await _emit(db, project_id=project_id, memory_id=memory_id, namespace=mem.namespace or "default", event_type=MemoryEventType.DELETED.value, payload={"deleted_by": "api_caller"})


@router.patch("/{memory_id}", response_model=MemoryOut)
async def update_memory(memory_id: str, body: MemoryUpdate, project_id: str = Depends(check_rate_limit), auth: AuthContext = Depends(get_auth_context), db: AsyncSession = Depends(get_db)):
    """
    Partially update a memory (content / metadata / trust_level).

    When content changes it is re-scanned by the content-security pipeline, its
    embedding is recomputed, and (if enabled) its integrity hash is recomputed.
    Project scoping is preserved — a memory in another project is never touched.
    """
    try:
        with track_latency(OperationNames.MEMORY_UPDATE):
            mem = await MemoryRepository.get_by_id(db, memory_id, project_id)
            if not mem:
                raise HTTPException(status_code=404, detail=f"Memory not found: {memory_id}")

            # Mutating someone else's memory is the write-side equivalent of reading it.
            authorize_delete(auth, mem, enforce_principal_trust=_settings.enable_trust_levels)

            changed: list[str] = []
            update_kwargs: dict[str, Any] = {}

            # Metadata merge (shallow) — applied to both storage and the re-scan context.
            merged_metadata = dict(mem.metadata_json or {})
            if body.metadata is not None:
                merged_metadata.update(body.metadata)
                update_kwargs["metadata"] = merged_metadata
                changed.append("metadata")

            # Caller-derived trust, exactly like the add path: a declared level is
            # capped by the authenticated principal, falling back to the principal.
            # The stored trust_level is only rewritten when explicitly requested.
            caller_trust = resolve_trust_level(
                body.trust_level, auth.trust_level,
                enable_trust_levels=_settings.enable_trust_levels,
            )
            if body.trust_level is not None:
                # Relabelling provenance must respect the same ceiling as a fresh write:
                # a memory cannot stay globally readable while being marked untrusted.
                authorize_write(
                    auth, agent_id=mem.agent_id, scope=mem.scope or "agent-private",
                    content_trust_level=caller_trust,
                    enforce_principal_trust=_settings.enable_trust_levels,
                )
                update_kwargs["trust_level"] = caller_trust
                changed.append("trust_level")
                # Promotion history lives in the event log, not by mutating the immutable
                # provenance record. Record the old value, which UPDATED.changed drops.
                if caller_trust != (mem.trust_level or "internal"):
                    await _emit(db, project_id=project_id, memory_id=memory_id, namespace=mem.namespace, agent_id=mem.agent_id, event_type=MemoryEventType.TRUST_CHANGED.value, payload={"from": mem.trust_level, "to": caller_trust})

            # Scan patched content at the *more-screened* (lower-rank) of the caller's
            # trust and the stored memory's trust, so a low-trust caller can never get
            # a high-trust memory's more-lenient screening. resolve_trust_level caps its
            # first arg by the second, which is exactly min(stored, caller) here.
            scan_trust = resolve_trust_level(
                mem.trust_level or "internal", caller_trust,
                enable_trust_levels=_settings.enable_trust_levels,
            )

            # Re-scan whenever content OR metadata changes: this validates the merged
            # metadata (depth/keys/value-length) even on metadata-only patches, mirroring
            # the single content+metadata scan the add path performs.
            content_changed = body.content is not None and body.content != mem.content

            # Replacing the content of an existing memory is a write of new content into that
            # memory's existing scope, so it needs the same provenance ceiling as a fresh write.
            # Gating this on `body.trust_level is not None` (as the relabel branch above does)
            # left a hole: PATCH the content of a global memory without naming a trust_level and
            # the new, unvouched content lands in global scope under the old trust label --
            # exactly the untrusted-reaches-global promotion the add path refuses.
            #
            # scan_trust, not caller_trust: it is min(stored, caller), the same level the
            # scanner screens at just below, so the authorization and the screening agree.
            if content_changed and body.trust_level is None:
                authorize_write(
                    auth, agent_id=mem.agent_id, scope=mem.scope or "agent-private",
                    content_trust_level=scan_trust,
                    enforce_principal_trust=_settings.enable_trust_levels,
                )

            if content_changed or body.metadata is not None:
                effective_content = body.content if content_changed else mem.content
                verdict = await _scanner.scan_async(
                    effective_content, merged_metadata,
                    trust_level=scan_trust,
                    scope=mem.scope or "agent-private",
                )
                if not verdict.allowed:
                    await _emit(db, project_id=project_id, memory_id=memory_id, namespace=mem.namespace, agent_id=mem.agent_id, event_type=MemoryEventType.SECURITY_REJECTED.value, payload={"flags": verdict.flags, "detections": [d.detection_type.value for d in verdict.detections], "source": "update"})
                    raise HTTPException(status_code=422, detail=f"Content rejected by security policy: {verdict.flags}")
                if verdict.flags:
                    await _emit(db, project_id=project_id, memory_id=memory_id, namespace=mem.namespace, agent_id=mem.agent_id, event_type=MemoryEventType.SECURITY_FLAGGED.value, payload={"flags": verdict.flags, "source": "update"})

                # Content-specific side effects only when the content actually changed.
                if content_changed:
                    content_to_store = verdict.content
                    embed_service = get_embedding_service()
                    update_kwargs["content"] = content_to_store
                    update_kwargs["embedding"] = await embed_service.embed_single(content_to_store, db)
                    update_kwargs["content_flags"] = verdict.flags
                    changed.append("content")

            # Re-sign whenever any HMAC-covered field changed. v2 covers content AND
            # trust_level, so a trust relabel invalidates the old hash exactly as a content
            # edit does -- recompute from the resulting state (scope is not patchable, so it
            # is unchanged; agent_id likewise).
            if _settings.enable_integrity_check and ("content" in update_kwargs or "trust_level" in update_kwargs):
                update_kwargs["integrity_hash"] = compute_integrity_hash_v2(
                    content=update_kwargs.get("content", mem.content),
                    agent_id=mem.agent_id,
                    project_id=project_id,
                    scope=mem.scope or "agent-private",
                    trust_level=update_kwargs.get("trust_level", mem.trust_level),
                    signing_key=_settings.get_integrity_key(),
                )

            if not update_kwargs:
                # Nothing to change — return current state unmodified.
                return _mem_to_out(mem)

            mem = await MemoryRepository.update(db, mem, **update_kwargs)
            await _emit(db, project_id=project_id, memory_id=mem.id, namespace=mem.namespace, agent_id=mem.agent_id, event_type=MemoryEventType.UPDATED.value, payload={"changed": changed, "source": "update"})
            record_operation(OperationNames.MEMORY_UPDATE, "success")
            return _mem_to_out(mem)
    except HTTPException:
        raise
    except Exception:
        record_operation(OperationNames.MEMORY_UPDATE, "error")
        raise


@router.post("/export")
async def export_memories(body: ExportRequest, project_id: str = Depends(check_rate_limit), db: AsyncSession = Depends(get_read_db)):
    """Export memories for backup or migration."""
    conditions = [Memory.project_id == project_id]
    if body.namespace:
        conditions.append(Memory.namespace == body.namespace)
    if body.agent_id:
        conditions.append(Memory.agent_id == body.agent_id)
    base_stmt = select(Memory).where(and_(*conditions)).order_by(Memory.created_at, Memory.id)
    namespaces, agents = set(), set()
    _integrity_key = _settings.get_integrity_key()

    def serialize(mem):
        namespaces.add(mem.namespace)
        if mem.agent_id:
            agents.add(mem.agent_id)
        # Export is an audit/backup tool, so it annotates integrity status rather than dropping:
        # an operator taking a backup should see which rows are tampered/unsigned, not have them
        # silently vanish from the archive.
        data = {"id": mem.id, "content": mem.content, "user_id": mem.user_id, "agent_id": mem.agent_id, "namespace": mem.namespace, "scope": mem.scope, "metadata": mem.metadata_json or {}, "memory_type": mem.memory_type, "created_at": mem.created_at.isoformat(), "updated_at": mem.updated_at.isoformat() if mem.updated_at else None, "bullet_helpful": mem.bullet_helpful, "bullet_harmful": mem.bullet_harmful, "trust_level": mem.trust_level, "content_flags": mem.content_flags or [], "integrity_hash": mem.integrity_hash, "integrity_status": classify(mem, _integrity_key)}
        if body.include_embeddings:
            data["embedding"] = list(mem.embedding) if mem.embedding else None
        return data

    async def iter_memories():
        fetched, cursor_created_at, cursor_id = 0, None, None
        while True:
            remaining = None if body.limit is None else body.limit - fetched
            if remaining is not None and remaining <= 0:
                break
            stmt = base_stmt
            if cursor_created_at is not None and cursor_id is not None:
                stmt = stmt.where(or_(Memory.created_at > cursor_created_at, and_(Memory.created_at == cursor_created_at, Memory.id > cursor_id)))
            batch_limit = 1000 if remaining is None else min(1000, remaining)
            stmt = stmt.limit(batch_limit)
            result = await db.execute(stmt)
            batch = result.scalars().all()
            if not batch:
                break
            for mem in batch:
                yield mem
            fetched += len(batch)
            cursor_created_at, cursor_id = batch[-1].created_at, batch[-1].id
            if len(batch) < batch_limit:
                break

    if body.format == "jsonl":
        total = (await db.execute(select(func.count()).where(and_(*conditions)))).scalar_one()
        if body.limit:
            total = min(total, body.limit)

        async def generate():
            async for mem in iter_memories():
                yield json.dumps(serialize(mem)) + "\n"

        return StreamingResponse(generate(), media_type="application/x-ndjson", headers={"Content-Disposition": f"attachment; filename=aegis_export_{project_id}.jsonl", "X-Export-Total": str(total)})
    else:
        exported = [serialize(mem) async for mem in iter_memories()]
        return {"memories": exported, "stats": {"total_exported": len(exported), "format": body.format, "namespaces": list(namespaces), "agents": list(agents)}}
