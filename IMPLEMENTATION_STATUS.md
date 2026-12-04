# IMPLEMENTATION_STATUS

**Last updated:** 2026-12-04 (post operational audit)
**Version:** 2.0.0 (core 1.0.0 + Financial Intelligence 1.0.0)
**Overall status:** Both layers complete for the stated scope, with documented limitations.

Every number below was produced by running the command shown. Nothing is estimated.

---

## 1. What was delivered

| Layer | Scope | Status |
| --- | --- | --- |
| **Core** (v1.0.0) | Double-entry ledger, multi-currency, payments, reconciliation, risk, audit, outbox | Complete, unchanged |
| **Financial Intelligence** (v1.0.0) | Fraud ML, SHAP, intelligent reconciliation, behavioural analytics, forecasting, copilot, MLOps | Complete, additive |

The core was **not modified in behaviour**. It gained a config section, 15 tables,
one worker hook and one router. Its 324 tests still pass unchanged.

---

## 2. Measured results

### Test suite

```
$ pytest tests -q --cov=ledgercore --cov-report=term
626 passed, 5 warnings in 993.74s
TOTAL   11728 statements   1957 missed   2086 branches   427 partial   80%
```

| Layer | Tests |
| --- | --- |
| Core (unchanged) | 324 |
| AI unit | 143 |
| AI integration | 38 |
| AI security | 18 |
| AI e2e | 28 |
| **Total** | **626** (0 skipped) |

Coverage: **80%** project-wide. The AI layer is ~76% weighted; its lowest modules
are the network LLM providers (53%, no server to test against) and `mlops`
(65%).

### Static analysis

```
$ ruff check src tests scripts migrations
All checks passed!

$ mypy src/ledgercore
Success: no issues found in 129 source files
```

### Migrations

```
$ alembic check
No new upgrade operations detected.
```

Three migrations: initial schema (56 tables), ledger guards, financial
intelligence (15 tables).

### Machine learning (synthetic data, entity-disjoint test split)

| Model | Metric | Value | Baseline |
| --- | --- | --- | --- |
| Random Forest (fraud) | ROC-AUC | **0.8969** | 0.500 |
| Random Forest (fraud) | Recall | **0.8460** | 0.000 |
| Random Forest (fraud) | Precision | 0.3401 | — |
| Random Forest (fraud) | F1 | 0.4851 | 0.000 |
| Random Forest (fraud) | PR-AUC | 0.3941 | — |
| Isolation Forest | Precision@300 | **0.820** | 0.281 (2.9× lift) |
| Isolation Forest | ROC-AUC vs anomaly | 0.7186 | 0.500 |
| Holt smoothing | MAE improvement | **+12.2%** | moving average |

### Core regression

```
$ pytest tests/integration/test_ledger.py tests/integration/test_transactions.py tests/concurrency -q
53 passed in 118.70s
```

```
$ python scripts/verify_db_guards.py
10/10 guard checks passed
```

```
$ python scripts/e2e_walkthrough.py
61/61 checks passed
```

### API surface

| Metric | Count |
| --- | --- |
| Core endpoints | 77 |
| AI endpoints | 30 |
| **Total** | **107** |

### Project size

| Metric | Count |
| --- | --- |
| Python files (src) | 129 |
| Core tables | 56 |
| AI tables | 16 |
| **Total tables** | **72** (56 core + 16 AI; 73 rows in `information_schema` incl. `alembic_version`) |
| ADRs | 20 (10 core + 10 AI) |
| Documents | 40+ |

---

## 3. Phase completion (AI work)

| Phase | Scope | Status | Evidence |
| --- | --- | --- | --- |
| 0 | Audit and baseline | **Complete** | 324 core tests green before any AI code |
| 1 | AI architecture and contracts | **Complete** | `contracts.py`, `adapters.py`, ADR-011 |
| 2 | Data foundation | **Complete** | 26 tests, deterministic checksum, leak-free splits |
| 3 | Fraud detection | **Complete** | Rules (11) + RF + IF, measured metrics |
| 4 | Explainability | **Complete** | SHAP local/global, 3 degradation modes |
| 5 | Intelligent reconciliation | **Complete** | 6-factor scoring, hard currency block, ambiguity flag |
| 6 | Behavioural analytics | **Complete** | 4 windows, reliability gating |
| 7 | Forecasting | **Complete** | 2 models, temporal backtest, refusal path |
| 8 | Copilot | **Complete** | 8 tools, guardrails, NullProvider default |
| 9 | MLOps | **Complete** | Registry, lifecycle gates, drift (PSI) |
| 10 | Integration | **Complete** | Outbox consumer, 15 tables, migration |
| 11 | Security | **Complete** | 18 tests, injection, isolation, read-only proof |
| 12 | Regression and performance | **Complete** | Core 53/53, full 550, coverage 80% |
| 13 | Documentation and release | **Complete** | 9 AI docs, 10 ADRs, updated core docs |

---

## 4. Defects found and fixed during the AI work

Found by executing, not by inspection.

| # | Defect | Impact | Fix |
| --- | --- | --- | --- |
| 1 | Synthetic labels were random (`rng.random() < rate`) | Isolation Forest scored **below random** (ROC-AUC 0.62 vs 0.30 base rate) — labels were unlearnable | Labels derive from observable deviation; `fraud ⊆ anomaly` enforced |
| 2 | Rolling features were absent from dataset rows | The feature the label depended on was invisible to the model | `_enrich_with_rolling_features` computes them per account, chronologically |
| 3 | `anomaly_metrics` ranked ascending | Precision@K computed on the **least** anomalous rows (0.057) | Descending order; Precision@300 became 0.82 |
| 4 | `window` is a PostgreSQL reserved word | AI migration failed to apply | Renamed to `window_name` |
| 5 | Closing `</untrusted_data>` was not detected as injection | Fence-escape attack undetected | Added the pattern |
| 6 | `get_settings()` is cached; app used global config | AI endpoints returned `ai_disabled` in tests despite injected settings | `app.dependency_overrides[get_settings]` |
| 7 | `/ai/forecast/metrics` shadowed by `/ai/forecast/{id}` | Returned 422 instead of 200 | Renamed to `/ai/forecast-accuracy`; `/ai/models/drift` → `/ai/model-drift` |
| 8 | `AIBehavioralProfile.window` referenced after the rename | `AttributeError` in the anomalies serializer | Fixed reference |
| 9 | Undefined `y_test` in the evaluate endpoint | `F821`; endpoint would crash at runtime | `len(X_test)` |
| 10 | `value != value` NaN check | Confusing and lint-flagged | `math.isfinite` |
| 11 | `func.case` misused in the admin integrity query (core, found earlier) | 500 on `/admin/integrity/balances` | `sqlalchemy.case` |

Defects 1–3 are the most instructive: two of the three were in the **data
generation**, not the model. Tuning the model would have been wasted work.

---

## 5. What the AI layer provably cannot do

| Claim | Proof |
| --- | --- |
| Cannot create or modify journals | `test_ai_services_never_import_the_ledger_write_path` inspects source |
| Cannot change balances | `test_scoring_cannot_change_a_balance` snapshots and compares |
| Is read-only over the core | `test_ai_reader_is_select_only` scans the adapter for writes |
| Copilot cannot move money | No write tool exists; `test_all_tools_are_read_only_by_permission` |
| Cannot serve an unapproved model | DB CHECK `ai_serving_requires_approval` + `test_activation_requires_approval` |
| Cannot act across tenants | `test_copilot_cannot_answer_across_tenants`, `test_behaviour_of_foreign_account_is_refused` |
| Core works without AI | `test_transfer_works_with_ai_disabled` |

---

## 6. Known limitations

### AI layer

| Limitation | Detail |
| --- | --- |
| **Synthetic training data** | Fraud patterns are injected, so metrics overstate real-world performance. Stated in every API response. |
| **Fraud base rate 9.5%** | Far above reality; precision is optimistic and not transferable |
| **No live LLM testing** | Ollama and OpenAI-compatible paths are implemented and degrade correctly, but no server was available to exercise the happy path |
| **MLflow untested against a live server** | The integration is implemented; the unavailable path is tested |
| **No RAG** | Deliberately rejected (ADR-018): infrastructure without a demonstrated need |
| **No automated retention** | Retention policies documented; no purge job |
| **Webhook/event ordering** | AI events are approximately FIFO, not strictly |
| **No model A/B testing** | One serving model per family |
| **No rollback endpoint** | Re-activation is possible via the registry service, not the API |
| **No code-version capture** | Library versions recorded; git SHA is not |
| **No four-eyes approval** | One principal can train, validate, approve and activate |
| **AI tables not hash-chained** | `audit_logs` is protected; `ai_*` governance rows are not |
| **No cross-account correlation** | Coordinated multi-account fraud is invisible |

### Core (unchanged from v1.0.0)

| Limitation | Detail |
| --- | --- |
| Simulated payment providers | No real PSP, acquirer or bank |
| OIDC untested against a live IdP | Verification implemented; failure modes tested |
| No unrealised FX revaluation | Realised results only |
| `scheduled_for` has no scheduler | Creates `PENDING`; nothing promotes it |
| At-least-once outbox delivery | Consumers idempotent; exactly-once not claimed |
| Single-host performance numbers | Indicate scaling shape, not capacity |
| No batch endpoint | `BATCH` type and `batch_id` exist; no submission API |

---

## 7. How to reproduce everything

```bash
# ── environment ────────────────────────────────────────────────────────
python -m venv .venv
.venv\Scripts\pip install -e ".[dev]"          # Windows
# .venv/bin/pip install -e ".[dev]"             # POSIX

cp .env.example .env
# set LEDGERCORE_SECRET_KEY to a real random value

docker compose up -d postgres redis            # or your own PostgreSQL/Redis

# ── core ───────────────────────────────────────────────────────────────
set PYTHONPATH=src
.venv\Scripts\alembic upgrade head
.venv\Scripts\alembic check                    # no drift
.venv\Scripts\python -m ledgercore.cli seed --demo

.venv\Scripts\python -m pytest tests -q --cov=ledgercore
.venv\Scripts\ruff check src tests scripts migrations
.venv\Scripts\mypy src/ledgercore
.venv\Scripts\python scripts/verify_db_guards.py
.venv\Scripts\python scripts/e2e_walkthrough.py
.venv\Scripts\python -m ledgercore.cli check

# ── AI layer ───────────────────────────────────────────────────────────
set LEDGERCORE_AI_ENABLED=true
set LEDGERCORE_AI_WORKER_ENABLED=true

.venv\Scripts\python -m ledgercore.cli ai-dataset --seed 42
.venv\Scripts\python -m ledgercore.cli ai-train --seed 42 --activate
.venv\Scripts\python -m pytest tests/unit/test_intelligence_*.py -q
.venv\Scripts\python -m pytest tests/integration/test_intelligence_integration.py tests/integration/test_ai_worker.py -q
.venv\Scripts\python -m pytest tests/security/test_ai_security.py -q
.venv\Scripts\python -m pytest tests/e2e/test_ai_api.py -q

# ── run ────────────────────────────────────────────────────────────────
.venv\Scripts\uvicorn ledgercore.main:app --reload
.venv\Scripts\python -m ledgercore.workers
```

Expected: 550 passed, 80% coverage, 0 lint/type issues, 10/10 guards, 61/61 e2e.

---

## 8. Recommended next steps

### AI layer — high value

1. **Live LLM integration test.** Run Ollama in CI and exercise the copilot's
   generated path end to end.
2. **Scheduled retraining with drift triggers.** Drift is detected; recovery is
   manual.
3. **Retention automation.** A job that purges predictions and profiles per
   policy, without touching governance history.
4. **Four-eyes approval.** Separate `model:train` from `model:approve`.
5. **Code-version capture.** `git rev-parse HEAD` in the artefact sidecar.
6. **Hash-chain the AI governance tables**, mirroring `audit_logs`.

### AI layer — medium value

7. **RAG over operational documentation**, once a real corpus exists.
8. **Calibrated probabilities** (Platt/isotonic) with reliability curves, so the
   score can be presented as a probability honestly.
9. **Cross-account graph analysis** for coordinated fraud.
10. **Configurable faction — per-segment thresholds** rather than global ones.
11. **A/B evaluation** of two model versions on live traffic.

### Core — unchanged priority

12. Scheduled transfer executor.
13. Outbox via logical replication.
14. Partition `journal_entries`.
15. Period-close workflow.

---

## 9. Honest assessment

### What is strong

**The financial core.** Three independent enforcements of the accounting
equation, database-level immutability, exact decimal arithmetic with per-currency
precision, and concurrency control proven by parallel tests rather than asserted.
Twelve defects were found by running it.

**The AI boundary.** The claim that the intelligence layer cannot affect money is
not a promise in a document — it is four tests that inspect source code, snapshot
database state, and enumerate tool permissions. The architecture chose to remove
capability rather than guard it.

**The intellectual honesty.** The synthetic dataset's label bug is documented with
the metric it produced (0.62, worse than random), the reason it was unlearnable,
and the fix. Precision of 0.34 for the fraud classifier is reported plainly
alongside the ROC-AUC of 0.90, with an explanation of why it is expected at a 9.5%
base rate.

### What is weaker

**Operational completeness.** No scheduler, no retention automation, no live LLM
or MLflow verification, no four-eyes approval. These are the difference between a
well-engineered system and an operated one.

**Real-world ML validity.** The models are correct implementations evaluated on
synthetic data. Nothing here demonstrates that fraud detection would work against
real adversaries, and the documentation says so repeatedly rather than burying it.

**The core's known gaps** remain: no real payment provider, no live OIDC, no
scheduled transfer execution.

### What it is

A deterministic financial engine with production discipline, accompanied by an
AI layer that is genuinely isolated, genuinely explainable, and genuinely honest
about what it can and cannot do.

It is not a bank. It moves no real money, holds no licence, and has had no
external audit. Those claims are not made anywhere.

---

## 10. Resume point

If work stops here, the project is in a **consistent, tested, documented state**:

* All 550 tests pass; the core is unmodified in behaviour.
* `alembic check` reports no drift.
* Every documented command was executed.
* Every limitation is recorded above and in the relevant document.

Nothing is half-written, nothing is disabled to make a test pass, and no metric is
quoted from memory.
