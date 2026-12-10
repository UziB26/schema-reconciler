"""Async SSE-enabled LLM client with Spark by Elenjical telemetry and JSON repair."""

from __future__ import annotations

import asyncio
import json
import random
import re
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any, TypeVar

import httpx
from openai import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    AsyncOpenAI,
    InternalServerError,
    RateLimitError,
)
from pydantic import BaseModel, ValidationError

from app.config import Settings

T = TypeVar("T", bound=BaseModel)

PROMPT_VERSION = "1.0.0"
CLIENT_NAME = "schema-reconciler"

FENCED_BLOCK_RE = re.compile(r"```(?:json)?\s*\n?(.*?)```", re.DOTALL | re.IGNORECASE)


@dataclass
class LLMResponse:
    """Reassembled LLM completion payload and token accounting."""

    content: str
    reasoning_content: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


def extract_json_object(raw_text: str) -> dict[str, Any]:
    """Extract a JSON object from LLM output tuned for 35B models.

    Strategy:
    1. Scan fenced code blocks in reverse order (last block is typically the final answer).
    2. Try direct JSON parsing of the stripped response.
    3. Use json.JSONDecoder().raw_decode scanning from '{' positions (preferring valid objects).
    """
    text = raw_text.strip()
    if not text:
        raise ValueError("Empty LLM response; expected JSON object.")

    decoder = json.JSONDecoder()

    # 1. Reverse fenced-block scan
    blocks = FENCED_BLOCK_RE.findall(text)
    for block in reversed(blocks):
        candidate = block.strip()
        if not candidate:
            continue
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            idx = candidate.find("{")
            if idx != -1:
                try:
                    parsed, _ = decoder.raw_decode(candidate, idx)
                    if isinstance(parsed, dict):
                        return parsed
                except json.JSONDecodeError:
                    continue

    # 2. Direct full-string parse
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    # 3. Scan '{' positions with JSONDecoder.raw_decode (reverse first, then forward)
    brace_positions = [i for i, ch in enumerate(text) if ch == "{"]
    valid_objects: list[tuple[int, dict[str, Any]]] = []
    for pos in brace_positions:
        try:
            obj, end_pos = decoder.raw_decode(text, pos)
            if isinstance(obj, dict):
                valid_objects.append((end_pos - pos, obj))
        except json.JSONDecodeError:
            continue

    if valid_objects:
        # Prefer the largest valid top-level JSON object (avoids returning nested fragments)
        valid_objects.sort(key=lambda item: item[0], reverse=True)
        return valid_objects[0][1]

    raise ValueError(f"Could not extract a valid JSON object from LLM output: {text[:240]!r}")


async def reassemble_stream(stream: AsyncIterator[Any]) -> LLMResponse:
    """Consume an OpenAI-compatible SSE async chunk stream and reassemble content/usage."""
    content_parts: list[str] = []
    reasoning_parts: list[str] = []
    prompt_tokens = 0
    completion_tokens = 0
    total_tokens = 0

    async for chunk in stream:
        usage = getattr(chunk, "usage", None)
        if usage is not None:
            prompt_tokens = getattr(usage, "prompt_tokens", None) or prompt_tokens
            completion_tokens = getattr(usage, "completion_tokens", None) or completion_tokens
            total_tokens = getattr(usage, "total_tokens", None) or total_tokens

        choices = getattr(chunk, "choices", None) or []
        if not choices:
            continue
        delta = getattr(choices[0], "delta", None)
        if delta is None:
            continue

        piece = getattr(delta, "content", None)
        if isinstance(piece, str) and piece:
            content_parts.append(piece)

        reasoning = getattr(delta, "reasoning_content", None)
        if reasoning is None:
            extra = getattr(delta, "model_extra", None)
            if isinstance(extra, dict):
                reasoning = extra.get("reasoning_content")
        if isinstance(reasoning, str) and reasoning:
            reasoning_parts.append(reasoning)

    if total_tokens == 0 and (prompt_tokens or completion_tokens):
        total_tokens = prompt_tokens + completion_tokens

    return LLMResponse(
        content="".join(content_parts),
        reasoning_content="".join(reasoning_parts),
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
    )


def _extract_retry_after(exc: Exception) -> float | None:
    response = getattr(exc, "response", None)
    if response is None:
        return None
    headers = getattr(response, "headers", None)
    if not headers:
        return None
    retry_after = headers.get("retry-after") or headers.get("Retry-After")
    if retry_after is None:
        return None
    try:
        return max(0.0, float(retry_after))
    except (TypeError, ValueError):
        return None


class AsyncLLMClient:
    """Async LLM client with Spark attribution headers, SSE streaming, retry backoff, and JSON repair."""

    def __init__(
        self,
        config: Settings,
        *,
        trace_id: str | None = None,
        max_attempts: int = 4,
        base_backoff_seconds: float = 1.0,
        client: AsyncOpenAI | None = None,
    ) -> None:
        self.config = config
        self.trace_id = trace_id or str(uuid.uuid4())
        self.max_attempts = max_attempts
        self.base_backoff_seconds = base_backoff_seconds

        if client is not None:
            self._client = client
        else:
            api_key = config.resolved_api_key or "missing-api-key"
            self._client = AsyncOpenAI(
                api_key=api_key,
                base_url=config.resolved_base_url,
                timeout=httpx.Timeout(config.LLM_TIMEOUT_SECONDS),
                max_retries=0,
            )

    def build_spark_headers(self, stage: str, trace_id: str | None = None) -> dict[str, str]:
        """Build Elenjical Spark attribution and trace headers."""
        return {
            "X-Elenjical-Client": CLIENT_NAME,
            "X-Elenjical-Prompt": f"{CLIENT_NAME}:{stage}",
            "X-Elenjical-Prompt-Version": PROMPT_VERSION,
            "X-Elenjical-Trace": trace_id or self.trace_id,
        }

    async def complete(
        self,
        *,
        stage: str,
        messages: list[dict[str, str]],
        temperature: float = 0.1,
        trace_id: str | None = None,
    ) -> LLMResponse:
        """Execute a chat completion with Spark headers, optional SSE streaming, and 429/5xx backoff."""
        headers = self.build_spark_headers(stage=stage, trace_id=trace_id)
        use_stream = self.config.resolved_stream

        kwargs: dict[str, Any] = {
            "model": self.config.resolved_model,
            "messages": messages,
            "temperature": temperature,
            "stream": use_stream,
            "extra_headers": headers,
        }
        if use_stream:
            kwargs["stream_options"] = {"include_usage": True}
        if self.config.is_spark and self.config.LLM_REASONING_EFFORT:
            kwargs["extra_body"] = {"reasoning_effort": self.config.LLM_REASONING_EFFORT}

        last_error: Exception | None = None
        for attempt in range(1, self.max_attempts + 1):
            try:
                response = await self._client.chat.completions.create(**kwargs)
                if use_stream:
                    return await reassemble_stream(response)
                return self._parse_non_stream_response(response)
            except (RateLimitError, InternalServerError, APITimeoutError, APIConnectionError) as exc:
                last_error = exc
                if attempt >= self.max_attempts:
                    raise
                delay = self._compute_backoff(attempt, exc)
                await asyncio.sleep(delay)
            except APIStatusError as exc:
                last_error = exc
                status = getattr(exc, "status_code", 0)
                if status not in (429,) and status < 500:
                    raise
                if attempt >= self.max_attempts:
                    raise
                delay = self._compute_backoff(attempt, exc)
                await asyncio.sleep(delay)

        assert last_error is not None
        raise last_error

    def _compute_backoff(self, attempt: int, exc: Exception) -> float:
        retry_after = _extract_retry_after(exc)
        if retry_after is not None:
            return retry_after + random.uniform(0.05, 0.35)
        exp_delay = self.base_backoff_seconds * (2 ** (attempt - 1))
        jitter = random.uniform(0.0, exp_delay * 0.35)
        return min(30.0, exp_delay + jitter)

    @staticmethod
    def _parse_non_stream_response(response: Any) -> LLMResponse:
        choices = getattr(response, "choices", None) or []
        content = ""
        reasoning = ""
        if choices:
            message = getattr(choices[0], "message", None)
            if message is not None:
                content = getattr(message, "content", None) or ""
                reasoning = getattr(message, "reasoning_content", None) or ""
                if not reasoning:
                    extra = getattr(message, "model_extra", None)
                    if isinstance(extra, dict):
                        reasoning = str(extra.get("reasoning_content") or "")

        usage = getattr(response, "usage", None)
        prompt_tokens = getattr(usage, "prompt_tokens", 0) or 0 if usage else 0
        completion_tokens = getattr(usage, "completion_tokens", 0) or 0 if usage else 0
        total_tokens = getattr(usage, "total_tokens", 0) or (prompt_tokens + completion_tokens) if usage else 0
        return LLMResponse(
            content=content,
            reasoning_content=reasoning,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
        )

    async def complete_structured(
        self,
        *,
        stage: str,
        system_prompt: str,
        user_prompt: str,
        response_model: type[T],
        temperature: float = 0.1,
        trace_id: str | None = None,
    ) -> tuple[T, int]:
        """Request a JSON completion validated against a Pydantic v2 model with 1 automatic format-repair retry."""
        messages: list[dict[str, str]] = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]

        total_tokens = 0
        first_resp = await self.complete(
            stage=stage,
            messages=messages,
            temperature=temperature,
            trace_id=trace_id,
        )
        total_tokens += first_resp.total_tokens

        try:
            raw_obj = extract_json_object(first_resp.content)
            validated = response_model.model_validate(raw_obj)
            return validated, total_tokens
        except (ValueError, ValidationError) as first_err:
            # One automatic format-repair retry tuned for ornith-1.5-35b
            repair_messages = [
                *messages,
                {"role": "assistant", "content": first_resp.content},
                {
                    "role": "user",
                    "content": (
                        "Your previous response could not be parsed or failed schema validation:\n"
                        f"{first_err}\n\n"
                        "Return ONLY a single valid JSON object matching the exact schema template "
                        "provided in the system prompt. Do not include any commentary outside the JSON."
                    ),
                },
            ]
            repair_resp = await self.complete(
                stage=stage,
                messages=repair_messages,
                temperature=0.0,
                trace_id=trace_id,
            )
            total_tokens += repair_resp.total_tokens
            raw_obj = extract_json_object(repair_resp.content)
            validated = response_model.model_validate(raw_obj)
            return validated, total_tokens

    async def close(self) -> None:
        await self._client.close()
