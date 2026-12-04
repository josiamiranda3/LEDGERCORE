# ADR-020 — AI Fallback Strategy

**Status:** Accepted
**Date:** 2026-12-04
**Deciders:** Reliability Engineer, ML Engineer, Principal Backend Engineer

## Context

Every optional component in the AI layer can be missing: the model artefact, the
SHAP library, the LLM server, MLflow, the worker process. A naive implementation
turns any of those into a 500, which would make the intelligence layer less
reliable than the core it observes.

## Decision

Define an explicit fallback for **every** failure mode, and make the degradation
**visible** rather than silent.

## The degradation matrix

| Component unavailable | Behaviour | Visible as |
| --- | --- | --- |
| `ai_enabled=false` | AI endpoints return `422 ai_disabled` | Explicit error code |
| No serving model | Rules-only score | `evaluation_status=DEGRADED` |
| Model artefact missing | Load fails, rules-only | Warning log + `DEGRADED` |
| Feature contract mismatch | Load refused, rules-only | Warning log + `DEGRADED` |
| Model raises during inference | Rules-only | `DEGRADED` + `error_message` |
| SHAP raises | `FEATURE_IMPORTANCE` | `is_reliable=false` + caveat |
| No attributable features | `NONE` | `is_reliable=false` + caveat |
| Anomaly model missing | No anomaly signal | `anomaly_score=null` |
| Ollama unreachable | `NullProvider` | `provider="none"` |
| External LLM not opted in | `NullProvider` | `provider="none"` |
| LLM returns empty/invalid | Deterministic composition | `provider="none"` |
| LLM output claims an action | Replaced with deterministic answer | `guardrail_flags=["output_claim_blocked"]` |
| MLflow unavailable | No tracking run | `mlflow_run_id=null` |
| Worker not running | Events accumulate | `ai_worker_queue_depth` |
| Worker crash mid-batch | Event retried | `attempts` increments |
| Retries exhausted | Dead-lettered | `status=DEAD_LETTER` + error log |
| Forecast history insufficient | No forecast | `is_reliable=false` + reason |
| Inference timeout | Caught, degraded | `DEGRADED` + `error_message` |

## The visibility rule

**A degraded result must be distinguishable from a full one.** Three mechanisms:

1. `evaluation_status` — `COMPLETED` vs `DEGRADED` vs `FAILED`
2. `is_reliable` on explanations and forecasts
3. `provider` on copilot answers

A caller can therefore always tell whether the full machinery ran. Silently
returning a rules-only score as if it were a model score would be a lie that
propagates into every downstream decision.

## Never fail the request

```python
try:
    probabilities = loaded.predict_proba(matrix)[0]
except Exception as exc:
    outcome.evaluation_status = DEGRADED
    outcome.error_message = f"model inference failed: {type(exc).__name__}"
    logger.warning("intelligence.inference_failed", error=str(exc)[:200])
```

The scoring request still returns a result, with rules as the floor.

The same pattern guards SHAP, LLM calls, MLflow logging and model loading.

## The one place that *does* fail closed

**No degradation path can write to the core.** A fallback never falls back to
"apply the transaction anyway" or "block it to be safe". If the AI layer is
unavailable, the core proceeds exactly as if it did not exist.

That asymmetry is intentional: degrading *analysis* is acceptable; degrading
*financial control* is not.

## Consequences

**Positive**

* The core is never affected by AI availability.
* Every degraded state is observable and traceable.
* A partial outage produces reduced insight, not an outage.
* Operators can decide whether rules-only is acceptable per deployment.

**Negative**

* Rules-only scoring is materially weaker than model-assisted scoring; a caller
  that ignores `evaluation_status` will not notice.
* More code paths to test (19, all covered).
* Silent degradation is a real risk for a careless consumer, which is why the
  status field is mandatory.

**Neutral**

* Alerts still fire on high rule scores, so the safety net remains even with no
  model.

## Test coverage

Every row of the matrix above is exercised:

| Test | Covers |
| --- | --- |
| `test_score_falls_back_to_rules_without_models` | No model |
| `test_degradation_is_declared_not_faked` | SHAP unavailable |
| `test_unreachable_ollama_degrades_to_null` | LLM absent |
| `test_external_provider_requires_explicit_opt_in` | External LLM blocked |
| `test_worker_is_inert_when_ai_is_disabled` | Worker disabled |
| `test_worker_handles_missing_payloads` | Malformed event |
| `test_forecast_refuses_without_history` | Thin data |
| `test_load_rejects_a_different_feature_contract` | Contract drift |
| `test_copilot_refuses_when_disabled` | Copilot off |

## Alternatives considered

| Alternative | Rejected because |
| --- | --- |
| Fail the request when AI is unavailable | Turns an optional component into a hard dependency |
| Silent fallback | Indistinguishable degradation corrupts decisions |
| Cache the last good score | Presents stale analysis as current |
| Block transactions when scoring fails | Makes the ledger depend on a model — the exact thing ADR-011 forbids |

## Related

* [ADR-011 AI separation](ADR-011-ai-separation.md)
* [AI_OPERATIONS](../ai/AI_OPERATIONS.md)
* [AI_ARCHITECTURE](../ai/AI_ARCHITECTURE.md)
