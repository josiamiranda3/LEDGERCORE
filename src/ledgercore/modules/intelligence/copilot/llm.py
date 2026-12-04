"""LLM provider abstraction.

The copilot works through this interface only. Three implementations ship:

* ``NullProvider``  — no LLM at all. Returns a deterministic, tool-grounded
  summary. **This is the default** and keeps the whole feature usable offline.
* ``OllamaProvider`` — local HTTP inference against Ollama. Optional; requires
  the user to install and run Ollama.
* ``OpenAICompatibleProvider`` — any OpenAI-compatible endpoint the operator
  explicitly configures (never enabled by default, never with an internal base
  URL unless the operator sets it).

No provider is required for the application to start, and none is ever called
unless ``ai_copilot_enabled`` is true.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

try:  # httpx is a declared runtime dependency, but the copilot must degrade
    # rather than break the whole intelligence layer if it is missing from an
    # image. GET /ai/health calls build_provider(), so a hard import failure
    # there returned HTTP 500 for an optional capability.
    import httpx
except ModuleNotFoundError:  # pragma: no cover - exercised by container builds
    httpx = None  # type: ignore[assignment]

from ledgercore.config import Settings, get_settings
from ledgercore.shared.observability.logging import get_logger

logger = get_logger("intelligence.copilot.llm")


@dataclass(slots=True)
class LLMMessage:
    role: str  # system | user | assistant | tool
    content: str


@dataclass(slots=True)
class ToolCall:
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class LLMResponse:
    content: str
    tool_calls: list[ToolCall] = field(default_factory=list)
    provider: str = "none"
    model: str = ""
    latency_ms: int = 0
    token_usage: dict[str, int] = field(default_factory=dict)
    finish_reason: str = "stop"

    @property
    def wants_tools(self) -> bool:
        return bool(self.tool_calls)


@runtime_checkable
class LLMProvider(Protocol):
    name: str

    def is_available(self) -> bool: ...

    def complete(
        self,
        messages: list[LLMMessage],
        *,
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.0,
        max_tokens: int = 512,
    ) -> LLMResponse: ...


class NullProvider:
    """Deterministic fallback: no generation, only grounded summarisation.

    This is not a degraded mode that hides a failure — it is an explicit,
    documented provider that always works. The copilot composes its answer from
    tool results, so the user still gets real data with real citations.
    """

    name = "none"

    def is_available(self) -> bool:
        return True

    def complete(
        self,
        messages: list[LLMMessage],
        *,
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.0,
        max_tokens: int = 512,
    ) -> LLMResponse:
        return LLMResponse(
            content="",
            tool_calls=[],
            provider=self.name,
            model="deterministic",
            finish_reason="no_llm",
        )


class OllamaProvider:
    """Local Ollama inference (``/api/chat``)."""

    name = "ollama"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.base_url = settings.ai_llm_base_url.rstrip("/")
        self.model = settings.ai_llm_model or "llama3.2"

    def is_available(self) -> bool:
        if httpx is None:
            return False
        try:
            with httpx.Client(timeout=2.0) as client:
                response = client.get(f"{self.base_url}/api/tags")
                return response.status_code == 200
        except Exception:
            return False

    def complete(
        self,
        messages: list[LLMMessage],
        *,
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.0,
        max_tokens: int = 512,
    ) -> LLMResponse:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [{"role": m.role, "content": m.content} for m in messages],
            "stream": False,
            "options": {"temperature": temperature, "num_predict": max_tokens},
        }
        if tools:
            payload["tools"] = tools

        with httpx.Client(timeout=self.settings.ai_llm_timeout_seconds) as client:
            response = client.post(f"{self.base_url}/api/chat", json=payload)
            response.raise_for_status()
            body = response.json()

        message = body.get("message") or {}
        calls: list[ToolCall] = []
        for raw in message.get("tool_calls") or []:
            function = raw.get("function") or {}
            arguments = function.get("arguments")
            if isinstance(arguments, str):
                try:
                    arguments = json.loads(arguments)
                except json.JSONDecodeError:
                    arguments = {}
            if isinstance(function.get("name"), str):
                calls.append(ToolCall(name=function["name"], arguments=arguments or {}))

        return LLMResponse(
            content=str(message.get("content") or ""),
            tool_calls=calls,
            provider=self.name,
            model=self.model,
            finish_reason=str(body.get("done_reason") or "stop"),
        )


class OpenAICompatibleProvider:
    """Generic OpenAI-compatible chat completions endpoint.

    Explicitly opt-in. The operator must set ``ai_llm_base_url`` and confirm
    ``ai_copilot_allow_external_llm``; nothing is sent anywhere by default.
    """

    name = "openai_compatible"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.base_url = settings.ai_llm_base_url.rstrip("/")
        self.model = settings.ai_llm_model

    def is_available(self) -> bool:
        if not self.settings.ai_copilot_allow_external_llm:
            return False
        try:
            with httpx.Client(timeout=3.0) as client:
                response = client.get(f"{self.base_url}/models")
                return response.status_code in (200, 401, 403)
        except Exception:
            return False

    def complete(
        self,
        messages: list[LLMMessage],
        *,
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.0,
        max_tokens: int = 512,
    ) -> LLMResponse:
        if not self.settings.ai_copilot_allow_external_llm:
            raise RuntimeError(
                "external LLM usage is disabled; set ai_copilot_allow_external_llm to opt in"
            )
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [{"role": m.role, "content": m.content} for m in messages],
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        if tools:
            payload["tools"] = tools

        headers = {"Content-Type": "application/json"}
        with httpx.Client(timeout=self.settings.ai_llm_timeout_seconds) as client:
            response = client.post(f"{self.base_url}/chat/completions", json=payload, headers=headers)
            response.raise_for_status()
            body = response.json()

        choice = (body.get("choices") or [{}])[0]
        message = choice.get("message") or {}
        calls: list[ToolCall] = []
        for raw in message.get("tool_calls") or []:
            function = raw.get("function") or {}
            arguments = function.get("arguments")
            if isinstance(arguments, str):
                try:
                    arguments = json.loads(arguments)
                except json.JSONDecodeError:
                    arguments = {}
            if isinstance(function.get("name"), str):
                calls.append(ToolCall(name=function["name"], arguments=arguments or {}))

        usage = body.get("usage") or {}
        return LLMResponse(
            content=str(message.get("content") or ""),
            tool_calls=calls,
            provider=self.name,
            model=self.model,
            token_usage={
                "prompt": int(usage.get("prompt_tokens") or 0),
                "completion": int(usage.get("completion_tokens") or 0),
            },
            finish_reason=str(choice.get("finish_reason") or "stop"),
        )


def build_provider(settings: Settings | None = None) -> LLMProvider:
    """Select the configured provider, falling back to ``NullProvider``.

    A misconfigured or unreachable provider degrades to deterministic mode
    instead of failing the request (ADR-020).
    """
    settings = settings or get_settings()
    if not settings.ai_copilot_enabled:
        return NullProvider()

    choice = (settings.ai_llm_provider or "none").lower()
    if choice == "ollama":
        provider: LLMProvider = OllamaProvider(settings)
        if provider.is_available():
            return provider
        logger.warning("copilot.ollama_unavailable_falling_back")
        return NullProvider()
    if choice in ("openai", "openai_compatible"):
        provider = OpenAICompatibleProvider(settings)
        if provider.is_available():
            return provider
        logger.warning("copilot.external_llm_unavailable_falling_back")
        return NullProvider()
    return NullProvider()


__all__ = [
    "LLMMessage",
    "LLMProvider",
    "LLMResponse",
    "NullProvider",
    "OllamaProvider",
    "OpenAICompatibleProvider",
    "ToolCall",
    "build_provider",
]
