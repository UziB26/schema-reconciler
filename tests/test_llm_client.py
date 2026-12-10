"""Unit tests for Spark auto-detection, SSE reassembly, and 35B JSON extraction/repair."""

from __future__ import annotations

from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import BaseModel

from app.config import SPARK_DEFAULT_BASE_URL, SPARK_DEFAULT_MODEL, Settings
from app.llm_client import AsyncLLMClient, extract_json_object, reassemble_stream


class _SampleOutput(BaseModel):
    status: str
    score: int


def test_spark_auto_detection_variants(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "LLM_PROVIDER",
        "LLM_API_KEY",
        "LLM_BASE_URL",
        "LLM_MODEL",
        "LLM_STREAM",
        "ELENJICAL_API_KEY",
        "SPARK_API_KEY",
        "ELENJICAL_API_URL",
    ):
        monkeypatch.delenv(var, raising=False)

    # 1. ej_ API key triggers Spark + default URL/model + stream=True
    s1 = Settings(_env_file=None, LLM_API_KEY="ej_live_abc123")
    assert s1.resolved_provider == "spark"
    assert s1.resolved_base_url == SPARK_DEFAULT_BASE_URL
    assert s1.resolved_model == SPARK_DEFAULT_MODEL
    assert s1.resolved_stream is True

    # 2. ELENJICAL_API_KEY fallback + URL normalization appends /v1
    s2 = Settings(
        _env_file=None,
        ELENJICAL_API_KEY="secret_key",
        ELENJICAL_API_URL="https://spark.elenjical.example.com/",
    )
    assert s2.resolved_provider == "spark"
    assert s2.resolved_api_key == "secret_key"
    assert s2.resolved_base_url == "https://spark.elenjical.example.com/v1"
    assert s2.resolved_stream is True

    # 3. elenjical/ prefix stripped from model name
    s3 = Settings(_env_file=None, LLM_MODEL="elenjical/ornith-1.5-35b")
    assert s3.resolved_provider == "spark"
    assert s3.resolved_model == "ornith-1.5-35b"

    # 4. Non-spark defaults to openai with stream=False when auto
    s4 = Settings(_env_file=None, LLM_API_KEY="sk-openai-test", LLM_MODEL="gpt-4o-mini")
    assert s4.resolved_provider == "openai"
    assert s4.resolved_stream is False


def test_spark_attribution_headers() -> None:
    cfg = Settings(_env_file=None, LLM_API_KEY="ej_test_key")
    client = AsyncLLMClient(cfg, trace_id="trace-1234", client=SimpleNamespace())  # type: ignore[arg-type]
    headers = client.build_spark_headers("analyze")

    assert headers["X-Elenjical-Client"] == "schema-reconciler"
    assert headers["X-Elenjical-Prompt"] == "schema-reconciler:analyze"
    assert headers["X-Elenjical-Prompt-Version"] == "1.0.0"
    assert headers["X-Elenjical-Trace"] == "trace-1234"


@pytest.mark.asyncio
async def test_sse_stream_reassembly() -> None:
    chunks = [
        SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(content=None, reasoning_content="Checking decimal scale...")
                )
            ],
            usage=None,
        ),
        SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(content='{"status": "ok", ', reasoning_content=None)
                )
            ],
            usage=None,
        ),
        SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(content='"score": 99}', reasoning_content=None)
                )
            ],
            usage=SimpleNamespace(prompt_tokens=120, completion_tokens=30, total_tokens=150),
        ),
    ]

    async def fake_stream() -> AsyncIterator[Any]:
        for ch in chunks:
            yield ch

    result = await reassemble_stream(fake_stream())
    assert result.content == '{"status": "ok", "score": 99}'
    assert result.reasoning_content == "Checking decimal scale..."
    assert result.prompt_tokens == 120
    assert result.completion_tokens == 30
    assert result.total_tokens == 150


def test_extract_json_reverse_fenced_and_raw_decode() -> None:
    # Multiple fenced blocks: must pick the final valid block
    multi_block = (
        "Draft example:\n```json\n{\"status\": \"draft\", \"score\": 1}\n```\n"
        "Final answer:\n```json\n{\"status\": \"final\", \"score\": 42}\n```"
    )
    assert extract_json_object(multi_block) == {"status": "final", "score": 42}

    # Unfenced prose wrapping a raw JSON object
    prose_wrapped = 'Sure! Here is the structured output: {"status": "ready", "score": 7} Done.'
    assert extract_json_object(prose_wrapped) == {"status": "ready", "score": 7}


@pytest.mark.asyncio
async def test_complete_structured_performs_format_repair_retry() -> None:
    cfg = Settings(_env_file=None, LLM_API_KEY="ej_key", LLM_STREAM="false")

    responses = [
        SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="NOT VALID JSON AT ALL"))],
            usage=SimpleNamespace(prompt_tokens=50, completion_tokens=10, total_tokens=60),
        ),
        SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content='```json\n{"status": "repaired", "score": 100}\n```')
                )
            ],
            usage=SimpleNamespace(prompt_tokens=80, completion_tokens=20, total_tokens=100),
        ),
    ]
    call_count = 0

    async def fake_create(**kwargs: Any) -> Any:
        nonlocal call_count
        resp = responses[call_count]
        call_count += 1
        return resp

    fake_openai = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=fake_create)),
    )
    client = AsyncLLMClient(cfg, client=fake_openai)  # type: ignore[arg-type]

    parsed, tokens = await client.complete_structured(
        stage="analyze",
        system_prompt="Return JSON.",
        user_prompt="Test",
        response_model=_SampleOutput,
    )
    assert call_count == 2
    assert parsed == _SampleOutput(status="repaired", score=100)
    assert tokens == 160


@pytest.mark.asyncio
async def test_real_async_llm_client_instantiation() -> None:
    cfg = Settings(_env_file=None, LLM_API_KEY="ej_test_real_init")
    client = AsyncLLMClient(cfg)
    assert client.config.resolved_provider == "spark"
    assert client.config.resolved_stream is True
    await client.close()

