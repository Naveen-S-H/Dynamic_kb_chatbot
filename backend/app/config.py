from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    """Application settings loaded from environment variables and root .env."""

    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Application
    app_name: str = "Dynamic KB Chatbot API"
    port: int = Field(default=8000, ge=1, le=65535)
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    log_dir: str = "logs"
    first_party_origins: list[str] = Field(default_factory=lambda: ["http://localhost:3000"])

    # MongoDB (required)
    mongo_url: str = Field(..., min_length=1)
    mongo_db_name: str = Field(..., min_length=1)

    # Qdrant (required)
    qdrant_url: str = Field(..., min_length=1)
    qdrant_api_key: str = Field(..., min_length=1)
    qdrant_collection: str = Field(..., min_length=1)

    # LLM & Embeddings
    google_api_key: str = Field(..., min_length=1)
    default_llm_provider: Literal["gemini", "groq"] = "gemini"
    gemini_model: str = "gemini-2.5-flash"
    embedding_provider: Literal["gemini"] = "gemini"
    embedding_model: str = "gemini-embedding-001"
    embedding_dim: int = Field(default=3072, gt=0)
    groq_api_key: str = ""
    groq_model: str = "llama-3.3-70b-versatile"
    llm_timeout_sec: float = Field(default=30.0, gt=0.0)
    llm_max_retries: int = Field(default=1, ge=0, le=5)
    usd_to_inr_rate: float = Field(default=85.0, gt=0.0)

    # Ingestion & Sync
    max_crawl_pages: int = Field(default=30, gt=0, le=500)
    max_crawl_depth: int = Field(default=2, ge=0, le=10)
    max_file_size_mb: int = Field(default=10, gt=0, le=100)
    chunk_max_chars: int = Field(default=1800, gt=100)
    chunk_overlap_chars: int = Field(default=200, ge=0)
    embed_batch_size: int = Field(default=32, gt=0, le=100)
    crawl_delay_sec: float = Field(default=0.5, ge=0.0)
    sync_interval_minutes: int = Field(default=0, ge=0)
    local_storage_dir: str = "local_storage"

    # Chat & RAG
    rag_top_k: int = Field(default=5, gt=0, le=50)
    similarity_threshold: float = Field(default=0.45, ge=0.0, le=1.0)
    max_history_turns: int = Field(default=10, ge=0, le=50)
    max_tool_iterations: int = Field(default=3, gt=0, le=10)
    fallback_message: str = (
        "I couldn't find verified details about that in our documentation. "
        "Would you like to leave your email or question so our team can follow up?"
    )
    chat_rate_limit_max: int = Field(default=30, gt=0)
    chat_rate_limit_window_sec: int = Field(default=60, gt=0)

    # Auth (required)
    auth_secret_key: str = Field(..., min_length=1)
    jwt_algorithm: Literal["HS256", "HS384", "HS512"] = "HS256"
    jwt_expire_minutes: int = Field(default=10080, gt=0)
    cookie_name: str = Field(default="access_token", min_length=1)
    cookie_secure: bool = False
    cookie_samesite: Literal["lax", "strict", "none"] = "lax"
    auth_rate_limit_max: int = Field(default=10, gt=0)
    auth_rate_limit_window_sec: int = Field(default=60, gt=0)

    @field_validator("log_level", mode="before")
    @classmethod
    def _normalize_log_level(cls, value: str) -> str:
        if isinstance(value, str):
            return value.strip().upper()
        return value

    @field_validator("cookie_samesite", "default_llm_provider", "embedding_provider", mode="before")
    @classmethod
    def _normalize_lowercase_enum(cls, value: str) -> str:
        if isinstance(value, str):
            return value.strip().lower()
        return value

    @model_validator(mode="after")
    def _validate_chunk_overlap(self) -> "Settings":
        if self.chunk_overlap_chars >= self.chunk_max_chars:
            raise ValueError("chunk_overlap_chars must be smaller than chunk_max_chars.")
        return self


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached validated Settings instance (fails fast if env is invalid)."""
    return Settings()  # type: ignore[call-arg]
