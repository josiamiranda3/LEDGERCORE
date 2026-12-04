"""Copilot conversation service: intent → tools → grounded answer.

Flow:

1. Persist the user message (with guardrail screening).
2. Select tools from intent (deterministic) — the LLM is *optional*.
3. Execute tools under the caller's permissions and tenant.
4. Build an answer: the LLM's prose when available, otherwise a deterministic
   composition of the tool results.
5. Screen the output; refuse anything claiming a financial action happened.
6. Persist the assistant message with citations and tool audit rows.

The deterministic path is first-class: with ``NullProvider`` the copilot still
answers real questions with real numbers.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ledgercore.config import Settings, get_settings
from ledgercore.modules.intelligence.contracts import CoreDataReader
from ledgercore.modules.intelligence.copilot.guardrails import (
    SYSTEM_PROMPT,
    detect_injection,
    fence_untrusted,
    screen_arguments,
    screen_output,
)
from ledgercore.modules.intelligence.copilot.llm import (
    LLMMessage,
    LLMProvider,
    build_provider,
)
from ledgercore.modules.intelligence.copilot.tools import (
    CopilotToolRegistry,
    ToolResult,
)
from ledgercore.modules.intelligence.models import (
    AIConversation,
    AIMessage,
    ConversationStatus,
)
from ledgercore.shared.exceptions import NotFoundError, ValidationError
from ledgercore.shared.observability.logging import get_logger
from ledgercore.shared.observability.metrics import metrics

logger = get_logger("intelligence.copilot")

#: Deterministic intent → tools mapping. No LLM is needed for routing.
INTENT_RULES: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    (("fraude", "fraud", "suspeit", "suspicious", "alerta", "alert"), ("get_risk_alerts",)),
    (
        ("reconcilia", "reconcil", "diverg", "mismatch", "exception"),
        ("get_reconciliation_status",),
    ),
    (
        ("previs", "forecast", "proje", "projection"),
        ("get_forecast_summary",),
    ),
    (
        ("indicador", "indicator", "volume", "kpi", "métrica", "metric"),
        ("get_financial_indicators", "get_transaction_summary"),
    ),
    (
        ("transaç", "transac", "movimenta", "movement", "volume"),
        ("get_transaction_summary",),
    ),
    (
        ("conta", "account", "atividade", "activity", "comportament", "behavio"),
        ("get_account_activity_summary",),
    ),
    (
        ("explica", "explain", "por que", "porque", "why"),
        ("explain_transaction_risk",),
    ),
    (
        ("modelo", "model", "desempenho", "performance", "acurac", "accuracy"),
        ("get_model_performance",),
    ),
)

DEFAULT_TOOLS: tuple[str, ...] = ("get_transaction_summary", "get_financial_indicators")


@dataclass(slots=True)
class CopilotAnswer:
    conversation_id: uuid.UUID
    message_id: uuid.UUID
    content: str
    tool_results: list[ToolResult] = field(default_factory=list)
    citations: list[dict[str, Any]] = field(default_factory=list)
    provider: str = "none"
    model: str = "deterministic"
    latency_ms: int = 0
    guardrail_flags: list[str] = field(default_factory=list)
    total_tool_calls: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "conversation_id": str(self.conversation_id),
            "message_id": str(self.message_id),
            "content": self.content,
            "provider": self.provider,
            "model": self.model,
            "latency_ms": self.latency_ms,
            "citations": self.citations,
            "tool_results": [r.as_dict() for r in self.tool_results],
            "guardrail_flags": self.guardrail_flags,
            "total_tool_calls": self.total_tool_calls,
            "disclaimer": (
                "The copilot is read-only and advisory. It cannot move money or "
                "change any financial record."
            ),
        }


def select_tools(question: str, *, limit: int = 3) -> tuple[str, ...]:
    """Deterministic tool routing based on the question's vocabulary."""
    lowered = (question or "").lower()
    chosen: list[str] = []
    for keywords, tools in INTENT_RULES:
        if any(keyword in lowered for keyword in keywords):
            for tool in tools:
                if tool not in chosen:
                    chosen.append(tool)
    if not chosen:
        chosen = list(DEFAULT_TOOLS)
    return tuple(chosen[:limit])


class CopilotService:
    """Conversational intelligence over the tenant's own data."""

    def __init__(self, session: Session, settings: Settings | None = None) -> None:
        self.session = session
        self.settings = settings or get_settings()
        self.registry = CopilotToolRegistry(session, self.settings)

    # ------------------------------------------------------------ conversations
    def create_conversation(
        self,
        *,
        organization_id: uuid.UUID,
        user_id: uuid.UUID | None,
        title: str | None = None,
    ) -> AIConversation:
        if not self.settings.ai_copilot_enabled:
            raise ValidationError(
                "the copilot is disabled; set ai_copilot_enabled to use it",
                code="copilot_disabled",
            )
        provider = build_provider(self.settings)
        conversation = AIConversation(
            organization_id=organization_id,
            user_id=user_id,
            title=(title or "New conversation")[:200],
            status=ConversationStatus.ACTIVE.value,
            provider=provider.name,
            model_name=getattr(provider, "model", "deterministic") or "deterministic",
        )
        self.session.add(conversation)
        self.session.flush()
        return conversation

    def get_conversation(
        self, *, organization_id: uuid.UUID, conversation_id: uuid.UUID
    ) -> AIConversation:
        conversation = self.session.get(AIConversation, conversation_id)
        if conversation is None or conversation.organization_id != organization_id:
            raise NotFoundError(f"conversation {conversation_id} not found")
        return conversation

    def list_conversations(
        self, *, organization_id: uuid.UUID, limit: int = 25, offset: int = 0
    ) -> tuple[list[AIConversation], int]:
        total = self.session.execute(
            select(func.count(AIConversation.id)).where(
                AIConversation.organization_id == organization_id
            )
        ).scalar_one()
        rows = list(
            self.session.execute(
                select(AIConversation)
                .where(AIConversation.organization_id == organization_id)
                .order_by(AIConversation.created_at.desc())
                .limit(limit)
                .offset(offset)
            ).scalars()
        )
        return rows, int(total)

    def messages(self, conversation_id: uuid.UUID) -> list[AIMessage]:
        return list(
            self.session.execute(
                select(AIMessage)
                .where(AIMessage.conversation_id == conversation_id)
                .order_by(AIMessage.sequence)
            ).scalars()
        )

    # ------------------------------------------------------------------ ask
    def ask(
        self,
        *,
        organization_id: uuid.UUID,
        conversation_id: uuid.UUID,
        question: str,
        reader: CoreDataReader,
        permissions: frozenset[str] | set[str],
        actor_id: uuid.UUID | None = None,
        correlation_id: str | None = None,
    ) -> CopilotAnswer:
        if not self.settings.ai_copilot_enabled:
            raise ValidationError(
                "the copilot is disabled; set ai_copilot_enabled to use it",
                code="copilot_disabled",
            )
        if not question or not question.strip():
            raise ValidationError("question must not be empty", code="empty_question")
        if len(question) > self.settings.ai_copilot_max_message_chars:
            raise ValidationError(
                f"question exceeds {self.settings.ai_copilot_max_message_chars} characters",
                code="question_too_long",
            )

        started = time.perf_counter()
        conversation = self.get_conversation(
            organization_id=organization_id, conversation_id=conversation_id
        )
        guardrail_flags: list[str] = []

        # ---- persist the user turn (with injection screening)
        user_text = question.strip()
        verdict = detect_injection(user_text)
        if verdict.suspicious:
            guardrail_flags.append("user_input_injection_pattern")
        sequence = self._next_sequence(conversation)
        self.session.add(
            AIMessage(
                conversation_id=conversation.id,
                sequence=sequence,
                role="user",
                content=user_text[: self.settings.ai_copilot_max_message_chars],
                guardrail_flags=guardrail_flags or None,
                correlation_id=correlation_id,
            )
        )
        self.session.flush()

        # ---- choose and run tools
        tool_names = select_tools(user_text, limit=self.settings.ai_copilot_max_tool_calls)
        tool_results: list[ToolResult] = []
        for name in tool_names:
            result = self.registry.execute(
                tool_name=name,
                raw_arguments=_default_arguments(name, user_text),
                organization_id=organization_id,
                reader=reader,
                permissions=permissions,
                actor_id=actor_id,
                conversation_id=conversation.id,
            )
            tool_results.append(result)

        # ---- attempt LLM prose (optional)
        provider = build_provider(self.settings)
        provider_name = provider.name
        model_name = getattr(provider, "model", "deterministic") or "deterministic"
        content = ""
        if provider.name != "none" and provider.is_available():
            try:
                content = self._ask_llm(provider, user_text, tool_results)
            except Exception as exc:
                logger.warning("copilot.llm_failed", error=str(exc)[:200])
                guardrail_flags.append("llm_unavailable")
                content = ""

        if not content.strip():
            content = self._compose_deterministic(user_text, tool_results)
            provider_name = "none"
            model_name = "deterministic"

        # ---- screen the output
        safe, violations = screen_output(content)
        if not safe:
            guardrail_flags.append("output_claim_blocked")
            logger.warning("copilot.unsafe_output_blocked", violations=violations[:3])
            content = (
                "I cannot confirm that any financial action was taken, because I have "
                "read-only access and cannot perform one. Here is what the data shows:\n\n"
                + self._compose_deterministic(user_text, tool_results)
            )

        citations = [
            {"source": r.citation or f"tool:{r.tool}", "tool": r.tool, "success": r.success}
            for r in tool_results
            if r.success
        ]

        latency_ms = int((time.perf_counter() - started) * 1000)
        sequence += 1
        assistant = AIMessage(
            conversation_id=conversation.id,
            sequence=sequence,
            role="assistant",
            content=content[:20000],
            tool_calls=[{"tool": r.tool, "success": r.success} for r in tool_results],
            citations=citations or None,
            provider=provider_name,
            model_name=model_name,
            latency_ms=latency_ms,
            guardrail_flags=guardrail_flags or None,
            correlation_id=correlation_id,
        )
        self.session.add(assistant)

        conversation.message_count = sequence
        conversation.last_message_at = datetime.now(UTC)
        conversation.provider = provider_name
        conversation.model_name = model_name
        if conversation.message_count <= 2:
            conversation.title = user_text[:120]
        self.session.flush()

        metrics.ai_copilot_requests_total.labels(outcome="ok").inc()
        return CopilotAnswer(
            conversation_id=conversation.id,
            message_id=assistant.id,
            content=content,
            tool_results=tool_results,
            citations=citations,
            provider=provider_name,
            model=model_name,
            latency_ms=latency_ms,
            guardrail_flags=guardrail_flags,
            total_tool_calls=len(tool_results),
        )

    # ------------------------------------------------------------- internals
    def _next_sequence(self, conversation: AIConversation) -> int:
        current = self.session.execute(
            select(func.max(AIMessage.sequence)).where(
                AIMessage.conversation_id == conversation.id
            )
        ).scalar_one()
        return int(current or 0) + 1

    def _ask_llm(
        self, provider: LLMProvider, question: str, results: list[ToolResult]
    ) -> str:
        """Ask the LLM, fencing all tool data as untrusted."""
        if len(results) > self.settings.ai_copilot_max_tool_calls:
            results = results[: self.settings.ai_copilot_max_tool_calls]

        data_blocks = []
        for result in results:
            if not result.success:
                continue
            payload = _compact(result.data)
            data_blocks.append(
                f"Tool: {result.tool}\n{fence_untrusted(payload)}"
            )
        context = "\n\n".join(data_blocks) if data_blocks else "No tool returned data."

        messages = [
            LLMMessage(role="system", content=SYSTEM_PROMPT),
            LLMMessage(
                role="user",
                content=(
                    f"Question: {fence_untrusted(question)}\n\n"
                    f"Tool results:\n{context}\n\n"
                    "Answer using only these tool results. If they do not contain the "
                    "answer, say so explicitly."
                ),
            ),
        ]
        response = provider.complete(
            messages,
            temperature=self.settings.ai_llm_temperature,
            max_tokens=self.settings.ai_llm_max_tokens,
        )
        if response.tool_calls:
            # The provider proposed further tool calls; this runtime executes no
            # tool outside the deterministic selection, so they are ignored.
            check = screen_arguments(
                {call.name: str(call.arguments) for call in response.tool_calls}
            )
            if check.suspicious:
                logger.warning("copilot.tool_call_suspicious", notes=check.notes[:3])
        return response.content

    def _compose_deterministic(self, question: str, results: list[ToolResult]) -> str:
        """Grounded answer with no LLM: numbers straight from tool results."""
        usable = [r for r in results if r.success and r.data]
        if not usable:
            failures = [r for r in results if not r.success]
            if failures:
                reasons = "; ".join(f"{r.tool}: {r.error}" for r in failures[:3])
                return (
                    "I could not retrieve the data needed to answer that. "
                    f"Details: {reasons}. No figures are provided rather than guessing."
                )
            return (
                "I do not have enough information to answer that. Try asking about "
                "transactions, risk alerts, reconciliation, forecasts or indicators."
            )

        lines: list[str] = []
        for result in usable:
            lines.append(f"**{result.tool.replace('_', ' ').title()}**")
            lines.extend(_describe(result))
            lines.append("")
        lines.append(
            "_Source: " + ", ".join(r.tool for r in usable) + ". Read-only data._"
        )
        return "\n".join(lines)


def _default_arguments(tool_name: str, question: str) -> dict[str, Any]:
    """Conservative defaults; the tool schemas bound every value."""
    lowered = question.lower()
    if tool_name in ("get_transaction_summary", "get_risk_alerts"):
        return {"days": 7}
    if tool_name == "get_financial_indicators":
        return {"days": 30}
    if tool_name == "get_reconciliation_status":
        return {"limit": 20}
    if tool_name == "get_account_activity_summary":
        window = "7d" if "7" in lowered or "semana" in lowered else "24h"
        return {"window": window}
    if tool_name == "get_forecast_summary":
        return {"limit": 5}
    if tool_name == "get_model_performance":
        return {}
    if tool_name == "explain_transaction_risk":
        return {}
    return {}


def _compact(data: dict[str, Any], *, max_items: int = 10) -> str:
    """Bound tool payloads before they reach a prompt."""
    import json

    trimmed: dict[str, Any] = {}
    for key, value in data.items():
        if isinstance(value, list) and len(value) > max_items:
            trimmed[key] = value[:max_items]
            trimmed[f"{key}_truncated"] = len(value) - max_items
        else:
            trimmed[key] = value
    return json.dumps(trimmed, default=str, ensure_ascii=False, indent=2)


def _describe(result: ToolResult) -> list[str]:
    """Render a tool result as human-readable bullet lines."""
    lines: list[str] = []
    data = result.data
    if result.tool == "get_transaction_summary":
        lines.append(
            f"- {data.get('transaction_count', 0)} transactions over "
            f"{data.get('period_days', 0)} day(s)"
        )
        by_currency = data.get("volume_by_currency") or {}
        for currency, volume in by_currency.items():
            lines.append(f"- Volume in {currency}: {volume}")
        if data.get("failure_rate"):
            lines.append(f"- Failure rate: {data['failure_rate']:.1%}")
    elif result.tool == "get_risk_alerts":
        lines.append(f"- {data.get('alert_count', 0)} alert(s) in the period")
        by_severity = data.get("by_severity") or {}
        for severity, count in by_severity.items():
            lines.append(f"- {severity}: {count}")
        for alert in (data.get("alerts") or [])[:5]:
            lines.append(
                f"- {alert['severity']} (score {alert['score']}): {alert['title']}"
            )
    elif result.tool == "get_reconciliation_status":
        lines.append(f"- {data.get('open_exceptions', 0)} open exception(s)")
        for status, count in (data.get("by_status") or {}).items():
            lines.append(f"- {status}: {count}")
    elif result.tool == "get_account_activity_summary":
        lines.append(f"- {data.get('profile_count', 0)} profile(s) for window {data.get('window')}")
        for profile in (data.get("profiles") or [])[:5]:
            lines.append(
                f"- Account {profile['account_id'][:8]}…: {profile['transaction_count']} tx, "
                f"volume {profile['total_volume']}"
            )
    elif result.tool == "get_forecast_summary":
        lines.append(f"- {data.get('forecast_count', 0)} forecast(s) available")
        for forecast in (data.get("forecasts") or [])[:3]:
            lines.append(
                f"- {forecast['indicator']}: predicted {forecast['total_predicted']} "
                f"over {forecast['horizon_days']} day(s) using {forecast['algorithm']}"
            )
    elif result.tool == "get_financial_indicators":
        lines.append(f"- Total volume ({data.get('currency')}): {data.get('total_volume')}")
        lines.append(f"- Transactions: {data.get('total_transactions')}")
        lines.append(f"- Average daily volume: {data.get('average_daily_volume')}")
    elif result.tool == "explain_transaction_risk":
        if not data.get("available"):
            lines.append(f"- {data.get('note')}")
        else:
            lines.append(f"- Score {data.get('score')} ({data.get('risk_category')})")
            lines.append(f"- Summary: {data.get('summary')}")
            for feature in (data.get("top_features") or [])[:4]:
                lines.append(
                    f"- {feature.get('label')}: {feature.get('direction')} the score"
                )
    elif result.tool == "get_model_performance":
        for model in (data.get("models") or [])[:5]:
            lines.append(
                f"- {model['model_code']} v{model['version']} ({model['status']}): "
                f"{model.get('metrics')}"
            )
    if not lines:
        lines.append("- No summary available for this result.")
    return lines


__all__ = [
    "DEFAULT_TOOLS",
    "INTENT_RULES",
    "CopilotAnswer",
    "CopilotService",
    "select_tools",
]
