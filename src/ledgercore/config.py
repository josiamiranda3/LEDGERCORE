"""Typed, validated application configuration.

Every setting is read from the environment (12-factor). Secrets are never
committed: ``.env.example`` documents the shape, ``.env`` is git-ignored.
"""

from __future__ import annotations

import secrets
from functools import lru_cache
from typing import Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

Environment = Literal["local", "test", "staging", "production"]


class Settings(BaseSettings):
    """Application settings loaded from environment variables / ``.env``."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_prefix="LEDGERCORE_",
        extra="ignore",
        case_sensitive=False,
    )

    # ---------------------------------------------------------------- core
    app_name: str = "LEDGERCORE"
    environment: Environment = "local"
    debug: bool = False
    api_v1_prefix: str = "/api/v1"
    functional_currency: str = "BRL"

    # ------------------------------------------------------------ database
    database_url: str = "postgresql+psycopg://ledgercore:ledgercore_dev@127.0.0.1:55432/ledgercore"
    db_pool_size: int = 10
    db_max_overflow: int = 20
    db_pool_recycle_seconds: int = 1800
    db_statement_timeout_ms: int = 15_000
    db_lock_timeout_ms: int = 5_000
    db_echo: bool = False

    # --------------------------------------------------------------- redis
    redis_url: str = "redis://127.0.0.1:56380/0"
    redis_enabled: bool = True
    redis_socket_timeout_seconds: float = 2.0

    # -------------------------------------------------------------- crypto
    secret_key: str = Field(default_factory=lambda: secrets.token_urlsafe(48))
    jwt_algorithm: str = "HS256"
    jwt_issuer: str = "ledgercore"
    jwt_audience: str = "ledgercore-api"
    access_token_ttl_seconds: int = 900
    refresh_token_ttl_seconds: int = 60 * 60 * 24 * 14
    password_pepper: str = ""
    argon2_time_cost: int = 3
    argon2_memory_cost: int = 65536
    argon2_parallelism: int = 2

    # ---------------------------------------------------------------- oidc
    oidc_enabled: bool = False
    oidc_issuer: str = ""
    oidc_audience: str = ""
    oidc_jwks_uri: str = ""
    oidc_algorithms: str = "RS256"
    oidc_clock_skew_seconds: int = 60

    # ------------------------------------------------------------ security
    rate_limit_enabled: bool = True
    rate_limit_default_per_minute: int = 600
    rate_limit_auth_per_minute: int = 20
    max_failed_login_attempts: int = 8
    failed_login_lockout_seconds: int = 900
    webhook_timestamp_tolerance_seconds: int = 300
    idempotency_ttl_hours: int = 24

    # ---------------------------------------------------------- accounting
    enforce_positive_balances: bool = True
    ledger_max_entries_per_journal: int = 64
    presentation_rounding: Literal["HALF_UP", "HALF_EVEN", "DOWN"] = "HALF_UP"

    # -------------------------------------------------------------- limits
    default_transfer_limit_minor: int = 5_000_000
    reservation_default_ttl_seconds: int = 900
    reservation_sweep_batch_size: int = 200

    # ------------------------------------------------------------ payments
    payment_default_provider: str = "simulated_fast"
    payment_provider_timeout_seconds: float = 5.0
    payment_max_attempts: int = 3
    webhook_secret_current: str = "whsec_local_dev_secret"
    webhook_secret_previous: str = ""

    # --------------------------------------------------------------- risk
    risk_enabled: bool = True
    risk_score_medium: int = 30
    risk_score_high: int = 60
    risk_score_critical: int = 85
    risk_velocity_window_minutes: int = 10
    risk_velocity_max_transactions: int = 12
    risk_block_on_critical: bool = True
    ml_enabled: bool = False
    ml_model_path: str = "var/models/risk_isolation_forest.joblib"

    # ------------------------------------------- financial intelligence (AI)
    # The intelligence layer is strictly additive: disabling it must never
    # affect the financial core. Every switch below defaults to the safe,
    # offline, no-dependency value.
    ai_enabled: bool = False
    ai_artifacts_dir: str = "var/ai"
    ai_models_dir: str = "var/ai/models"
    ai_datasets_dir: str = "var/ai/datasets"
    ai_evaluations_dir: str = "var/ai/evaluations"
    ai_default_model_seed: int = 42
    ai_inference_timeout_seconds: float = 10.0
    ai_max_batch_size: int = 1000
    ai_min_training_rows: int = 200

    # Fraud detection thresholds (deterministic policy, not model output)
    ai_fraud_review_threshold: int = 45
    ai_fraud_high_threshold: int = 65
    ai_fraud_critical_threshold: int = 85
    ai_fraud_alert_retention_days: int = 365
    ai_explainability_enabled: bool = True
    ai_shap_max_features: int = 10
    ai_shap_background_samples: int = 100

    # Behavioural analytics windows
    ai_behavior_windows: str = "1h,24h,7d,30d"
    ai_behavior_min_transactions: int = 10

    # Intelligent reconciliation
    ai_reconciliation_enabled: bool = True
    ai_reconciliation_min_score: float = 0.55
    ai_reconciliation_high_confidence: float = 0.85
    ai_reconciliation_medium_confidence: float = 0.65
    ai_reconciliation_time_tolerance_hours: int = 72

    # Forecasting
    ai_forecast_horizon_days: int = 14
    ai_forecast_min_history_days: int = 21
    ai_forecast_backtest_folds: int = 3

    # MLOps
    ai_mlflow_enabled: bool = False
    ai_mlflow_tracking_uri: str = "file:var/ai/mlruns"
    ai_mlflow_experiment: str = "ledgercore-intelligence"
    ai_drift_psi_threshold: float = 0.2
    ai_auto_activate_models: bool = False

    # Copilot / LLM
    ai_copilot_enabled: bool = False
    ai_llm_provider: str = "none"
    ai_llm_model: str = ""
    ai_llm_base_url: str = "http://127.0.0.1:11434"
    ai_llm_timeout_seconds: float = 60.0
    ai_llm_max_tokens: int = 1024
    ai_llm_temperature: float = 0.0
    ai_copilot_max_tool_calls: int = 8
    ai_copilot_max_history_messages: int = 20
    ai_copilot_max_message_chars: int = 4000
    ai_copilot_allow_external_llm: bool = False
    ai_embeddings_enabled: bool = False
    ai_embeddings_model: str = "sentence-transformers/all-MiniLM-L6-v2"

    # Async AI processing
    ai_worker_enabled: bool = False
    ai_worker_poll_interval_seconds: float = 2.0
    ai_worker_batch_size: int = 25
    ai_worker_max_attempts: int = 5
    # Retention: applies ONLY to ai_* tables; financial tables are out of scope.
    ai_retention_enabled: bool = False
    ai_retention_batch_size: int = 5000
    ai_retention_interval_hours: int = 24
    # Four-eyes approval for sensitive AI decisions (model activation, alert
    # disposition). Never authorizes a financial action.
    ai_approvals_enabled: bool = True
    ai_approval_ttl_hours: int = 72

    # --------------------------------------------------------- outbox/jobs
    outbox_enabled: bool = True
    outbox_poll_interval_seconds: float = 1.0
    outbox_batch_size: int = 100
    outbox_max_attempts: int = 8
    outbox_backoff_base_seconds: float = 2.0
    outbox_backoff_max_seconds: float = 300.0
    worker_metrics_interval_seconds: float = 30.0

    # --------------------------------------------------------- observability
    log_level: str = "INFO"
    log_json: bool = True
    otel_enabled: bool = False
    otel_endpoint: str = "http://127.0.0.1:4317"
    otel_service_name: str = "ledgercore-api"
    metrics_enabled: bool = True

    # ----------------------------------------------------------------- misc
    bootstrap_demo_data: bool = False
    statement_max_page_size: int = 500
    pagination_default_page_size: int = 25
    pagination_max_page_size: int = 200
    docs_enabled: bool = True

    @field_validator("secret_key")
    @classmethod
    def _secret_key_strength(cls, v: str) -> str:
        if len(v) < 32:
            raise ValueError("secret_key must be at least 32 characters")
        return v

    @field_validator("oidc_algorithms")
    @classmethod
    def _algos(cls, v: str) -> str:
        allowed = {"RS256", "RS384", "RS512", "ES256", "ES384", "PS256"}
        parts = [p.strip() for p in v.split(",") if p.strip()]
        if not parts or any(p not in allowed for p in parts):
            raise ValueError(f"oidc_algorithms must be a subset of {sorted(allowed)}")
        return ",".join(parts)

    @model_validator(mode="after")
    def _production_hardening(self) -> Settings:
        if self.environment == "production":
            if self.debug:
                raise ValueError("debug must be disabled in production")
            if len(self.secret_key) < 48:
                raise ValueError("production requires a secret_key of at least 48 characters")
            if self.docs_enabled and not self.debug:
                # Docs remain reachable, but flag the choice explicitly.
                self.docs_enabled = True
            if self.oidc_enabled and not self.oidc_jwks_uri:
                raise ValueError("oidc_jwks_uri is required when OIDC is enabled")
        return self

    @property
    def sync_database_url(self) -> str:
        return self.database_url

    @property
    def is_test(self) -> bool:
        return self.environment == "test"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


def reset_settings_cache() -> None:
    """Used by tests that need a different configuration in-process."""
    get_settings.cache_clear()
