"""
Aegis Production Memory Repository

This is where the real scalability magic happens:
- Uses pgvector's native similarity search (HNSW index)
- Pre-filters BEFORE vector search (critical for performance)
- Proper query planning for multi-tenant workloads

ACE Enhancements:
- Memory type filtering
- Deprecated memory exclusion
- Effectiveness score support
"""

import time
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from embedding_service import content_hash
from models import Memory, MemoryScope, MemorySharedAgent, MemoryType
from config import get_settings as _get_settings
from observability import OperationNames, record_operation, record_query_execution, track_latency
from provenance import ProvenanceInput, build_provenance_row
from read_integrity import screen_read
from sqlalchemy import and_, cast, delete, exists, func, not_, or_, select, text, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from temporal_decay import compute_decay_factor, compute_relevance_score, rerank_with_decay


def _persist_provenance(db, mem, provenance) -> None:
    """Write a memory's immutable provenance row. Synthesizes an 'unattributed' record when a
    caller supplies none, so no memory is ever left without an origin record."""
    from config import get_settings

    if provenance is None:
        provenance = ProvenanceInput(origin_channel="unattributed", origin_kind="agent")
        record_operation(OperationNames.MEMORY_ADD, "unattributed_provenance")
    signing_key = get_settings().get_integrity_key()
    row = build_provenance_row(
        memory_id=mem.id, project_id=mem.project_id, prov=provenance, signing_key=signing_key,
    )
    db.add(row)


class MemoryRepository:
    """
    Production memory repository with O(log n) vector search.

    Query Strategy:
    1. Build filter predicates (project_id, namespace, scope, etc.)
    2. Use pgvector's <=> operator with HNSW index
    3. Let PostgreSQL's query planner optimize the join

    The key insight: pgvector can apply filters BEFORE the ANN search
    when using the right query structure.
    """

    @staticmethod
    async def add(
        db: AsyncSession,
        *,
        project_id: str,
        content: str,
        embedding: list[float],
        user_id: str | None = None,
        agent_id: str | None = None,
        namespace: str = "default",
        metadata: dict | None = None,
        ttl_seconds: int | None = None,
        scope: str = MemoryScope.AGENT_PRIVATE.value,
        shared_with_agents: list[str] | None = None,
        derived_from_agents: list[str] | None = None,
        coordination_metadata: dict | None = None,
        memory_type: str = MemoryType.STANDARD.value,  # ACE Enhancement
        source_trajectory_id: str | None = None,  # ACE Enhancement
        error_pattern: str | None = None,  # ACE Enhancement
        session_id: str | None = None,  # Typed Memory
        entity_id: str | None = None,  # Typed Memory
        sequence_number: int | None = None,  # Typed Memory
        integrity_hash: str | None = None,       # Content Security
        content_flags: list[str] | None = None,  # Content Security
        trust_level: str = "internal",           # Content Security
        provenance=None,                          # Provenance (W2a): ProvenanceInput | None
    ) -> Memory:
        """Add a single memory.

        ``provenance`` is the choke point for W2a: when a ProvenanceInput is supplied, an immutable
        HMAC-signed MemoryProvenance row is written in the same flush. When it is omitted (a
        third-party/legacy caller), an "unattributed" record is synthesized and a metric recorded,
        so a memory is never left with no origin record at all.
        """
        memory_id = uuid4().hex

        # Compute expiration time upfront (avoids runtime TTL checks)
        expires_at = None
        if ttl_seconds is not None:
            expires_at = datetime.now(timezone.utc).replace(
                microsecond=0
            ) + timedelta(seconds=ttl_seconds)

        mem = Memory(
            id=memory_id,
            project_id=project_id,
            user_id=user_id,
            agent_id=agent_id,
            namespace=namespace,
            content=content,
            content_hash=content_hash(content),
            embedding=embedding,
            metadata_json=metadata or {},
            expires_at=expires_at,
            scope=scope,
            shared_with_agents=shared_with_agents or [],
            derived_from_agents=derived_from_agents or [],
            coordination_metadata=coordination_metadata or {},
            memory_type=memory_type,
            source_trajectory_id=source_trajectory_id,
            error_pattern=error_pattern,
            session_id=session_id,
            entity_id=entity_id,
            sequence_number=sequence_number,
            integrity_hash=integrity_hash,
            content_flags=content_flags or [],
            trust_level=trust_level,
        )

        try:
            with track_latency(OperationNames.MEMORY_ADD):
                db.add(mem)
                await db.flush()

                # Provenance (W2a): write the immutable origin record in the same flush.
                _persist_provenance(db, mem, provenance)

                # Dual-write: populate join table for ACL
                if shared_with_agents:
                    for agent in shared_with_agents:
                        db.add(MemorySharedAgent(
                            memory_id=memory_id,
                            shared_agent_id=agent,
                            project_id=project_id,
                            namespace=namespace,
                        ))
                    await db.flush()

            record_operation(OperationNames.MEMORY_ADD, "success")
            return mem
        except Exception:
            record_operation(OperationNames.MEMORY_ADD, "error")
            raise

    @staticmethod
    async def add_batch(
        db: AsyncSession,
        memories: list[dict],
    ) -> list[Memory]:
        """
        Bulk insert memories.

        Uses PostgreSQL's multi-value INSERT for efficiency.
        """
        now = datetime.now(timezone.utc)
        objs = []

        for m in memories:
            ttl = m.get("ttl_seconds")
            expires_at = None
            if ttl is not None:
                expires_at = now + timedelta(seconds=ttl)

            obj = Memory(
                id=uuid4().hex,
                project_id=m["project_id"],
                user_id=m.get("user_id"),
                agent_id=m.get("agent_id"),
                namespace=m.get("namespace", "default"),
                content=m["content"],
                content_hash=content_hash(m["content"]),
                embedding=m["embedding"],
                metadata_json=m.get("metadata") or {},
                expires_at=expires_at,
                scope=m.get("scope", MemoryScope.AGENT_PRIVATE.value),
                shared_with_agents=m.get("shared_with_agents") or [],
                derived_from_agents=m.get("derived_from_agents") or [],
                coordination_metadata=m.get("coordination_metadata") or {},
                memory_type=m.get("memory_type", MemoryType.STANDARD.value),
                session_id=m.get("session_id"),
                entity_id=m.get("entity_id"),
                sequence_number=m.get("sequence_number"),
                integrity_hash=m.get("integrity_hash"),
                content_flags=m.get("content_flags") or [],
                trust_level=m.get("trust_level", "internal"),
            )
            objs.append(obj)

        try:
            with track_latency(OperationNames.MEMORY_ADD_BATCH):
                db.add_all(objs)
                await db.flush()

                # Provenance (W2a): one immutable record per inserted memory.
                for i, obj in enumerate(objs):
                    _persist_provenance(db, obj, memories[i].get("provenance"))
                await db.flush()

                # Dual-write: populate join table for ACL
                for i, obj in enumerate(objs):
                    shared = memories[i].get("shared_with_agents") or []
                    for agent in shared:
                        db.add(MemorySharedAgent(
                            memory_id=obj.id,
                            shared_agent_id=agent,
                            project_id=obj.project_id,
                            namespace=obj.namespace,
                        ))
                if any(m.get("shared_with_agents") for m in memories):
                    await db.flush()

            record_operation(OperationNames.MEMORY_ADD_BATCH, "success")
            return objs
        except Exception:
            record_operation(OperationNames.MEMORY_ADD_BATCH, "error")
            raise

    @staticmethod
    async def count_agent_memories(
        db: AsyncSession, project_id: str, agent_id: str
    ) -> int:
        """Count non-deprecated memories for an agent within a project."""
        from sqlalchemy import func as sa_func, not_
        result = await db.execute(
            select(sa_func.count()).select_from(Memory).where(
                Memory.project_id == project_id,
                Memory.agent_id == agent_id,
                not_(Memory.is_deprecated),
            )
        )
        return result.scalar_one()

    @staticmethod
    async def semantic_search(
        db: AsyncSession,
        *,
        query_embedding: list[float],
        project_id: str,
        namespace: str = "default",
        user_id: str | None = None,
        agent_id: str | None = None,
        requesting_agent_id: str | None = None,  # For cross-agent access control
        target_agent_ids: list[str] | None = None,  # For cross-agent queries
        top_k: int = 10,
        min_score: float = 0.0,
        include_deprecated: bool = False,  # ACE Enhancement
        memory_types: list[str] | None = None,  # ACE Enhancement: filter by type
        requested_scope: str | None = None,
        min_effectiveness: float | None = None,
        apply_decay: bool = False,  # Temporal Decay (v1.9.2)
    ) -> tuple[list[tuple[Memory, float]], dict]:
        """
        Semantic search using pgvector's HNSW index.

        This is the CRITICAL fix from v0:
        - v0: Fetch 100+ rows, compute cosine similarity in Python → O(n)
        - v1: Use pgvector's <=> operator with HNSW index → O(log n)

        Query structure matters for pgvector:
        - Filters go in WHERE clause (not subquery)
        - ORDER BY embedding <=> query_embedding uses the HNSW index
        - LIMIT caps the ANN search, not post-filtering
        """
        # Build the embedding literal for pgvector
        f"[{','.join(str(x) for x in query_embedding)}]"

        # Base query with cosine distance (1 - similarity)
        # pgvector's <=> is cosine distance, so lower is better
        distance_expr = Memory.embedding.cosine_distance(query_embedding)

        # Start with mandatory filters
        conditions = [
            Memory.project_id == project_id,
            Memory.namespace == namespace,
            or_(
                Memory.expires_at.is_(None),
                Memory.expires_at > datetime.now(timezone.utc)
            ),
        ]

        # ACE Enhancement: Exclude deprecated by default
        if not include_deprecated:
            conditions.append(not_(Memory.is_deprecated))

        # ACE Enhancement: Filter by memory type
        if memory_types:
            conditions.append(Memory.memory_type.in_(memory_types))

        # Optional explicit scope request
        if requested_scope is not None:
            conditions.append(Memory.scope == requested_scope)

        # Optional user filter
        if user_id is not None:
            conditions.append(Memory.user_id == user_id)

        # Agent filtering based on query type
        if target_agent_ids is not None:
            # Cross-agent query: search specific agents
            conditions.append(Memory.agent_id.in_(target_agent_ids))
        elif agent_id is not None:
            # Single-agent query
            conditions.append(Memory.agent_id == agent_id)

        # Build scope-aware access control
        # This is the complex part: we need to filter based on scope + requesting_agent
        if requesting_agent_id is not None:
            # Can access if:
            # 1. Scope is GLOBAL, or
            # 2. Scope is AGENT_PRIVATE and agent_id matches, or
            # 3. Scope is AGENT_SHARED and (agent_id matches OR in memory_shared_agents join table)
            # Uses indexed join table for O(1) ACL lookups at scale
            shared_subquery = (
                select(MemorySharedAgent.memory_id)
                .where(MemorySharedAgent.shared_agent_id == requesting_agent_id)
            )

            scope_filter = or_(
                Memory.scope == MemoryScope.GLOBAL.value,
                and_(
                    Memory.scope == MemoryScope.AGENT_PRIVATE.value,
                    Memory.agent_id == requesting_agent_id
                ),
                and_(
                    Memory.scope == MemoryScope.AGENT_SHARED.value,
                    or_(
                        Memory.agent_id == requesting_agent_id,
                        Memory.id.in_(shared_subquery)
                    )
                ),
            )
            conditions.append(scope_filter)
        else:
            # No requesting agent = only global memories
            conditions.append(Memory.scope == MemoryScope.GLOBAL.value)

        effective_scope = "global_only"
        if requesting_agent_id is not None:
            effective_scope = "acl_global_private_shared"
            if target_agent_ids:
                effective_scope = "acl_targeted_agents"

        # Build the query
        # Key: ORDER BY distance LIMIT k uses the HNSW index efficiently.
        # Trust-weighted ranking (W2c) reorders within a candidate pool, so it must over-fetch:
        # LIMIT top_k in SQL would leave nothing below the vector top-k to promote.
        _ranking_settings = _get_settings()
        _rank_on = _ranking_settings.enable_trust_weighted_ranking
        fetch_k = top_k
        if _rank_on:
            fetch_k = min(max(top_k * _ranking_settings.ranking_candidate_multiplier, 50), 200)
        stmt = (
            select(Memory, distance_expr.label("distance"))
            .where(and_(*conditions))
            .order_by(distance_expr)
            .limit(fetch_k)
        )

        query_start = time.monotonic()
        try:
            with track_latency(OperationNames.MEMORY_SEMANTIC_SEARCH):
                result = await db.execute(stmt)
                rows = result.all()
            record_operation(OperationNames.MEMORY_SEMANTIC_SEARCH, "success")
        except Exception:
            record_operation(OperationNames.MEMORY_SEMANTIC_SEARCH, "error")
            raise

        # Convert distance to similarity score (1 - distance for cosine)
        # Filter by min_score
        output = []
        for mem, distance in rows:
            score = 1.0 - distance
            if score >= min_score:
                output.append((mem, score))

        # Verify-on-read (W2b): drop tamper-detected rows before they enter the result set,
        # ahead of decay and telemetry so counts reflect what the caller actually receives.
        output = await screen_read(output, source="semantic_search", key_of=lambda t: t[0])

        if _rank_on and output:
            # Trust-weighted ranking (W2c): fuse similarity with content trust, effectiveness,
            # decay, and provenance depth, then truncate to top_k. score stays cosine; the fused
            # value is annotated for relevance_score (surfaced via _mem_to_out).
            from ranking import RankingWeights, rerank as trust_rerank
            weights = RankingWeights.from_settings(_ranking_settings)
            weights.validate()
            depths = await MemoryRepository._provenance_depths(db, [mem.id for mem, _ in output])
            reranked = trust_rerank(output, weights=weights, depths=depths)
            output = []
            for mem, sem, fused in reranked[:top_k]:
                mem._ranking_score = fused
                output.append((mem, sem))
        elif apply_decay and output:
            # Temporal Decay (v1.9.2): re-rank by semantic_score × decay_factor. Previously the
            # decay-adjusted value was discarded on collapse (order changed but the surfaced score
            # did not); annotate it so relevance_score reflects the actual ranking.
            reranked = rerank_with_decay(output)
            output = []
            for mem, sem, decay in reranked:
                mem._ranking_score = sem * decay
                output.append((mem, sem))

        record_query_execution(
            source="semantic_search",
            duration_seconds=time.monotonic() - query_start,
            total_returned=len(output),
            requested_scope=requested_scope,
            effective_scope=effective_scope,
            memory_type=("multi" if memory_types and len(memory_types) > 1 else (memory_types[0] if memory_types else None)),
            min_effectiveness=min_effectiveness,
            target_agent_ids_used=bool(target_agent_ids),
            retrieved_scopes=[mem.scope for mem, _ in output],
            retrieved_agent_ids=[mem.agent_id for mem, _ in output if mem.agent_id],
        )

        return output, {
            "requested_scope": requested_scope,
            "effective_scope": effective_scope,
        }

    @staticmethod
    async def hybrid_search(
        db: AsyncSession,
        *,
        query: str,
        query_embedding: list[float],
        project_id: str,
        namespace: str = "default",
        requesting_agent_id: str | None = None,
        top_k: int = 10,
        candidate_pool: int = 40,
        apply_decay: bool = False,
    ) -> tuple[list[tuple[Memory, float]], dict]:
        """Hybrid retrieval via HybridRetriever. Optional decay rerank.

        Mirrors the ACL behavior of semantic_search() by filtering results
        in Python against `can_access` after the two channels are fused.
        For the typical top_k <= 100 that's a few microseconds, but if this
        grows we can push the scope_filter into the dense/sparse queries.
        """
        from hybrid_retrieval import HybridRetriever

        _ranking_settings = _get_settings()
        _rank_on = _ranking_settings.enable_trust_weighted_ranking
        # Over-fetch when trust-weighted ranking is on, mirroring semantic_search: otherwise
        # HybridRetriever returns only top_k and the reranker can only permute that window, so a
        # trusted/effective candidate just below the hybrid top-k could never be promoted.
        fetch_k = top_k
        pool = candidate_pool
        if _rank_on:
            fetch_k = min(max(top_k * _ranking_settings.ranking_candidate_multiplier, 50), 200)
            pool = max(candidate_pool, fetch_k)

        results = await HybridRetriever.search(
            db, query=query, query_embedding=query_embedding,
            project_id=project_id, namespace=namespace,
            top_k=fetch_k, candidate_pool=pool,
        )

        # ACL filter (mirror semantic_search behavior).
        if requesting_agent_id is not None:
            results = [
                (m, s) for (m, s) in results
                if m.can_access(requesting_agent_id)
            ]
        else:
            results = [
                (m, s) for (m, s) in results
                if m.scope == MemoryScope.GLOBAL.value
            ]

        # Verify-on-read (W2b). This route runs on get_read_db, so screen_read emits its drop
        # events on its own write session rather than this non-committing one.
        results = await screen_read(results, source="hybrid_search", key_of=lambda t: t[0])

        if _rank_on and results:
            # Trust-weighted ranking (W2c). The hybrid channel's scores are raw RRF values
            # (~0.01-0.03), not the ~[0,1] cosine similarities ranking.fuse expects, so a 0.60
            # semantic weight would contribute ~0.02 while trust alone contributes up to 0.15 —
            # non-semantic priors would dominate. Min-max normalize the RRF scores to [0,1] first
            # so the semantic weight means the same thing it does on the semantic path.
            from ranking import RankingWeights, rerank as trust_rerank
            weights = RankingWeights.from_settings(_ranking_settings)
            weights.validate()
            raw = [s for _, s in results]
            lo, hi = min(raw), max(raw)
            span = hi - lo
            orig = {m.id: s for m, s in results}
            normalized = [(m, (s - lo) / span if span > 0 else 1.0) for (m, s) in results]
            depths = await MemoryRepository._provenance_depths(db, [m.id for m, _ in normalized])
            reranked = trust_rerank(normalized, weights=weights, depths=depths)
            out = []
            for mem, _sem_norm, fused in reranked[:top_k]:
                mem._ranking_score = fused
                out.append((mem, orig[mem.id]))  # keep the original hybrid score in the tuple
            results = out
        elif apply_decay and results:
            # Bugfix: the old formula was score * (effectiveness × decay), which zeroed every
            # unvoted memory (effectiveness is 0 with no votes). Use score × decay, matching
            # semantic_search, and surface the decay-adjusted value as the ranking score.
            now = datetime.now(timezone.utc)
            reranked = []
            for mem, score in results:
                decay = compute_decay_factor(mem.memory_type, mem.created_at, mem.last_accessed_at, now)
                mem._ranking_score = score * decay
                reranked.append((mem, score, score * decay))
            reranked.sort(key=lambda x: x[2], reverse=True)
            results = [(mem, sem) for mem, sem, _f in reranked]

        meta = {
            "mode": "hybrid",
            "candidate_pool": candidate_pool,
            "decay_applied": apply_decay,
        }
        return results, meta

    @staticmethod
    async def find_duplicates(
        db: AsyncSession,
        *,
        content_hash: str,
        project_id: str,
        namespace: str,
        user_id: str | None = None,
        agent_id: str | None = None,
    ) -> Memory | None:
        """
        Fast deduplication using content hash.

        v0 did semantic similarity for dedup (expensive).
        v1 uses content hash (O(1) with index).
        """
        conditions = [
            Memory.project_id == project_id,
            Memory.namespace == namespace,
            Memory.content_hash == content_hash,
        ]

        if user_id is not None:
            conditions.append(Memory.user_id == user_id)
        if agent_id is not None:
            conditions.append(Memory.agent_id == agent_id)

        stmt = select(Memory).where(and_(*conditions)).limit(1)
        try:
            with track_latency(OperationNames.MEMORY_FIND_DUPLICATE):
                result = await db.execute(stmt)
            record_operation(OperationNames.MEMORY_FIND_DUPLICATE, "success")
            return result.scalar_one_or_none()
        except Exception:
            record_operation(OperationNames.MEMORY_FIND_DUPLICATE, "error")
            raise

    @staticmethod
    async def _provenance_depths(db: AsyncSession, memory_ids: list[str]) -> dict[str, int]:
        """Map memory_id -> provenance_depth for a set of candidates (one query).

        Missing rows are simply absent from the map; the ranker uses a neutral prior for those.
        """
        if not memory_ids:
            return {}
        from models import MemoryProvenance
        stmt = select(MemoryProvenance.memory_id, MemoryProvenance.provenance_depth).where(
            MemoryProvenance.memory_id.in_(memory_ids)
        )
        result = await db.execute(stmt)
        return {mid: depth for mid, depth in result.all()}

    @staticmethod
    async def get_provenance(db: AsyncSession, memory_id: str, project_id: str):
        """Fetch the immutable provenance row for a memory (or None)."""
        from models import MemoryProvenance
        stmt = select(MemoryProvenance).where(
            MemoryProvenance.memory_id == memory_id,
            MemoryProvenance.project_id == project_id,
        )
        result = await db.execute(stmt)
        return result.scalar_one_or_none()

    @staticmethod
    async def get_by_id(
        db: AsyncSession,
        memory_id: str,
        project_id: str,
    ) -> Memory | None:
        """Get a memory by ID with project validation."""
        stmt = select(Memory).where(
            Memory.id == memory_id,
            Memory.project_id == project_id,
        )
        try:
            with track_latency(OperationNames.MEMORY_GET_BY_ID):
                result = await db.execute(stmt)
            record_operation(OperationNames.MEMORY_GET_BY_ID, "success")
            return result.scalar_one_or_none()
        except Exception:
            record_operation(OperationNames.MEMORY_GET_BY_ID, "error")
            raise

    @staticmethod
    async def delete(
        db: AsyncSession,
        memory_id: str,
        project_id: str,
    ) -> bool:
        """Delete a memory. Returns True if deleted."""
        stmt = delete(Memory).where(
            Memory.id == memory_id,
            Memory.project_id == project_id,
        ).returning(Memory.id)

        try:
            with track_latency(OperationNames.MEMORY_DELETE):
                result = await db.execute(stmt)
            deleted = result.scalar_one_or_none() is not None
            record_operation(OperationNames.MEMORY_DELETE, "success" if deleted else "error")
            return deleted
        except Exception:
            record_operation(OperationNames.MEMORY_DELETE, "error")
            raise

    @staticmethod
    async def update(
        db: AsyncSession,
        mem: Memory,
        *,
        content: str | None = None,
        embedding: list[float] | None = None,
        metadata: dict | None = None,
        scope: str | None = None,
        trust_level: str | None = None,
        integrity_hash: str | None = None,
        content_flags: list[str] | None = None,
    ) -> Memory:
        """
        Apply a partial update to an already-loaded, project-scoped memory.

        Only the fields supplied (non-None) are changed. When ``content`` changes,
        the caller is responsible for passing a freshly recomputed ``embedding``,
        ``integrity_hash`` (when enabled) and ``content_flags``; this method keeps
        ``content_hash`` consistent with the new content. ``updated_at`` is bumped
        automatically by the model's ``onupdate``.
        """
        try:
            with track_latency(OperationNames.MEMORY_UPDATE):
                if content is not None:
                    mem.content = content
                    mem.content_hash = content_hash(content)
                if embedding is not None:
                    mem.embedding = embedding
                if metadata is not None:
                    mem.metadata_json = metadata
                if scope is not None:
                    mem.scope = scope
                if trust_level is not None:
                    mem.trust_level = trust_level
                if integrity_hash is not None:
                    mem.integrity_hash = integrity_hash
                if content_flags is not None:
                    mem.content_flags = content_flags
                await db.flush()
            record_operation(OperationNames.MEMORY_UPDATE, "success")
            return mem
        except Exception:
            record_operation(OperationNames.MEMORY_UPDATE, "error")
            raise

    @staticmethod
    async def cleanup_expired(db: AsyncSession, batch_size: int = 1000) -> int:
        """
        Delete expired memories.

        Run this periodically (e.g., every 5 minutes via cron/scheduler).
        Uses LIMIT to avoid long-running transactions.
        """
        now = datetime.now(timezone.utc)

        # Find IDs to delete (subquery)
        subquery = (
            select(Memory.id)
            .where(
                Memory.expires_at.isnot(None),
                Memory.expires_at <= now,
            )
            .limit(batch_size)
        )

        # Delete by IDs
        stmt = delete(Memory).where(Memory.id.in_(subquery))
        result = await db.execute(stmt)

        return result.rowcount

    @staticmethod
    async def get_agent_memories_for_handoff(
        db: AsyncSession,
        *,
        project_id: str,
        source_agent_id: str,
        namespace: str = "default",
        user_id: str | None = None,
        task_embedding: list[float] | None = None,
        max_memories: int = 20,
        requested_scope: str | None = None,
    ) -> list[tuple[Memory, float | None]]:
        """
        Get memories for agent handoff.

        If task_embedding provided, rank by relevance.
        Otherwise, return most recent.

        ``requested_scope`` is the caller's principal-trust ceiling (``read_scope_restriction``):
        a NULL scope means agent-private, so restricted principals never match those rows.
        """
        conditions = [
            Memory.project_id == project_id,
            Memory.agent_id == source_agent_id,
            Memory.namespace == namespace,
            or_(
                Memory.expires_at.is_(None),
                Memory.expires_at > datetime.now(timezone.utc)
            ),
        ]

        if user_id is not None:
            conditions.append(Memory.user_id == user_id)

        if requested_scope is not None:
            conditions.append(Memory.scope == requested_scope)

        if task_embedding is not None:
            # Rank by semantic similarity to task
            distance_expr = Memory.embedding.cosine_distance(task_embedding)
            stmt = (
                select(Memory, (1.0 - distance_expr).label("score"))
                .where(and_(*conditions))
                .order_by(distance_expr)
                .limit(max_memories)
            )
        else:
            # Rank by recency
            stmt = (
                select(Memory, text("NULL::float as score"))
                .where(and_(*conditions))
                .order_by(Memory.created_at.desc())
                .limit(max_memories)
            )

        try:
            with track_latency(OperationNames.MEMORY_GET_HANDOFF):
                result = await db.execute(stmt)
            record_operation(OperationNames.MEMORY_GET_HANDOFF, "success")
            results = [(mem, score) for mem, score in result.all()]
            # Verify-on-read (W2b): a handoff copies mem.content into the successor's key_facts,
            # so a tampered memory here is a direct delivery vector -- screen before it leaves.
            return await screen_read(results, source="handoff", key_of=lambda t: t[0])
        except Exception:
            record_operation(OperationNames.MEMORY_GET_HANDOFF, "error")
            raise

    @staticmethod
    async def get_session_timeline(
        db: AsyncSession,
        *,
        project_id: str,
        session_id: str,
        namespace: str = "default",
        include_deprecated: bool = False,
        limit: int = 100,
    ) -> list[Memory]:
        """
        Get episodic memories for a session ordered by sequence_number then created_at.

        Uses the ix_memories_session partial index for efficient lookups.
        """
        conditions = [
            Memory.project_id == project_id,
            Memory.session_id == session_id,
            Memory.namespace == namespace,
        ]
        if not include_deprecated:
            conditions.append(not_(Memory.is_deprecated))

        stmt = (
            select(Memory)
            .where(and_(*conditions))
            .order_by(
                Memory.sequence_number.asc().nulls_last(),
                Memory.created_at.asc(),
            )
            .limit(limit)
        )
        result = await db.execute(stmt)
        return await screen_read(list(result.scalars().all()), source="session_timeline")

    @staticmethod
    async def get_entity_facts(
        db: AsyncSession,
        *,
        project_id: str,
        entity_id: str,
        namespace: str = "default",
        include_deprecated: bool = False,
        limit: int = 100,
    ) -> list[Memory]:
        """
        Get semantic memories for an entity ordered by created_at desc.

        Uses the ix_memories_entity partial index for efficient lookups.
        """
        conditions = [
            Memory.project_id == project_id,
            Memory.entity_id == entity_id,
            Memory.namespace == namespace,
        ]
        if not include_deprecated:
            conditions.append(not_(Memory.is_deprecated))

        stmt = (
            select(Memory)
            .where(and_(*conditions))
            .order_by(Memory.created_at.desc())
            .limit(limit)
        )
        result = await db.execute(stmt)
        return await screen_read(list(result.scalars().all()), source="entity_facts")

    # -------------------------------------------------------------------------
    # Temporal Decay (v1.9.2)
    # -------------------------------------------------------------------------

    @staticmethod
    async def touch_accessed(db: AsyncSession, memory_ids: list[str]) -> None:
        """
        Bulk-update last_accessed_at and increment access_count for a set of memories.

        Best-effort: called after query returns so it doesn't block the response.
        Follows the cleanup_expired() pattern (bulk SQL, static method).
        """
        if not memory_ids:
            return
        await db.execute(
            update(Memory)
            .where(Memory.id.in_(memory_ids))
            .values(
                last_accessed_at=func.now(),
                access_count=Memory.access_count + 1,
            )
        )

    @staticmethod
    async def archive_stale(
        db: AsyncSession,
        *,
        project_id: str,
        namespace: str = "default",
        threshold: float = 0.1,
        batch_size: int = 500,
        dry_run: bool = False,
        agent_id: str | None = None,
    ) -> int:
        """
        Soft-deprecate active memories whose relevance_score falls below threshold.

        Uses existing is_deprecated / deprecated_at columns — no new schema needed.
        Relevance is computed in Python on fetched batches (chunked approach).

        ``agent_id`` restricts the sweep to one agent's rows — set for bound keys, which act
        as their agent only. None sweeps the whole project (unbound/application keys).

        Returns count of memories archived (or that would be archived for dry_run).
        """
        now = datetime.now(timezone.utc)
        conditions = [
            Memory.project_id == project_id,
            Memory.namespace == namespace,
            not_(Memory.is_deprecated),
        ]

        if agent_id is not None:
            conditions.append(Memory.agent_id == agent_id)

        stmt = (
            select(Memory)
            .where(and_(*conditions))
            .limit(batch_size)
        )

        result = await db.execute(stmt)
        memories = list(result.scalars().all())

        stale_ids = []
        for mem in memories:
            if compute_relevance_score(mem, now) < threshold:
                stale_ids.append(mem.id)

        if stale_ids and not dry_run:
            await db.execute(
                update(Memory)
                .where(Memory.id.in_(stale_ids))
                .values(
                    is_deprecated=True,
                    deprecated_at=func.now(),
                )
            )

        return len(stale_ids)
