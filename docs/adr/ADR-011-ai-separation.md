# ADR-011 — Separation of the AI Layer

**Status:** Accepted
**Date:** 2026-12-04
**Deciders:** Principal Backend Engineer, Financial Systems Engineer, ML Engineer

## Context

LEDGERCORE is a deterministic financial core: every posted journal is balanced,
every balance is reconstructible, every mutation is auditable and enforced by
database transactions. Adding machine learning creates an obvious temptation:
let the model influence the money path so it can "prevent fraud".

That temptation must be refused. A model is a probabilistic artefact that can be
retrained, replaced, or fail. If a transaction's ledger effect depended on it, the
books would depend on a file.

## Decision

The intelligence layer is a **separate bounded context** with a one-directional
relationship to the core.

1. **No write path.** The AI layer reads the core through `contracts.py` /
   `adapters.py` (SELECT only) and writes only to `ai_*` tables.
2. **No ledger imports.** No AI module imports `LedgerService`,
   `TransactionService`, `ReversalService` or `PaymentService`.
3. **Asynchronous observation.** Intelligence consumes outbox events; it is never
   inside the business transaction.
4. **Advisory authority.** AI output informs a deterministic policy and a human,
   and never authorises a financial action.
5. **Off by default.** `ai_enabled=false` out of the box.

## Consequences

**Positive**

* A model failure cannot roll back, block or corrupt a payment.
* Retraining never touches historical records.
* The core remains explainable entirely by deterministic rules — a regulatory
  requirement in any real deployment.
* The boundary is a clean extraction seam if the layer is ever separated.

**Negative**

* Duplicated read logic: projections in `contracts.py` must be maintained as the
  core schema evolves.
* An extra hop means intelligence lags the transaction by the worker interval.
* More code: an adapter layer exists only to enforce the boundary.

**Neutral**

* The layer lives in the same deployable, so there is no network hop or serialisation
  cost — only a conceptual and import-level boundary.

## Enforcement

| Mechanism | Where |
| --- | --- |
| Source inspection | `test_ai_services_never_import_the_ledger_write_path` |
| Write absence | `test_ai_reader_is_select_only` |
| Behavioural proof | `test_scoring_never_mutates_core_tables` |
| Tool permissions | `test_all_tools_are_read_only_by_permission` |

## Alternatives considered

| Alternative | Rejected because |
| --- | --- |
| Model scores inline in the transfer transaction | A model timeout would roll back a valid payment |
| AI writes risk flags that block transactions | Makes the ledger depend on a retrainable artefact |
| Separate microservice from day one | Network hop and operational overhead with no isolation benefit at this scale |
| AI as a plugin inside the transaction service | Same coupling with less clarity |

## Related

* [ADR-013 Asynchronous AI processing](ADR-013-async-ai-processing.md)
* [AI_ARCHITECTURE](../ai/AI_ARCHITECTURE.md)
