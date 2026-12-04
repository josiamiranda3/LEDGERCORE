# Architecture Decision Records

| ADR | Title | Status | Area |
| --- | --- | --- | --- |
| [001](ADR-001-modular-monolith.md) | Modular Monolith | Accepted | Core |
| [002](ADR-002-double-entry.md) | Double-Entry Accounting | Accepted | Core |
| [003](ADR-003-postgresql-source-of-truth.md) | PostgreSQL as Source of Truth | Accepted | Core |
| [004](ADR-004-decimal-money.md) | Decimal Monetary Representation | Accepted | Core |
| [005](ADR-005-idempotent-transactions.md) | Idempotent Transactions | Accepted | Core |
| [006](ADR-006-multi-currency.md) | Multi-Currency Accounting | Accepted | Core |
| [007](ADR-007-jwt-oidc.md) | JWT and OAuth2/OIDC | Accepted | Core |
| [008](ADR-008-transactional-outbox.md) | Transactional Outbox | Accepted | Core |
| [009](ADR-009-immutable-ledger.md) | Immutable Ledger | Accepted | Core |
| [010](ADR-010-balance-projection.md) | Balance Projection Strategy | Accepted | Core |
| [011](ADR-011-ai-separation.md) | Separation of the AI Layer | Accepted | AI |
| [012](ADR-012-model-registry.md) | Model Registry and Governance | Accepted | AI |
| [013](ADR-013-async-ai-processing.md) | Asynchronous AI Processing | Accepted | AI |
| [014](ADR-014-training-strategy.md) | Training Strategy and Evaluation | Accepted | AI |
| [015](ADR-015-model-selection.md) | Model Selection | Accepted | AI |
| [016](ADR-016-explainability.md) | Explainability with SHAP | Accepted | AI |
| [017](ADR-017-intelligent-reconciliation.md) | Intelligent Reconciliation | Accepted | AI |
| [018](ADR-018-llm-and-tools.md) | LLM and Controlled Tools | Accepted | AI |
| [019](ADR-019-ai-privacy.md) | Privacy and Data Minimisation | Accepted | AI |
| [020](ADR-020-ai-fallback-strategy.md) | AI Fallback Strategy | Accepted | AI |

## Format

Each record contains: context, decision, consequences (positive, negative,
neutral), alternatives considered and rejected, and compliance (where the
decision is enforced and tested).

## Dependency graph

```
CORE
ADR-001 Modular Monolith
   └── ADR-003 PostgreSQL as source of truth
          ├── ADR-002 Double-entry accounting
          │      ├── ADR-009 Immutable ledger
          │      └── ADR-010 Balance projection
          ├── ADR-004 Decimal money
          ├── ADR-005 Idempotent transactions
          ├── ADR-006 Multi-currency accounting
          │      └── ADR-017 Intelligent reconciliation (advisory layer)
          └── ADR-008 Transactional outbox
                 └── ADR-013 Asynchronous AI processing

ADR-007 JWT and OIDC (orthogonal: authentication boundary)

AI
ADR-011 AI separation                    ← the hinge for everything below
   ├── ADR-012 Model registry            governance
   ├── ADR-013 Asynchronous processing   how it observes the core
   ├── ADR-014 Training strategy         how models are produced and evaluated
   ├── ADR-015 Model selection           which algorithms, and why
   ├── ADR-016 Explainability            why SHAP, and its limits
   ├── ADR-017 Intelligent reconciliation advisory matching
   ├── ADR-018 LLM and tools             the copilot's capability boundary
   ├── ADR-019 Privacy                   what may enter the layer
   └── ADR-020 Fallback strategy         what happens when anything fails
```

ADR-011 is the hinge: the decision to keep the AI layer strictly additive is what
makes ADR-013, ADR-019 and ADR-020 enforceable rather than aspirational.

## Changing a decision

A superseding ADR is added rather than editing history — the same principle that
governs the ledger applies to the record of how the ledger was designed.

## Decisions that were revised during implementation

| ADR | Original intent | What changed |
| --- | --- | --- |
| 014 | Labels assigned per scenario at the documented rate | Labels had to derive from observable deviation, because random labels are unlearnable (documented in the ADR) |
| 017 | Consider a learned matcher | No labelled corpus exists; a rules-based scorer was chosen and the reason recorded |
| 018 | Consider RAG | Rejected: infrastructure without a demonstrated need |

Each revision is recorded in the ADR itself rather than being quietly rewritten.
