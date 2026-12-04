# TEST_STRATEGY

## Principle

Tests exist to prove the properties that make a financial system trustworthy.
Coverage percentage is a by-product, not the goal: a suite that covers 95% of
lines but never runs two transactions concurrently has tested nothing that
matters.

The three properties the suite exists to protect:

1. **The books balance** — always, in both currencies.
2. **Money is conserved** — no creation, no duplication, no loss.
3. **History is immutable** — by the application and by direct SQL.

## Layers

| Layer | Location | Database | Count | Runtime |
| --- | --- | --- | --- | --- |
| Unit | `tests/unit` | none | 97 | ~1 s |
| Integration | `tests/integration` | PostgreSQL | 139 | ~5 min |
| Concurrency | `tests/concurrency` | PostgreSQL, parallel sessions | 7 | ~35 s |
| Security | `tests/security` | PostgreSQL | 30 | ~50 s |
| End-to-end | `tests/e2e` | PostgreSQL + HTTP client | 25 | ~50 s |
| Performance | `tests/performance` | running API | Locust scenarios | variable |
| **Total** | | | **312** | **~7 min** |

Run them:

```bash
pytest tests -q                            # everything
pytest tests/unit -q                       # fast feedback, no database
pytest tests/concurrency -q                # parallel behaviour
pytest tests -q --cov=ledgercore --cov-report=term-missing
```

Integration tests skip with a clear message when PostgreSQL is unreachable, so a
fresh clone still runs `pytest tests/unit` successfully.

## Isolation strategy

* One PostgreSQL **schema per test session**, created and dropped around it.
* Tables truncated with `RESTART IDENTITY CASCADE` between tests, which is far
  faster than recreating the schema and keeps each test independent.
* Migration tests run against a separate database to assert the migrations
  themselves apply cleanly from scratch.

## Mandatory financial scenarios

Every row below is covered by at least one executed test.

### Movement and balances

| Scenario | Test |
| --- | --- |
| Valid transfer | `test_valid_transfer_moves_money` |
| Insufficient funds | `test_insufficient_funds_rejected` |
| Blocked account cannot send | `test_blocked_account_cannot_send` |
| Closed account cannot receive | `test_closed_account_cannot_receive` |
| Account with balance cannot close | `test_account_with_balance_cannot_be_closed` |
| Currency mismatch | `test_currency_mismatch_rejected` |
| Cross-currency needs FX | `test_cross_currency_transfer_requires_fx` |
| Debits equal credits | `test_every_journal_is_balanced_after_operations` |
| Pending transaction moves nothing | `test_pending_transaction_does_not_move_money` |

### Ledger integrity

| Scenario | Test |
| --- | --- |
| Balanced journal posts | `test_posts_balanced_journal` |
| Unbalanced journal rejected | `test_rejects_unbalanced_journal` |
| Zero/negative amounts rejected | `test_rejects_zero_amount`, `test_rejects_negative_amount` |
| Mixed currencies in one journal rejected | `test_rejects_mixed_currencies_in_one_journal` |
| Parent account not postable | `test_rejects_non_postable_account` |
| Overdraft rejected | `test_insufficient_balance_rejected` |
| Entries cannot be updated | `test_posted_entries_cannot_be_updated` |
| Journals cannot be deleted | `test_posted_journal_cannot_be_deleted` |
| Projection rebuilt from entries matches | `test_rebuild_from_entries_matches_projection` |

### Idempotency and concurrency

| Scenario | Test |
| --- | --- |
| Replay returns stored response | `test_replay_returns_stored_response` |
| Different payload conflicts | `test_different_payload_conflicts` |
| Failure releases the key | `test_failure_releases_the_key_for_retry` |
| Scopes are independent | `test_scopes_are_independent` |
| Concurrent duplicates execute once | `test_same_key_concurrent_requests_execute_once` |
| Parallel debits never overdraw | `test_parallel_debits_never_overdraw` |
| Parallel transfers conserve money | `test_many_parallel_transfers_preserve_total` |
| Parallel reservations respect balance | `test_parallel_reservations_cannot_exceed_balance` |
| Double release impossible | `test_double_release_is_impossible` |
| Expiry racing release | `test_expiry_and_release_race` |
| No deadlock on opposite transfers | `test_opposite_direction_transfers_do_not_deadlock` |

### Reversals and refunds

| Scenario | Test |
| --- | --- |
| Full reversal restores balances | `test_full_reversal_restores_balances` |
| Partial reversals accumulate | `test_partial_reversal_accumulates` |
| Over-reversal rejected | `test_over_reversal_rejected` |
| Duplicate full reversal rejected | `test_duplicate_full_reversal_rejected` |
| Reversal of reversal rejected | `test_reversal_of_reversal_rejected` |
| Full refund | `test_full_refund` |
| Partial refunds accumulate | `test_partial_refunds_accumulate` |
| Over-refund rejected | `test_over_refund_rejected` |
| Refund restores balance | `test_refund_restores_customer_balance` |

### Payments

| Scenario | Test |
| --- | --- |
| Authorize → capture → settle | `test_authorize_capture_settle` |
| Authorization holds funds | `test_authorization_holds_funds` |
| Declined payment releases hold | `test_declined_payment_releases_hold` |
| Provider timeout stays pending | `test_provider_timeout_keeps_payment_pending` |
| Provider unavailable fails cleanly | `test_provider_unavailable_marks_failed` |
| Capture requires authorization | `test_capture_requires_authorization` |
| Cancel releases hold | `test_cancel_releases_hold` |
| Async provider settles on webhook | `test_slow_provider_settles_on_webhook` |
| Illegal payment transition rejected | `test_illegal_transition_rejected` |

### Webhooks

| Scenario | Test |
| --- | --- |
| Valid signature accepted | `test_valid_signature_accepted` |
| Invalid signature rejected | `test_invalid_signature_rejected` |
| Missing signature rejected | `test_missing_signature_rejected` |
| Stale timestamp rejected | `test_stale_timestamp_rejected` |
| Duplicate is idempotent | `test_duplicate_webhook_is_idempotent` |
| Body tampering detected | `test_signature_covers_the_body` |
| Old secret during rotation | `test_old_secret_still_accepted_during_rotation` |

### Holds, limits and fees

| Scenario | Test |
| --- | --- |
| Reservation reduces available only | `test_reservation_reduces_available_not_ledger` |
| Over-reservation rejected | `test_reservation_beyond_available_rejected` |
| Confirm consumes hold | `test_confirm_consumes_hold` |
| Release returns hold | `test_release_returns_hold` |
| Double release rejected | `test_double_release_rejected` |
| Expiry releases once | `test_expiry_releases_hold_once` |
| Confirm after release rejected | `test_confirm_after_release_rejected` |
| Per-transaction limit | `test_per_transaction_limit_enforced` |
| Daily limit accumulates | `test_daily_limit_accumulates` |
| Count limits | `test_limit_counts_transactions` |
| Percentage fee with floor | `test_percentage_fee_with_floor` |
| Fixed, capped, tiered fees | `test_fixed_fee`, `test_cap_applies`, `test_tiered_fee` |
| Version pinning preserves history | `test_version_pinning_preserves_history` |
| Exemption waives fee | `test_exemption_waives_fee` |

### FX

| Scenario | Test |
| --- | --- |
| Direct / inverted rate lookup | `test_rate_lookup_direct`, `test_rate_lookup_inverted` |
| Rate history is append-only | `test_rate_history_is_append_only` |
| Quote freezes arithmetic | `test_quote_freezes_rate_and_arithmetic` |
| Spread reduces target | `test_quote_with_spread` |
| Fee reduces target | `test_quote_fee_reduces_target` |
| Expired quote unusable | `test_expired_quote_cannot_be_consumed` |
| Quote consumed once | `test_quote_cannot_be_consumed_twice` |
| Conversion moves value with rate preserved | `test_conversion_moves_value_and_preserves_rate` |
| Conversion journals balanced | `test_conversion_journals_are_balanced` |

### Reconciliation

| Scenario | Test |
| --- | --- |
| Exact match by reference | `test_exact_match_by_external_reference` |
| Missing internal | `test_missing_internal_detected` |
| Missing external | `test_missing_external_detected` |
| Amount mismatch | `test_amount_mismatch_detected` |
| Currency mismatch | `test_currency_mismatch_detected` |
| Duplicates classified | `test_duplicate_external_record_classified` |
| CSV schema validation | `test_csv_parsing_validates_schema` |
| Naive timestamp rejected | `test_csv_rejects_naive_timestamp` |
| Excess precision rejected | `test_csv_rejects_excess_precision` |
| Exception resolution logged | `test_exception_resolution_is_logged` |

### Risk, audit, isolation and security

| Scenario | Test |
| --- | --- |
| Low-risk allows | `test_low_risk_allows` |
| Balance drain flagged | `test_balance_drain_is_flagged` |
| Velocity rule fires | `test_velocity_rule_fires_on_many_transactions` |
| Round amount flagged | `test_round_amount_flagged` |
| Evidence stored | `test_score_bounded_and_evidence_stored` |
| Review workflow | `test_review_workflow` |
| Audit hash chain verifies | `test_hash_chain_verifies` |
| Audit tampering blocked | `test_chain_detects_tampering` |
| Secrets never audited | `test_secrets_are_never_stored` |
| Organization isolation | `test_account_of_other_tenant_is_not_found` |
| Unauthorized access | `test_transfer_requires_permission` |
| Token forgery rejected | `test_forged_signature_rejected`, `test_alg_none_rejected` |

### Database guards

| Scenario | Check |
| --- | --- |
| Journal entries cannot be updated | `scripts/verify_db_guards.py` |
| Journal entries cannot be deleted | same |
| Posted journal fields frozen | same |
| Posted journal cannot be deleted | same |
| Audit rows immutable | same |
| Unbalanced journal rejected at commit | same |
| Negative balance totals rejected | same |

## Coverage

Measured with `pytest --cov=ledgercore --cov-branch`:

| Scope | Coverage |
| --- | --- |
| Overall (statement) | **81%** |
| Money arithmetic | 82% |
| Ledger service | 83% |
| Transaction service | 73% |
| Reservation service | 81% |
| Risk service | 76% |

Critical financial paths carry direct assertions on outcomes (balances, journal
totals, status transitions), so their effective verification is stronger than
the line percentage suggests.

Known thin spots, deliberately not padded with trivial tests:
OIDC verification against a live IdP, OpenTelemetry export, and a few defensive
branches in the payment provider adapters.

## Concurrency testing method

`tests/concurrency` uses real threads with **independent SQLAlchemy sessions**
against PostgreSQL. A `threading.Barrier` synchronises the start so requests
genuinely collide. Assertions target invariants, not timings:

```python
assert balance.ledger_balance >= 0
assert final_alice + final_bob == opening_total
assert len(transaction_ids) <= 1
assert len(successes) == 1
```

This makes the tests deterministic in their *assertions* while still exercising
real lock contention.

## Performance testing

`tests/performance/locustfile.py` models a back-office workload (65% reads,
20% transfers, 10% payments, 5% analytics). Each simulated user provisions its
own tenant, so runs are self-contained.

Results and method: [OPERATIONS](../operations/OPERATIONS.md#load-testing).

## What is not tested, and why

| Not tested | Reason |
| --- | --- |
| Live OIDC provider | No credentials in this environment |
| Real payment provider | None exists; providers are local simulations |
| Multi-node clustering | Out of scope; single-node is the design centre |
| Browser UI | Backend-only project |
| 24/7 soak testing | Environment cannot sustain it; documented as a procedure |
| Disaster recovery | Requires infrastructure that does not exist here |

## CI

`.github/workflows/ci.yml` runs:

1. `ruff check` and `ruff format --check`
2. `mypy src/ledgercore`
3. `alembic upgrade head` + `alembic check` against a fresh PostgreSQL service
4. Full test suite with `--cov-fail-under=80`
5. `scripts/verify_db_guards.py` and `scripts/e2e_walkthrough.py`
6. `pip-audit`, `bandit`, secret scanning, `.env` guard
7. Docker image build

## Financial Intelligence tests

The AI layer has its own strategy document:
[`docs/ai/AI_TEST_STRATEGY.md`](../ai/AI_TEST_STRATEGY.md). Its most important
class is `TestCoreIndependence`, which proves the core behaves identically with
the AI layer disabled, broken or absent.

The critical regression command, run after every AI change:

```bash
pytest tests/integration/test_ledger.py tests/integration/test_transactions.py tests/concurrency -q
# 53 passed — the financial guarantees are untouched
```

## Related

* [SECURITY](../security/SECURITY.md)
* [OPERATIONS](../operations/OPERATIONS.md)
