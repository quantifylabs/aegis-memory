"""
Handoff Router (~80 lines)

Handles: /memories/handoff
"""

from api.dependencies.auth import AuthContext, check_rate_limit, get_auth_context
from api.dependencies.database import get_db
from config import get_settings
from embedding_service import get_embedding_service
from fastapi import APIRouter, BackgroundTasks, Depends
from memory_authz import effective_agent_id, read_scope_restriction
from memory_repository import MemoryRepository
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter()
_settings = get_settings()


class HandoffRequest(BaseModel):
    source_agent_id: str
    target_agent_id: str
    namespace: str = "default"
    user_id: str | None = None
    task_context: str | None = Field(default=None, max_length=10_000)
    max_memories: int = Field(default=20, ge=1, le=100)


class HandoffBaton(BaseModel):
    source_agent_id: str
    target_agent_id: str
    namespace: str
    user_id: str | None
    task_context: str | None
    summary: str | None
    active_tasks: list[str]
    blocked_on: list[str]
    recent_decisions: list[str]
    key_facts: list[str]
    memory_ids: list[str]


@router.post("/handoff", response_model=HandoffBaton)
async def handoff(
    body: HandoffRequest,
    background_tasks: BackgroundTasks,
    project_id: str = Depends(check_rate_limit),
    auth: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
):
    """Generate a structured handoff baton for agent-to-agent state transfer.

    The baton carries the source agent's memories — including agent-private ones — as
    ``key_facts``, so a handoff is a push by the source, never a pull by an arbitrary key
    naming a source: a bound key may only hand off its own memories, while an unbound key
    represents the whole application and may orchestrate handoffs between any of its agents.
    """
    source_agent_id = effective_agent_id(auth, body.source_agent_id)
    # Same principal-trust ceiling as the query routes: this is a bulk read that never
    # passes through authorize_read.
    scope_filter = read_scope_restriction(auth, enforce_principal_trust=_settings.enable_trust_levels)
    embed_service = get_embedding_service()
    task_embedding = None
    if body.task_context:
        task_embedding = await embed_service.embed_single(body.task_context, db)
    results = await MemoryRepository.get_agent_memories_for_handoff(
        db, project_id=project_id, source_agent_id=source_agent_id,
        namespace=body.namespace, user_id=body.user_id,
        task_embedding=task_embedding, max_memories=body.max_memories,
        requested_scope=scope_filter,
    )
    memories = [mem for mem, _ in results]
    return HandoffBaton(
        source_agent_id=source_agent_id, target_agent_id=body.target_agent_id,
        namespace=body.namespace, user_id=body.user_id, task_context=body.task_context,
        summary=None, active_tasks=[], blocked_on=[], recent_decisions=[],
        key_facts=[mem.content for mem in memories],
        memory_ids=[mem.id for mem in memories],
    )
