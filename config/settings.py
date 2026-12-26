#!/usr/bin/env python3
# Copyright 2026 Adam Rhys Heaton (Ap6pack) and contributors
# SPDX-License-Identifier: Apache-2.0
"""
Application configuration settings.
"""

from typing import Literal

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Placeholder secret shipped as the default; must never be used with auth enabled.
DEFAULT_JWT_SECRET = "change-me-in-production"
# HS256 needs a key at least as long as its 256-bit output (RFC 7518 §3.2).
MIN_JWT_SECRET_BYTES = 32


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    model_config = SettingsConfigDict(env_file=".env", case_sensitive=False)

    # API Configuration
    api_host: str = "0.0.0.0"  # noqa: S104 — bind all interfaces (intended for containers)
    api_port: int = 8000
    api_reload: bool = True

    # LLM Provider Configuration
    default_llm_provider: Literal["openai", "anthropic", "together", "ollama"] = "openai"

    # OpenAI
    openai_api_key: str = ""
    openai_model: str = "gpt-5.6-terra"
    openai_temperature: float = 0.7

    # Anthropic
    anthropic_api_key: str = ""
    anthropic_model: str = "claude-sonnet-5"
    anthropic_temperature: float = 0.7

    # Together AI
    together_api_key: str = ""
    together_model: str = "meta-llama/Meta-Llama-3.1-70B-Instruct-Turbo"
    together_temperature: float = 0.7

    # Ollama (Local)
    ollama_base_url: str = "http://localhost:11434"
    ollama_model: str = "llama3"
    ollama_temperature: float = 0.7

    # Content Policy
    default_content_policy: Literal["defensive", "educational", "advanced", "unrestricted"] = "educational"

    # Session Configuration
    session_timeout: int = 3600
    max_context_length: int = 4000

    # Authentication
    # Auth is opt-in. When require_auth is False (the default), product endpoints
    # are open (development mode). When True, product routers require a valid
    # bearer token and admin operations require the admin role — see
    # api/middleware/auth.py. Enabling auth also requires a real JWT_SECRET_KEY
    # (enforced below).
    require_auth: bool = False
    jwt_secret_key: str = DEFAULT_JWT_SECRET
    jwt_algorithm: str = "HS256"
    jwt_access_token_expire_minutes: int = 30
    jwt_refresh_token_expire_days: int = 7

    # Email (verification and password reset). "console" logs each message
    # instead of sending it, for development; "smtp" sends through SMTP_HOST.
    email_backend: Literal["console", "smtp"] = "console"
    email_from: str = "no-reply@localhost"
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_starttls: bool = True
    # Base URL of the web app, used to build links in emails.
    public_app_url: str = "http://localhost:8501"
    # When True, users must confirm their email address before they can sign in.
    require_email_verification: bool = False
    email_verification_expire_hours: int = 48
    password_reset_expire_minutes: int = 60

    # AI usage limits, in tokens (input plus output). 0 means no limit. A game
    # or exercise that reaches its limit refuses further AI actions; the action
    # that crosses the limit still completes, so the overshoot is one action.
    max_tokens_per_game: int = 0
    max_tokens_per_exercise: int = 0
    max_tokens_per_user_month: int = 0

    # Optional extensions (comma-separated module paths), loaded at start-up.
    # Each module exposes ``register(app, registry)``; see api/extensions.py.
    extensions: str = ""

    # Rate limiting (fixed-window, keyed per authenticated user or client IP).
    # Protects LLM-backed endpoints from abuse. Uses Redis when REDIS_URL is set
    # (shared across instances), otherwise an in-process counter.
    rate_limit_enabled: bool = True
    rate_limit_requests: int = 120
    rate_limit_window_seconds: int = 60

    # CORS
    cors_origins: str = ""

    # Prometheus metrics (GET /metrics). When set, scrapers must send
    # "Authorization: Bearer <token>"; leave empty to keep /metrics open.
    metrics_token: str = ""

    # Storage Paths
    scenarios_path: str = "./scenarios/generated"
    data_path: str = "./data"

    # Database
    # SQLAlchemy URL for mutable application state (users, sessions, exercises,
    # API keys, webhooks). Defaults to a local SQLite file; set to a Postgres
    # URL (e.g. postgresql+psycopg://user:pass@host/db) for production.
    database_url: str = "sqlite:///./data/app.db"

    # Optional Redis URL used as a low-latency fast-path for live multi-team
    # exercise state. Empty means exercises are served from the database.
    redis_url: str = ""

    @model_validator(mode="after")
    def _reject_insecure_auth_config(self) -> "Settings":
        """Fail fast if auth is enabled without a real JWT secret.

        Only fires when require_auth is True, so the default (auth-off)
        configuration and the test suite are unaffected. This prevents
        deploying with the shipped placeholder secret, which would let anyone
        forge valid tokens.
        """
        if not self.require_auth:
            return self
        hint = "(e.g. `python -c 'import secrets; print(secrets.token_urlsafe(48))'`)."
        secret = self.jwt_secret_key.strip()
        if secret in ("", DEFAULT_JWT_SECRET):
            raise ValueError(
                "REQUIRE_AUTH is enabled but JWT_SECRET_KEY is unset or still the default "
                f"placeholder. Set JWT_SECRET_KEY to a strong random secret {hint}"
            )
        if len(secret.encode("utf-8")) < MIN_JWT_SECRET_BYTES:
            raise ValueError(
                f"JWT_SECRET_KEY must be at least {MIN_JWT_SECRET_BYTES} bytes long when REQUIRE_AUTH "
                f"is enabled. Generate one {hint}"
            )
        return self


# Global settings instance
settings = Settings()
