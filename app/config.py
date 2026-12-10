"""Application configuration and Spark by Elenjical auto-detection."""

from __future__ import annotations

import re
from typing import Literal

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

SPARK_DEFAULT_BASE_URL = "https://appproxyspark-elenjicalsolutions.msappproxy.net/v1"
SPARK_DEFAULT_MODEL = "ornith-1.5-35b"
OPENAI_DEFAULT_BASE_URL = "https://api.openai.com/v1"
OPENAI_DEFAULT_MODEL = "gpt-4o-mini"
GEMINI_DEFAULT_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai"
GEMINI_DEFAULT_MODEL = "gemini-2.5-flash"
GROQ_DEFAULT_BASE_URL = "https://api.groq.com/openai/v1"
GROQ_DEFAULT_MODEL = "llama-3.3-70b-versatile"

ProviderLiteral = Literal["auto", "spark", "openai", "gemini", "groq"]
ResolvedProviderLiteral = Literal["spark", "openai", "gemini", "groq"]
StreamLiteral = Literal["auto", "true", "false"]


def normalize_base_url(url: str) -> str:
    """Normalize trailing slashes and ensure a /v1 path segment is present."""
    cleaned = url.strip().rstrip("/")
    if not cleaned:
        return ""
    if cleaned.endswith("/v1") or re.search(r"/v\d+", cleaned):
        return cleaned
    return f"{cleaned}/v1"


class Settings(BaseSettings):
    """Runtime settings with Spark by Elenjical auto-detection."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )

    LLM_PROVIDER: ProviderLiteral = "auto"
    LLM_API_KEY: str = ""
    LLM_BASE_URL: str = ""
    LLM_MODEL: str = ""
    LLM_STREAM: StreamLiteral = "auto"
    LLM_TIMEOUT_SECONDS: float = 120.0
    LLM_REASONING_EFFORT: str = "low"

    # Fallback environment variables for Spark / Elenjical
    ELENJICAL_API_KEY: str = Field(default="")
    SPARK_API_KEY: str = Field(default="")
    ELENJICAL_API_URL: str = Field(default="")

    # Resolved effective settings (computed in model_validator)
    resolved_provider: ResolvedProviderLiteral = "openai"
    resolved_api_key: str = ""
    resolved_base_url: str = ""
    resolved_model: str = ""
    resolved_stream: bool = False

    @model_validator(mode="after")
    def _resolve_provider_and_defaults(self) -> Settings:
        raw_api_key = (
            self.LLM_API_KEY.strip()
            or self.ELENJICAL_API_KEY.strip()
            or self.SPARK_API_KEY.strip()
        )
        raw_base_url = self.LLM_BASE_URL.strip() or self.ELENJICAL_API_URL.strip()
        raw_model = self.LLM_MODEL.strip()

        spark_detected = self._is_spark_detected(
            api_key=raw_api_key,
            base_url=raw_base_url,
            model=raw_model,
        )

        if self.LLM_PROVIDER == "auto":
            provider: ResolvedProviderLiteral = "spark" if spark_detected else "openai"
        else:
            provider = self.LLM_PROVIDER

        # Strip elenjical/ prefix from model names automatically
        if raw_model.lower().startswith("elenjical/"):
            raw_model = raw_model[len("elenjical/") :]

        # Apply provider-specific defaults
        if provider == "spark":
            base_url = normalize_base_url(raw_base_url or SPARK_DEFAULT_BASE_URL)
            model = raw_model or SPARK_DEFAULT_MODEL
        elif provider == "gemini":
            base_url = normalize_base_url(raw_base_url or GEMINI_DEFAULT_BASE_URL)
            model = raw_model or GEMINI_DEFAULT_MODEL
        elif provider == "groq":
            base_url = normalize_base_url(raw_base_url or GROQ_DEFAULT_BASE_URL)
            model = raw_model or GROQ_DEFAULT_MODEL
        else:
            base_url = normalize_base_url(raw_base_url or OPENAI_DEFAULT_BASE_URL)
            model = raw_model or OPENAI_DEFAULT_MODEL

        stream = provider == "spark" if self.LLM_STREAM == "auto" else self.LLM_STREAM == "true"

        self.LLM_API_KEY = raw_api_key
        self.LLM_BASE_URL = base_url
        self.LLM_MODEL = model

        self.resolved_provider = provider
        self.resolved_api_key = raw_api_key
        self.resolved_base_url = base_url
        self.resolved_model = model
        self.resolved_stream = stream
        return self

    def _is_spark_detected(self, api_key: str, base_url: str, model: str) -> bool:
        """Return True if any Spark by Elenjical signal is present."""
        if api_key.startswith("ej_"):
            return True
        if self.ELENJICAL_API_KEY.strip() or self.SPARK_API_KEY.strip():
            return True
        lower_url = base_url.lower()
        if (
            "spark.elenjical" in lower_url
            or "appproxyspark-elenjicalsolutions.msappproxy.net" in lower_url
        ):
            return True
        lower_model = model.lower()
        return lower_model.startswith("ornith") or lower_model.startswith("elenjical/")

    @property
    def is_spark(self) -> bool:
        return self.resolved_provider == "spark"


def get_settings() -> Settings:
    """Instantiate and return application settings."""
    return Settings()
