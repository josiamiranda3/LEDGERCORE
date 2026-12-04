# AI_OPERATIONS

## Running modes

| Mode | What runs | Requirements |
| --- | --- | --- |
| **Core only** (default) | API + core workers | PostgreSQL, Redis |
| **Core + ML** | Above + AI worker, scoring, forecasting | `ai_enabled=true` |
| **Core + ML + Copilot** | Above + deterministic copilot | `ai_copilot_enabled=true` |
| **Core + ML + Copilot + LLM** | Above + generated prose | Ollama or an opted-in API |

Each level adds capability without changing what the previous level requires.

## Enabling the AI layer

```bash
# .env
LEDGERCORE_AI_ENABLED=true
LEDGERCORE_AI_WORKER_ENABLED=true
LEDGERCORE_AI_COPILOT_ENABLED=true       # optional
LEDGERCORE_AI_LLM_PROVIDER=none          # default: deterministic answers
```

Then:

```bash
alembic upgrade head                      # ai_* tables
python -m ledgercore.cli ai-train --activate
python -m ledgercore.workers              # includes the AI worker
```

Verification:

```bash
curl -s localhost:8000/api/v1/ai/health -H "Authorization: Bearer $TOKEN" | jq
```

Expected: `enabled: true`, `serving_models` lists two entries, `llm_provider:
"none"`, and limitations explaining what is absent.

## Training

```bash
# default: 120 entities, 120 days, seed from config
python -m ledgercore.cli ai-train --activate

# explicit and reproducible
python -m ledgercore.cli ai-train --seed 42 --entities 120 --days 120 --activate

# without activation (governance gates still run)
python -m ledgercore.cli ai-train --seed 42
```

Output is the full `TrainingOutcome`: dataset size, split, leakage check, both
models with metrics and status, and the MLflow run id if enabled.

Runtime: ~2.5 s for both models on the reference machine (1.6 s for the forest,
~0.9 s for the isolation forest), on 18 728 training rows.

## Scoring a transaction manually

```bash
python -m ledgercore.cli ai-score \
  --transaction-id <uuid> --organization-id <uuid>
```

Prints the full outcome: score, category, rules, explanation, model version.

Through the API:

```bash
curl -X POST localhost:8000/api/v1/ai/fraud/score \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"transaction_id":"<uuid>","explain":true}'
```

## The AI worker

| Property | Value |
| --- | --- |
| Class | `IntelligenceWorker` (`ai_intelligence`) |
| Poll interval | `ai_worker_poll_interval_seconds` (2 s) |
| Batch size | `ai_worker_batch_size` (25) |
| Max attempts | `ai_worker_max_attempts` (5) |
| Consumes | `transaction.created`, `transaction.completed`, `payment.settled`, `reconciliation.exception`, `reconciliation.completed` |
| Idempotency | `inbox_events (consumer, event_id)` UNIQUE |

Single pass (CI, smoke tests):

```bash
python -m ledgercore.workers --once --only ai_intelligence
```

**It is not on the money path.** If it stops, transfers still complete; events
accumulate in the outbox and are processed when it restarts.

## Monitoring

### Metrics

| Metric | Type | Alert when |
| --- | --- | --- |
| `ledgercore_ai_inference_total` | counter | — |
| `ledgercore_ai_inference_duration_seconds` | histogram | p95 > `ai_inference_timeout_seconds` |
| `ledgercore_ai_inference_errors_total` | counter | any sustained increase |
| `ledgercore_ai_model_predictions_total` | counter | — |
| `ledgercore_ai_model_version_active` | gauge | unexpected version change |
| `ledgercore_ai_alerts_generated_total` | counter | severity spike |
| `ledgercore_ai_reconciliation_candidates_total` | counter | — |
| `ledgercore_ai_copilot_requests_total` | counter | — |
| `ledgercore_ai_copilot_tool_calls_total` | counter | `outcome="denied"` spike |
| `ledgercore_ai_model_drift_events_total` | counter | `significant="true"` |
| `ledgercore_ai_worker_queue_depth` | gauge | growing without bound |
| `ledgercore_ai_worker_processed_total` | counter | `outcome="error"` |
| `ledgercore_ai_forecast_generated_total` | counter | — |

```promql
# inference error rate
sum(rate(ledgercore_ai_inference_errors_total[5m]))
  / sum(rate(ledgercore_ai_inference_total[5m]))

# worker backlog
ledgercore_ai_worker_queue_depth

# high-severity alert rate
sum(rate(ledgercore_ai_alerts_generated_total{severity=~"HIGH|CRITICAL"}[1h]))
```

Suggested alerts:

```yaml
- alert: AIInferenceFailing
  expr: rate(ledgercore_ai_inference_errors_total[10m]) > 0.1
  for: 10m
  severity: warning
  summary: "AI inference is failing; scoring has degraded to rules-only"

- alert: AIWorkerBacklog
  expr: ledgercore_ai_worker_queue_depth > 500
  for: 15m
  severity: warning

- alert: AIDriftDetected
  expr: increase(ledgercore_ai_model_drift_events_total{significant="true"}[1h]) > 0
  severity: warning
  summary: "Model drift detected; review /api/v1/ai/model-drift"
```

### Logs

| Event | Level | Meaning |
| --- | --- | --- |
| `intelligence.training_completed` | info | Training finished |
| `intelligence.quality_gate_failed` | warning | A model did not meet gates |
| `intelligence.activation_failed` | warning | Promotion refused |
| `intelligence.inference_failed` | warning | Model raised; degraded |
| `intelligence.explain_failed` | warning | SHAP failed; degraded |
| `intelligence.model_load_failed` | warning | Artefact unusable |
| `intelligence.event_dead_lettered` | error | Event exhausted retries |
| `copilot.llm_failed` | warning | LLM unavailable; deterministic used |
| `copilot.unsafe_output_blocked` | warning | Output claimed a financial action |

All carry `correlation_id`. None carry amounts or account numbers.

## Runbooks

### Scoring stopped producing predictions

1. `GET /api/v1/ai/health` — is `ai_enabled` true and are models serving?
2. `ledgercore_ai_worker_queue_depth` — are events accumulating?
3. Is the worker running? `ps aux | grep ledgercore.workers`
4. Recent errors: `grep intelligence.event_failed` in the logs.
5. Dead letters: `SELECT * FROM outbox_events WHERE status='DEAD_LETTER';`

If the model artefact is missing, scoring still works from rules — the symptom is
`evaluation_status=DEGRADED`, not an outage.

### Every score is DEGRADED

The model is not loading. Causes, in order of likelihood:

1. No serving version (`SELECT * FROM ai_model_versions WHERE is_serving`).
2. Artefact file missing from `var/ai/models/`.
3. Feature contract mismatch after a code upgrade.

Check:

```bash
python -c "from ledgercore.modules.intelligence.training.pipeline import load_model; \
           load_model('var/ai/models/<file>.joblib')"
```

A contract error means the code's `FEATURE_NAMES` changed: retrain.

### Alerts are flooding

1. `GET /api/v1/ai/fraud/alerts?status=OPEN` — how many, what severity?
2. Compare with the historical rate. A sudden 10× jump means a threshold change
   or a genuine incident.
3. If it is threshold noise, raise `ai_fraud_high_threshold`. This changes the
   *policy*, not the model, and is recorded per alert.
4. Bulk-review is not implemented by design: each alert needs a human note.

### Drift detected

1. `GET /api/v1/ai/model-drift` — which feature, what PSI?
2. PSI between 0.1 and 0.25 is moderate; above 0.5 means the input distribution
   moved materially.
3. **Do not auto-retrain.** Investigate first: a shift in transaction mix is
   normal; a shift in amounts may be a data bug.
4. If retraining is warranted: `ai-train --activate` runs the full governance
   chain.

### Copilot refuses every question

1. `ai_copilot_enabled` must be true.
2. The principal needs `report:read` plus the specific tool permission
   (`risk:read`, `transaction:read`, ...).
3. `GET /api/v1/ai/copilot/tool-executions` shows the denial reason per tool.
4. The conversation is tenant-scoped: a token without an organization cannot use
   it.

### LLM not answering

Expected when `ai_llm_provider=none` — the copilot answers deterministically.
If Ollama was configured:

1. `curl localhost:11434/api/tags`
2. Check `ai_llm_model` names a model that is actually pulled.
3. Increase `ai_llm_timeout_seconds` if the model is large and cold.
4. Absence is non-fatal: the copilot degrades and continues.

## Performance

Measured on the reference machine (Windows, PostgreSQL local).

### Training

| Step | Rows | Time |
| --- | --- | --- |
| Dataset generation | 31 285 | ~2.0 s |
| Random Forest (200 trees) | 18 728 | 1.58 s |
| Isolation Forest (200 trees) | 18 728 | ~0.9 s |
| Evaluation (both) | 6 142 | ~0.1 s |
| **Total pipeline** | | **~5 s** |

### Inference

| Operation | Latency |
| --- | --- |
| Feature construction (27 features, 1 history query) | ~5–10 ms |
| Rules evaluation | < 1 ms |
| Random Forest `predict_proba` (single row) | ~2–5 ms |
| Isolation Forest `decision_function` | ~1–2 ms |
| SHAP local explanation | ~20–80 ms |
| **Full scoring with explanation** | **~50–100 ms** |
| **Full scoring without explanation** | **~15–25 ms** |

SHAP is the dominant cost. That is why `explain` is a per-request flag and why
the worker disables it (`ai_explainability_enabled=false` in the worker path when
throughput matters).

### Memory and artefacts

| Item | Size |
| --- | --- |
| Random Forest artefact (200 trees) | ~3.5 MB |
| Isolation Forest artefact | ~0.9 MB |
| Peak training memory | ~250 MB |
| Dataset JSONL (31k rows) | ~11 MB |

This is CPU-only, no GPU, and runs acceptably on a laptop.

### Async processing

| Metric | Value |
| --- | --- |
| Batch size | 25 events |
| Per-event processing (no explanation) | ~20–30 ms |
| Throughput per worker | ~30–50 events/s |
| Backlog drain (1 000 events) | ~25 s |

The AI worker's throughput is far below the core's transaction rate. That is
acceptable because it is a consumer with a durable queue — latency, not loss.

## Retention and approvals (implemented in the audit)

### Retention

```bash
# inspect policy and expired row counts (deletes nothing)
curl -s localhost:8000/api/v1/ai/retention/status -H "Authorization: Bearer $TOKEN"

# preview exactly what a real run would delete
curl -X POST localhost:8000/api/v1/ai/retention/dry-run -H "Authorization: Bearer $TOKEN"

# apply (requires ai_retention_enabled=true)
curl -X POST localhost:8000/api/v1/ai/retention/apply -H "Authorization: Bearer $TOKEN"
```

15 rules over `ai_*` tables only. `ai_models`, `ai_model_versions` and
`ai_dataset_versions` are permanent. The job is batch-bounded, idempotent, dry-run
by default, and structurally unable to reach a financial table (asserted by test).

### Four-eyes approval

Sensitive AI decisions require two distinct principals:

```bash
# 1. requester opens a request
curl -X POST localhost:8000/api/v1/ai/approvals -H "Authorization: Bearer $TOKEN_A" \
  -d '{"action":"DISPOSE_RISK_ALERT","resource_type":"ai_risk_alert",
       "resource_id":"<uuid>","justification":"investigated and confirmed"}'

# 2. a DIFFERENT principal approves
curl -X POST localhost:8000/api/v1/ai/approvals/<id>/approve \
  -H "Authorization: Bearer $TOKEN_B" -d '{"note":"agreed","execute":true}'
```

Self-approval is rejected by the service **and** by the database
(`chk_approval_no_self_approval`). An approval never authorises a financial
action: the only executable actions are model activation and alert disposition.

## Retention

| Table | Recommended | Mechanism |
| --- | --- | --- |
| `ai_predictions` | 180 days | Manual or scheduled |
| `ai_explanations` | 180 days | Manual |
| `ai_behavioral_profiles` | 90 days | Manual |
| `ai_risk_alerts` | 365 days | `ai_fraud_alert_retention_days` |
| `ai_reconciliation_candidates` | 180 days | Manual |
| `ai_messages`, `ai_conversations` | 180 days | Manual |
| `ai_tool_executions` | 1 year | Manual |
| `ai_training_runs`, `ai_evaluations` | 1 year | Manual |
| `ai_model_versions`, `ai_dataset_versions` | Permanent | — |

**No automatic purge job is implemented.** Retention is a documented policy; a
scheduled cleanup is listed as future work. Deleting rows is deliberately manual,
because a careless cascade into governance history would destroy provenance.

## Docker (validated end to end)

The stack was built, started and exercised during the operational audit. The
following were **real defects** found only by running it:

| Symptom | Root cause | Fix |
| --- | --- | --- |
| `pip install ledgercore` fails: "no matching distribution for fastapi" | Builder used `pip wheel --no-deps`, so `/wheels` held only the project wheel | Build wheels with dependencies resolved |
| AI worker: "No module named 'numpy'" | `ARG` does not cross `FROM`; runtime installed plain `ledgercore` | Re-declare `ARG` and install `ledgercore[${LEDGERCORE_EXTRAS}]` |
| API crash-loops: "/dev/null is an empty file" | `--log-config /dev/null` is rejected by Python 3.12 | Removed the flag |
| Every route returns HTTP 500 | Unbounded `opentelemetry-api` resolved 1.46 (keyword-only `get_logger`), FastAPI 0.165 calls it positionally | Cap `<1.46` |
| `/ai/health` returns 500 | `httpx` was dev-only, imported by the copilot providers | Runtime dependency **and** guarded import |
| Workers permanently "unhealthy" | Inherited the image HTTP healthcheck; workers serve no HTTP | `healthcheck: disable: true` |
| Workers crash-loop | No `ledgercore/workers/__main__.py` | Added the module |

### Verified commands

```bash
# build with the AI extras (default). Use LEDGERCORE_EXTRAS="" for core-only.
docker build --build-arg LEDGERCORE_EXTRAS=ml -t ledgercore:local .

docker compose up -d                     # core + AI worker
docker compose ps                        # all services healthy
curl -s localhost:8000/health            # {"status":"ok"}
docker exec <api> sh /tmp/smoke.sh       # 5/5 AI endpoints return 200
docker exec <api> python -m ledgercore.cli ai-train --seed 42 --activate
```

Measured image size: **1.05 GB** with the AI extras (scikit-learn, numpy, shap),
versus a much smaller core-only image built with `LEDGERCORE_EXTRAS=""`.

### Does the core start without the AI integrations?

Yes, and this is checked by test. With `LEDGERCORE_AI_ENABLED=false` the image
still starts, the AI worker is not registered, and the core serves normally.

## Docker (original notes)

```bash
# core only (default) — light
docker compose up -d

# with the AI worker enabled
LEDGERCORE_AI_ENABLED=true LEDGERCORE_AI_WORKER_ENABLED=true docker compose up -d

# optional observability profile
docker compose --profile observability up -d
```

The AI layer needs no extra container: it runs inside the existing `workers`
service. Ollama and MLflow are **not** started by default — deliberately, because
a large model download on first boot is a poor default.

### Optional Ollama

```yaml
# add to docker-compose.yml, profile "llm"
ollama:
  image: ollama/ollama:latest
  profiles: ["llm"]
  ports: ["11434:11434"]
  volumes: ["ollama-data:/root/.ollama"]
```

```bash
docker compose --profile llm up -d ollama
docker compose exec ollama ollama pull llama3.2
# then: LEDGERCORE_AI_LLM_PROVIDER=ollama
```

### Optional MLflow

```yaml
mlflow:
  image: ghcr.io/mlflow/mlflow:v2.16.0
  profiles: ["mlflow"]
  command: mlflow server --host 0.0.0.0 --backend-store-uri sqlite:////mlflow/mlflow.db
  ports: ["5000:5000"]
  volumes: ["mlflow-data:/mlflow"]
```

```bash
# then: LEDGERCORE_AI_MLFLOW_ENABLED=true
#       LEDGERCORE_AI_MLFLOW_TRACKING_URI=http://mlflow:5000
```

## Disabling everything

```env
LEDGERCORE_AI_ENABLED=false
LEDGERCORE_AI_COPILOT_ENABLED=false
LEDGERCORE_AI_WORKER_ENABLED=false
```

Effect: AI endpoints return `422 ai_disabled`; the worker is not started; the core
is untouched. The `ai_*` tables remain, empty or historical, and cost nothing.

## Related

* [OPERATIONS](../operations/OPERATIONS.md) — core operations
* [DEPLOYMENT](../operations/DEPLOYMENT.md)
* [AI_MLOPS](AI_MLOPS.md)
