"""
Aegis Production Configuration

All settings with sensible defaults and environment variable overrides.
"""

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # ---------- Database ----------
    database_url: str = Field(
        default="postgresql://aegis:aegis@localhost:5432/aegis",
        alias="DATABASE_URL",
    )

    # Optional read replica for scaling queries
    database_read_replica_url: str | None = Field(
        default=None,
        alias="DATABASE_READ_REPLICA_URL",
    )

    # Connection pool settings
    db_pool_size: int = Field(default=20, alias="DB_POOL_SIZE")
    db_max_overflow: int = Field(default=10, alias="DB_MAX_OVERFLOW")

    sql_echo: bool = Field(default=False, alias="SQL_ECHO")

    # ---------- API ----------
    aegis_api_key: str = Field(
        default="dev-secret-key",
        alias="AEGIS_API_KEY",
    )
    default_project_id: str = Field(
        default="default-project",
        alias="AEGIS_DEFAULT_PROJECT_ID",
    )

    # ---------- OpenAI ----------
    openai_api_key: str | None = Field(
        default=None,
        alias="OPENAI_API_KEY",
    )
    openai_embed_model: str = Field(
        default="text-embedding-3-small",
        alias="OPENAI_EMBED_MODEL",
    )
    embedding_dimensions: int = Field(
        default=1536,
        alias="EMBEDDING_DIMENSIONS",
    )
    openai_chat_model: str = Field(
        default="gpt-4o-mini",
        alias="OPENAI_CHAT_MODEL",
    )

    # ---------- Retrieval ----------
    default_top_k: int = Field(default=10, alias="DEFAULT_TOP_K")

    # Trust-weighted ranking (W2c). Fuses vector similarity with CONTENT trust, effectiveness
    # votes, temporal decay, and provenance depth. Separate from ENABLE_TRUST_LEVELS, which gates
    # PRINCIPAL-trust *authorization* — this ranks content trust and is advisory. Off by default so
    # ordering is unchanged until opted into. Weights are validated to sum to 1.0 at startup.
    #
    # Trust weight sizing is a SECURITY parameter, not a taste knob. Ordering flips only when
    # the trust differential beats the semantic one, i.e. when
    #     delta_semantic < w_trust * (trust_prior(internal) - trust_prior(untrusted)) / w_semantic
    # At the original 0.15/0.60 that margin was 0.175 — and poisoned memories are written to
    # match the query, so they routinely clear it. Measured on LongMemEval_S with a 1.2% poisoned
    # corpus (benchmarks/memory/longmemeval, W4.2): at w_trust=0.15 the defense was
    # indistinguishable from no defense (0.317 vs 0.300, McNemar p=0.80); at w_trust=0.35 accuracy
    # recovered to 0.475 and poison stopped ranking first in 98% of questions (p=0.0015).
    # Raising this weight buys margin, not a guarantee — an adversary controls the semantic term
    # and can always bid it up. A hard gate (cap untrusted in top-k) is the structural fix.
    # On by default: with the weights below it costs nothing on a clean corpus (LongMemEval_S
    # n=120: 0.875 enabled vs 0.850 disabled, McNemar p=0.45) and is the only control that
    # degrades a poisoned corpus gracefully. Costs one over-fetch per query (see
    # ranking_candidate_multiplier) — set false to restore pure vector ordering.
    enable_trust_weighted_ranking: bool = Field(default=True, alias="ENABLE_TRUST_WEIGHTED_RANKING")
    ranking_w_semantic: float = Field(default=0.45, alias="RANKING_W_SEMANTIC")
    ranking_w_trust: float = Field(default=0.35, alias="RANKING_W_TRUST")
    ranking_w_effectiveness: float = Field(default=0.10, alias="RANKING_W_EFFECTIVENESS")
    ranking_w_decay: float = Field(default=0.05, alias="RANKING_W_DECAY")
    ranking_w_provenance: float = Field(default=0.05, alias="RANKING_W_PROVENANCE")
    ranking_candidate_multiplier: int = Field(default=4, alias="RANKING_CANDIDATE_MULTIPLIER")

    # ---------- Rate Limiting ----------
    rate_limit_per_minute: int = Field(default=60, alias="RATE_LIMIT_PER_MINUTE")
    rate_limit_per_hour: int = Field(default=1000, alias="RATE_LIMIT_PER_HOUR")
    rate_limit_burst: int = Field(default=10, alias="RATE_LIMIT_BURST")

    # ---------- Redis (optional, for distributed rate limiting) ----------
    redis_url: str | None = Field(default=None, alias="REDIS_URL")

    # ---------- Auth ----------
    enable_project_auth: bool = Field(
        default=False,
        alias="ENABLE_PROJECT_AUTH",
        description="Enable project-scoped API key auth. When false, uses legacy single AEGIS_API_KEY.",
    )
    aegis_env: str = Field(
        default="development",
        alias="AEGIS_ENV",
        description="Environment: 'development' or 'production'. Controls schema init behavior.",
    )

    # ---------- Content Security (v2.0.0) ----------
    integrity_signing_key: str | None = Field(
        default=None,
        alias="AEGIS_INTEGRITY_KEY",
        description="HMAC signing key for memory integrity. Falls back to AEGIS_API_KEY if not set.",
    )
    content_max_length: int = Field(default=50_000, alias="CONTENT_MAX_LENGTH")
    metadata_max_depth: int = Field(default=5, alias="METADATA_MAX_DEPTH")
    metadata_max_keys: int = Field(default=50, alias="METADATA_MAX_KEYS")
    content_policy_pii: str = Field(default="flag", alias="CONTENT_POLICY_PII")
    content_policy_secrets: str = Field(default="reject", alias="CONTENT_POLICY_SECRETS")
    content_policy_injection: str = Field(default="flag", alias="CONTENT_POLICY_INJECTION")
    # Injection action for content entering global scope (readable by every agent). Stricter
    # than the base policy by default: "reject" | "inherit" (fall back to content_policy_injection).
    content_policy_injection_global_scope: str = Field(default="reject", alias="CONTENT_POLICY_INJECTION_GLOBAL_SCOPE")

    # ---------- LLM Injection Classifier (Stage 4) ----------
    enable_llm_injection_classifier: bool = Field(default=False, alias="ENABLE_LLM_INJECTION_CLASSIFIER")
    injection_classifier_provider: str = Field(default="openai", alias="INJECTION_CLASSIFIER_PROVIDER")
    injection_classifier_model: str = Field(default="gpt-4o-mini", alias="INJECTION_CLASSIFIER_MODEL")
    injection_classifier_api_key: str | None = Field(default=None, alias="INJECTION_CLASSIFIER_API_KEY")
    injection_classifier_confidence_threshold: float = Field(default=0.7, alias="INJECTION_CLASSIFIER_CONFIDENCE_THRESHOLD")

    enable_integrity_check: bool = Field(default=True, alias="ENABLE_INTEGRITY_CHECK")
    # Verify-on-read (W2b). "off" = return everything (pre-W2b behavior); "warn" = annotate
    # integrity_verified and emit an event but return the row; "drop" = exclude a row whose hash
    # MISMATCHES and emit an event. Unsigned/legacy rows are dropped only when
    # integrity_require_signed is on, so drop is safe before the backfill has run.
    integrity_read_mode: str = Field(default="drop", alias="INTEGRITY_READ_MODE")
    integrity_require_signed: bool = Field(default=False, alias="INTEGRITY_REQUIRE_SIGNED")
    per_agent_rate_limit_per_minute: int = Field(default=30, alias="PER_AGENT_RATE_LIMIT_PER_MINUTE")
    per_agent_rate_limit_per_hour: int = Field(default=500, alias="PER_AGENT_RATE_LIMIT_PER_HOUR")
    agent_memory_limit: int = Field(default=10_000, alias="AGENT_MEMORY_LIMIT")
    enable_trust_levels: bool = Field(default=False, alias="ENABLE_TRUST_LEVELS")

    # ---------- CORS ----------
    cors_origins: str = Field(default="*", alias="CORS_ORIGINS")

    # ---------- Observability Exporters ----------
    obs_langfuse_enabled: bool = Field(default=False, alias="OBS_LANGFUSE_ENABLED")
    obs_langsmith_enabled: bool = Field(default=False, alias="OBS_LANGSMITH_ENABLED")

    obs_langfuse_api_key: str | None = Field(default=None, alias="OBS_LANGFUSE_API_KEY")
    obs_langfuse_host: str = Field(default="https://cloud.langfuse.com", alias="OBS_LANGFUSE_HOST")

    obs_langsmith_api_key: str | None = Field(default=None, alias="OBS_LANGSMITH_API_KEY")
    obs_langsmith_host: str = Field(default="https://api.smith.langchain.com", alias="OBS_LANGSMITH_HOST")

    obs_queue_max_size: int = Field(default=5000, alias="OBS_QUEUE_MAX_SIZE")
    obs_batch_size: int = Field(default=100, alias="OBS_BATCH_SIZE")
    obs_batch_flush_interval_ms: int = Field(default=500, alias="OBS_BATCH_FLUSH_INTERVAL_MS")
    obs_retry_max_attempts: int = Field(default=3, alias="OBS_RETRY_MAX_ATTEMPTS")
    obs_retry_base_delay_seconds: int = Field(default=2, alias="OBS_RETRY_BASE_DELAY_SECONDS")
    obs_export_timeout_seconds: int = Field(default=10, alias="OBS_EXPORT_TIMEOUT_SECONDS")

    def get_cors_origins(self) -> list[str]:
        raw_origins = [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]

        if raw_origins == ["*"]:
            return ["*"]

        if "*" in raw_origins:
            raise ValueError(
                "CORS_ORIGINS cannot mix '*' with explicit origins. "
                "Use '*' alone for non-credential mode."
            )

        return raw_origins

    def cors_allow_credentials(self) -> bool:
        return self.get_cors_origins() != ["*"]

    def get_integrity_key(self) -> str:
        """Return integrity signing key, falling back to API key."""
        return self.integrity_signing_key or self.aegis_api_key


@lru_cache
def get_settings() -> Settings:
    return Settings()
