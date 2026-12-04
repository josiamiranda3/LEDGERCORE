# ADR-018 — LLM and Controlled Tools

**Status:** Accepted
**Date:** 2026-12-04
**Deciders:** AI Engineer, Security Engineer, Principal Backend Engineer

## Context

Users want to ask questions in natural language: "which transactions looked
suspicious last week?", "why was this one flagged?". A language model can compose
that answer fluently — and can also be manipulated, hallucinate, or be talked into
calling something it should not.

## Decision

Build a copilot whose capabilities are **tool calls against a closed, typed,
read-only registry**, and whose language model is **optional**.

### The closed tool set

Eight tools, each with a Pydantic argument model and a `*:read` permission:

`get_transaction_summary`, `get_risk_alerts`, `get_reconciliation_status`,
`get_account_activity_summary`, `get_forecast_summary`,
`get_financial_indicators`, `explain_transaction_risk`, `get_model_performance`.

There is no tool that writes. Not disabled — absent.

### Deterministic routing

Tool selection is keyword-based, not model-based:

```python
INTENT_RULES = (
    (("fraude", "fraud", "suspeit", "suspicious", "alerta", "alert"), ("get_risk_alerts",)),
    ...
)
```

Reasons: it works with no LLM, it is auditable, and it cannot be manipulated by a
prompt injection because it is not a model.

### Optional LLM

| Provider | Default |
| --- | --- |
| `NullProvider` | **Yes** — deterministic composition from tool results |
| `OllamaProvider` | Opt-in, local |
| `OpenAICompatibleProvider` | Opt-in **and** `ai_copilot_allow_external_llm=true` |

A misconfigured or unreachable provider degrades to `NullProvider` rather than
failing the request.

### Prompt-injection defence

Layered, with capability denial as the primary control:

1. No write tool exists.
2. Retrieved data is fenced in `<untrusted_data>` tags.
3. Fence tokens are stripped from data so it cannot escape its envelope.
4. Twelve regex families detect known phrasings.
5. Output is screened for claims of financial action.

## Consequences

**Positive**

* The copilot is useful with no LLM installed at all.
* A fully successful injection achieves nothing financial.
* Every tool call is audited with its arguments and permission check.
* Answers are grounded: numbers come from tool results, with citations.

**Negative**

* Deterministic routing can mis-select a tool for unusual phrasing.
* The deterministic answer is terse compared to generated prose.
* Twelve regexes are a heuristic; they will miss rephrased attacks.
* No multi-turn reasoning over previous tool results.

**Neutral**

* The answer quality with an LLM depends on the model, which the project does not
  control.

## RAG: considered and rejected

Retrieval-augmented generation would let the copilot answer policy questions from
documents. It was **not implemented**, for concrete reasons:

1. The document set is small enough to fit in a prompt context without retrieval.
2. It requires an embedding model, a vector store and a re-indexing pipeline —
   real infrastructure — for a benefit that appears only at a much larger corpus.
3. The tools already provide the structured facts; RAG would help with narrative
   policy, which this project does not have.

`sentence-transformers` is installed and `ai_embeddings_enabled` exists, but no
retrieval path is wired. Claiming RAG without it would be exactly the kind of
overstatement this project avoids.

## Alternatives considered

| Alternative | Rejected because |
| --- | --- |
| Text-to-SQL | Unbounded capability; a prompt injection becomes a data breach |
| Free-form agent with a generic tool runner | Every added capability is a new attack surface |
| LLM-driven tool routing | Fails with no LLM, and is manipulable |
| RAG over all documentation | Infrastructure without a demonstrated need |
| External LLM by default | Sends tenant data to a third party without explicit consent |

## The design principle

> Give the model the **narrowest** capability that answers the question, and
> prefer removing capability over guarding it.

A guard can be bypassed. An absent function cannot.

## Related

* [AI_COPILOT](../ai/AI_COPILOT.md)
* [AI_SECURITY](../ai/AI_SECURITY.md)
* [ADR-020 Fallback strategy](ADR-020-ai-fallback-strategy.md)
