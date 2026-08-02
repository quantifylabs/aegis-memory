"""
Aegis Memory API Application

The modular FastAPI application using the decomposed router structure
from api/routers/.
"""

import importlib.metadata
import logging
from contextlib import asynccontextmanager

from config import get_settings
from database import check_db_health, init_db
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from observability import ObservabilityMiddleware
from observability_events import get_event_pipeline

from api.routers import (
    ace_curation,
    ace_delta,
    ace_eval,
    ace_features,
    ace_progress,
    ace_reflections,
    ace_runs,
    ace_votes,
    context_bundle,
    contradictions,
    dashboard,
    decay,
    handoffs,
    interaction_events,
    memories,
    memory_edges,
    prompts,
    security,
    skills,
    subagents,
    typed_memory,
)

logger = logging.getLogger("aegis")
settings = get_settings()

try:
    __version__ = importlib.metadata.version("aegis-memory")
except importlib.metadata.PackageNotFoundError:
    __version__ = "dev"


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Lifespan context manager for startup/shutdown."""
    logger.info("Aegis Memory API starting...")

    # Fail fast on a misconfigured ranking: weights that don't sum to 1.0 would silently skew
    # every query. Only relevant when trust-weighted ranking is enabled.
    if settings.enable_trust_weighted_ranking:
        from ranking import RankingWeights
        RankingWeights.from_settings(settings).validate()

    try:
        await init_db()
        logger.info("Database initialized")
    except Exception as e:
        logger.error(f"Failed to initialize database: {e}")
        raise

    try:
        from database import async_session_factory
        from playbook_loader import load_genesis_playbook
        async with async_session_factory() as db:
            stats = await load_genesis_playbook(db)
            if stats["loaded"] > 0:
                logger.info(f"Genesis playbook loaded: {stats['loaded']} entries")
    except Exception as e:
        logger.warning(f"Could not load genesis playbook: {e}")

    try:
        await get_event_pipeline().start()
    except Exception as e:
        logger.warning(f"Observability event pipeline failed to start: {e}")

    logger.info("Aegis Memory API ready")
    yield
    logger.info("Aegis Memory API shutting down...")
    await get_event_pipeline().stop()


def create_app() -> FastAPI:
    """Create the FastAPI application with modular routers."""
    app = FastAPI(
        title="Aegis Memory API",
        version=__version__,
        description="Secure context engineering layer for AI agents. Content security, integrity verification, trust hierarchy. OWASP-compliant.",
        lifespan=lifespan,
        docs_url="/docs",
        redoc_url="/redoc",
    )

    # Middleware
    cors_origins = settings.get_cors_origins()
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_credentials=settings.cors_allow_credentials(),
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.add_middleware(ObservabilityMiddleware)

    # Root endpoints
    @app.get("/", tags=["root"])
    async def root():
        return {"name": "Aegis Memory API", "version": __version__, "docs": "/docs", "health": "/health"}

    @app.get("/health", tags=["health"])
    async def health():
        db_health = await check_db_health()
        return {"status": "healthy" if db_health["status"] == "healthy" else "degraded", "version": __version__, "database": db_health}

    @app.get("/ready", tags=["health"])
    async def ready():
        db_health = await check_db_health()
        if db_health["status"] != "healthy":
            return JSONResponse(status_code=503, content={"status": "not ready", "reason": "database unhealthy"})
        return {"status": "ready"}

    @app.get("/metrics", tags=["monitoring"])
    async def metrics():
        try:
            from observability import metrics_endpoint
            return await metrics_endpoint()
        except ImportError:
            return JSONResponse(status_code=501, content={"detail": "Metrics not available"})

    # Mount modular routers
    app.include_router(memories.router, prefix="/memories", tags=["memories"])
    app.include_router(handoffs.router, prefix="/memories", tags=["memories"])

    # ACE routers under /memories/ace
    app.include_router(ace_votes.router, prefix="/memories/ace", tags=["ACE"])
    app.include_router(ace_delta.router, prefix="/memories/ace", tags=["ACE"])
    app.include_router(ace_reflections.router, prefix="/memories/ace", tags=["ACE"])
    app.include_router(ace_progress.router, prefix="/memories/ace", tags=["ACE"])
    app.include_router(ace_features.router, prefix="/memories/ace", tags=["ACE"])
    app.include_router(ace_eval.router, prefix="/memories/ace", tags=["ACE"])
    app.include_router(ace_runs.router, prefix="/memories/ace", tags=["ACE"])
    app.include_router(ace_curation.router, prefix="/memories/ace", tags=["ACE"])

    # Typed Memory (v1.9.0)
    app.include_router(typed_memory.router, prefix="/memories/typed", tags=["typed-memory"])

    # Interaction Events (v1.9.11)
    app.include_router(interaction_events.router, prefix="/interaction-events", tags=["interaction-events"])

    # Temporal Decay (v1.9.2)
    app.include_router(decay.router, prefix="/memories/decay", tags=["decay"])

    # Security (v2.0.0)
    app.include_router(security.router, prefix="/security", tags=["security"])

    # Context Hub (v2.3.0)
    app.include_router(prompts.router, prefix="/prompts", tags=["context-hub", "prompts"])
    app.include_router(skills.router, prefix="/skills", tags=["context-hub", "skills"])
    app.include_router(subagents.router, prefix="/subagents", tags=["context-hub", "subagents"])
    app.include_router(context_bundle.router, prefix="/context", tags=["context-hub"])

    # Memory Depth (v2.4.0)
    app.include_router(memory_edges.router, prefix="/memories/edges", tags=["memory-depth", "graph"])
    app.include_router(contradictions.router, prefix="/memories/contradictions", tags=["memory-depth", "contradictions"])

    # Dashboard
    app.include_router(dashboard.router)

    return app


# Module-level app instance for uvicorn
modular_app = create_app()
