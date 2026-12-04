"""Unit tests for the intelligence data foundation and feature engineering."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import numpy as np
import pytest

from ledgercore.modules.intelligence.contracts import TransactionProjection
from ledgercore.modules.intelligence.data.synthetic import (
    SCENARIO_CATALOG,
    Scenario,
    SplitStrategy,
    generate_dataset,
    split_dataset,
    verify_no_leakage,
)
from ledgercore.modules.intelligence.features.engineering import (
    FEATURE_NAMES,
    FEATURE_VERSION,
    FORBIDDEN_FEATURES,
    MISSING_SENTINEL,
    FeatureBuilder,
    assert_no_future_leakage,
    rows_to_matrix,
)


class TestSyntheticGenerator:
    def test_is_deterministic_for_a_fixed_seed(self) -> None:
        first = generate_dataset(seed=7, n_entities=30, days=40)
        second = generate_dataset(seed=7, n_entities=30, days=40)
        assert first.checksum() == second.checksum()
        assert first.row_count == second.row_count

    def test_different_seeds_produce_different_data(self) -> None:
        first = generate_dataset(seed=1, n_entities=30, days=40)
        second = generate_dataset(seed=2, n_entities=30, days=40)
        assert first.checksum() != second.checksum()

    def test_every_row_carries_labels_and_scenario(self) -> None:
        dataset = generate_dataset(seed=3, n_entities=40, days=60)
        for row in dataset.rows[:200]:
            assert row["scenario"] in {spec.code.value for spec in SCENARIO_CATALOG}
            assert row["is_fraud"] in (0, 1)
            assert row["is_anomaly"] in (0, 1)

    def test_fraud_is_a_subset_of_anomaly(self) -> None:
        """Fraud implies unusualness: the labels must not contradict."""
        dataset = generate_dataset(seed=11, n_entities=40, days=60)
        violating = [
            row for row in dataset.rows if row["is_fraud"] == 1 and row["is_anomaly"] == 0
        ]
        assert not violating, f"{len(violating)} rows are fraud but not anomaly"

    def test_positive_labels_exist(self) -> None:
        dataset = generate_dataset(seed=5, n_entities=60, days=60)
        labels = dataset.label_distribution()
        assert labels["fraud"] > 20
        assert labels["anomaly"] > 20

    def test_amounts_are_decimal_strings_not_floats(self) -> None:
        dataset = generate_dataset(seed=5, n_entities=20, days=30)
        for row in dataset.rows[:50]:
            assert isinstance(row["amount"], str)
            Decimal(row["amount"])  # must parse as exact decimal

    def test_rejects_inadequate_parameters(self) -> None:
        with pytest.raises(ValueError):
            generate_dataset(n_entities=3)
        with pytest.raises(ValueError):
            generate_dataset(days=2)

    def test_scenario_distribution_covers_multiple_scenarios(self) -> None:
        dataset = generate_dataset(seed=9, n_entities=80, days=90)
        assert len(dataset.scenario_distribution()) >= 6

    def test_rolling_features_are_populated(self) -> None:
        dataset = generate_dataset(seed=13, n_entities=40, days=60)
        populated = [r for r in dataset.rows if r["amount_to_baseline_ratio"] != -1.0]
        assert populated, "rolling features should be computed for most rows"
        assert all(r["velocity_1h"] >= 0 for r in dataset.rows)


class TestSplitting:
    def test_entity_split_has_no_leakage(self) -> None:
        dataset = generate_dataset(seed=17, n_entities=60, days=60)
        split = split_dataset(dataset.rows, strategy=SplitStrategy.ENTITY)
        ok, problems = verify_no_leakage(split, SplitStrategy.ENTITY)
        assert ok, problems

    def test_temporal_split_is_chronological(self) -> None:
        dataset = generate_dataset(seed=19, n_entities=60, days=60)
        split = split_dataset(dataset.rows, strategy=SplitStrategy.TEMPORAL)
        ok, problems = verify_no_leakage(split, SplitStrategy.TEMPORAL)
        assert ok, problems
        train_max = max(r["created_at"] for r in split.train)
        test_min = min(r["created_at"] for r in split.test)
        assert train_max <= test_min

    def test_split_covers_all_rows(self) -> None:
        dataset = generate_dataset(seed=23, n_entities=30, days=40)
        split = split_dataset(dataset.rows, strategy=SplitStrategy.ENTITY)
        assert split.summary()["train"] + split.summary()["validation"] + split.summary()["test"] == len(
            dataset.rows
        )

    def test_empty_input_is_handled(self) -> None:
        split = split_dataset([], strategy=SplitStrategy.ENTITY)
        assert split.summary() == {"train": 0, "validation": 0, "test": 0}

    def test_fraud_rates_are_reported(self) -> None:
        dataset = generate_dataset(seed=29, n_entities=60, days=60)
        split = split_dataset(dataset.rows, strategy=SplitStrategy.ENTITY)
        rates = split.fraud_rates()
        assert set(rates) == {"train", "validation", "test"}
        assert all(0.0 <= value <= 1.0 for value in rates.values())


class TestFeatureEngineering:
    def _transaction(self, **overrides) -> TransactionProjection:
        defaults = {
            "transaction_id": uuid.uuid4(),
            "organization_id": uuid.uuid4(),
            "reference": "TX-1",
            "transaction_type": "INTERNAL_TRANSFER",
            "status": "COMPLETED",
            "amount": Decimal("100.00"),
            "currency": "BRL",
            "functional_amount": Decimal("100.00"),
            "fee_amount": Decimal("0"),
            "source_account_id": uuid.uuid4(),
            "destination_account_id": uuid.uuid4(),
            "created_at": datetime(2026, 6, 1, 12, 0, tzinfo=UTC),
            "completed_at": datetime(2026, 6, 1, 12, 0, tzinfo=UTC),
            "description": "test",
        }
        defaults.update(overrides)
        return TransactionProjection(**defaults)

    def test_feature_contract_is_stable(self) -> None:
        assert len(FEATURE_NAMES) == 27
        assert FEATURE_VERSION == "1.0.0"

    def test_no_identity_features_are_used(self) -> None:
        for forbidden in FORBIDDEN_FEATURES:
            assert forbidden not in FEATURE_NAMES

    def test_vector_matches_the_declared_contract(self) -> None:
        builder = FeatureBuilder()
        vector = builder.build(self._transaction())
        assert len(vector.to_float_list()) == len(FEATURE_NAMES)
        assert set(vector.as_dict()) == set(FEATURE_NAMES)

    def test_missing_history_uses_the_sentinel(self) -> None:
        builder = FeatureBuilder()
        vector = builder.build(self._transaction())
        assert vector.as_dict()["amount_to_baseline_ratio"] == MISSING_SENTINEL
        assert vector.as_dict()["history_size"] == 0.0

    def test_history_populates_rolling_features(self) -> None:
        builder = FeatureBuilder()
        account_id = uuid.uuid4()
        base_time = datetime(2026, 6, 1, 10, 0, tzinfo=UTC)
        for index in range(5):
            builder.observe(
                self._transaction(
                    source_account_id=account_id,
                    amount=Decimal("100.00"),
                    created_at=base_time + timedelta(minutes=index * 10),
                )
            )
        # 55 minutes after the first: all five prior transactions fall inside the
        # rolling 1h window, which is exactly what velocity_1h should report.
        vector = builder.build(
            self._transaction(
                source_account_id=account_id,
                amount=Decimal("900.00"),
                created_at=base_time + timedelta(minutes=55),
            )
        )
        raw = vector.as_dict()
        assert raw["history_size"] == 5.0
        assert raw["velocity_1h"] == 5.0
        assert raw["velocity_24h"] == 5.0
        assert raw["amount_to_baseline_ratio"] == pytest.approx(9.0)

    def test_features_contain_no_nan(self) -> None:
        builder = FeatureBuilder()
        vector = builder.build(self._transaction())
        assert all(not np.isnan(value) and not np.isinf(value) for value in vector.to_float_list())

    def test_future_data_does_not_change_past_features(self) -> None:
        """The leakage contract: truncating the series must not alter a prefix."""
        account_id = uuid.uuid4()
        base_time = datetime(2026, 6, 1, 8, 0, tzinfo=UTC)
        transactions = [
            self._transaction(
                source_account_id=account_id,
                amount=Decimal(str(50 + index * 25)),
                created_at=base_time + timedelta(hours=index),
            )
            for index in range(12)
        ]
        ok, problems = assert_no_future_leakage(transactions)
        assert ok, problems

    def test_matrix_builder_has_expected_shape(self) -> None:
        dataset = generate_dataset(seed=31, n_entities=30, days=40)
        matrix = rows_to_matrix(dataset.rows[:100])
        assert matrix.shape == (100, len(FEATURE_NAMES))
        assert not np.isnan(matrix).any()

    def test_empty_rows_yield_empty_matrix(self) -> None:
        matrix = rows_to_matrix([])
        assert matrix.shape == (0, len(FEATURE_NAMES))


class TestScenarioCatalog:
    def test_shares_sum_to_one(self) -> None:
        total = sum(spec.shares for spec in SCENARIO_CATALOG)
        assert abs(total - 1.0) < 1e-9

    def test_every_scenario_is_documented(self) -> None:
        for spec in SCENARIO_CATALOG:
            assert spec.description
            assert 0.0 <= spec.fraud_rate <= 1.0
            assert 0.0 <= spec.anomaly_rate <= 1.0

    def test_all_scenario_codes_are_covered(self) -> None:
        documented = {spec.code for spec in SCENARIO_CATALOG}
        assert documented == set(Scenario)
