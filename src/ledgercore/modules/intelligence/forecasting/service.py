"""Financial forecasting over daily operational indicators.

Method: start with baselines (moving average), then evaluate a slightly stronger
model (exponential smoothing) and only prefer it when backtesting says it is
actually better. Nothing here claims to predict account balances — forecasts
describe *operational flow*, and the API states that explicitly.

Evaluation discipline:

* **Temporal backtesting only.** Folds are cut chronologically; training on a
  random shuffle would leak the future into the past.
* **Baseline comparison.** A model that does not beat the moving average on the
  held-out folds is reported as not better, not quietly kept.
* **Refusal over fabrication.** Below ``ai_forecast_min_history_days`` the
  service returns an unreliable result with an explicit reason instead of a
  number.
"""

from __future__ import annotations

import math
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import Session

from ledgercore.config import Settings, get_settings
from ledgercore.modules.intelligence.contracts import CoreDataReader, DailyAggregate
from ledgercore.modules.intelligence.models import AIForecast
from ledgercore.shared.observability.metrics import metrics

SUPPORTED_INDICATORS: tuple[str, ...] = (
    "transaction_volume",
    "transaction_count",
    "average_ticket",
    "failure_count",
)

FORECAST_MODEL_CODE = "forecast.operational"


@dataclass(slots=True)
class ForecastPoint:
    day: str
    value: float
    lower: float | None = None
    upper: float | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "day": self.day,
            "value": round(self.value, 4),
            "lower": round(self.lower, 4) if self.lower is not None else None,
            "upper": round(self.upper, 4) if self.upper is not None else None,
        }


@dataclass(slots=True)
class ForecastResult:
    indicator: str
    currency: str | None
    horizon_days: int
    algorithm: str
    points: list[ForecastPoint] = field(default_factory=list)
    total_predicted: float = 0.0
    metrics: dict[str, float] = field(default_factory=dict)
    baseline_metrics: dict[str, float] = field(default_factory=dict)
    is_reliable: bool = True
    limitations: str = ""
    history_days: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "indicator": self.indicator,
            "currency": self.currency,
            "horizon_days": self.horizon_days,
            "algorithm": self.algorithm,
            "points": [p.as_dict() for p in self.points],
            "total_predicted": round(self.total_predicted, 4),
            "metrics": self.metrics,
            "baseline_metrics": self.baseline_metrics,
            "is_reliable": self.is_reliable,
            "limitations": self.limitations,
            "history_days": self.history_days,
        }


# ------------------------------------------------------------------ metrics
def mae(actual: np.ndarray, predicted: np.ndarray) -> float:
    if len(actual) == 0:
        return 0.0
    return float(np.mean(np.abs(actual - predicted)))


def rmse(actual: np.ndarray, predicted: np.ndarray) -> float:
    if len(actual) == 0:
        return 0.0
    return float(math.sqrt(np.mean((actual - predicted) ** 2)))


def smape(actual: np.ndarray, predicted: np.ndarray) -> float:
    """Symmetric MAPE, in percent. Safe when actuals contain zeros.

    Plain MAPE divides by the actual value and is undefined at zero, which is
    common for daily counts. sMAPE is used instead and labelled as such.
    """
    if len(actual) == 0:
        return 0.0
    denominator = np.abs(actual) + np.abs(predicted)
    denominator = np.where(denominator == 0, 1.0, denominator)
    return float(np.mean(2.0 * np.abs(actual - predicted) / denominator) * 100.0)


def mape(actual: np.ndarray, predicted: np.ndarray) -> float | None:
    """Plain MAPE, or ``None`` when it is mathematically inappropriate."""
    if len(actual) == 0 or np.any(actual == 0):
        return None
    return float(np.mean(np.abs((actual - predicted) / actual)) * 100.0)


# ------------------------------------------------------------------- models
def moving_average_forecast(series: np.ndarray, horizon: int, *, window: int = 7) -> np.ndarray:
    """Baseline: mean of the last ``window`` observations, held flat."""
    if len(series) == 0:
        return np.zeros(horizon)
    window = max(1, min(window, len(series)))
    level = float(np.mean(series[-window:]))
    return np.full(horizon, level)


def exponential_smoothing_forecast(
    series: np.ndarray, horizon: int, *, alpha: float = 0.35, trend: bool = True
) -> np.ndarray:
    """Holt's linear method implemented directly (no statsmodels dependency)."""
    if len(series) == 0:
        return np.zeros(horizon)
    if len(series) == 1:
        return np.full(horizon, float(series[0]))

    level = float(series[0])
    slope = float(series[1] - series[0]) if trend else 0.0
    beta = 0.1
    for value in series[1:]:
        previous_level = level
        level = alpha * float(value) + (1 - alpha) * (level + slope)
        slope = beta * (level - previous_level) + (1 - beta) * slope

    # Damped trend: prevents runaway extrapolation on short histories.
    damping = 0.9
    points = []
    current = level
    accumulated = 0.0
    for step in range(1, horizon + 1):
        accumulated += damping**step
        points.append(current + slope * accumulated)
    return np.asarray(points, dtype=float)


def prediction_interval(
    residuals: np.ndarray, horizon: int, *, z: float = 1.96
) -> tuple[np.ndarray, np.ndarray]:
    """Approximate 95% interval from residual dispersion, widening with horizon."""
    if len(residuals) == 0:
        zeros = np.zeros(horizon)
        return zeros, zeros
    sigma = float(np.std(residuals, ddof=1)) if len(residuals) > 1 else float(np.std(residuals))
    steps = np.arange(1, horizon + 1, dtype=float)
    width = z * sigma * np.sqrt(steps)
    return -width, width


# --------------------------------------------------------------- backtesting
@dataclass(slots=True)
class BacktestResult:
    folds: int
    model_metrics: dict[str, float]
    baseline_metrics: dict[str, float]
    improvement: dict[str, float]


def backtest(
    series: np.ndarray,
    *,
    horizon: int,
    folds: int = 3,
    min_train: int = 14,
) -> BacktestResult:
    """Expanding-window temporal backtest.

    Each fold trains on everything up to a cut point and predicts the next
    ``horizon`` observations. No future information is ever available to the
    model.
    """
    n = len(series)
    usable_folds = max(0, min(folds, (n - min_train) // max(1, horizon)))
    if usable_folds <= 0:
        empty = {"mae": 0.0, "rmse": 0.0, "smape": 0.0}
        return BacktestResult(0, dict(empty), dict(empty), dict(empty))

    model_actual: list[np.ndarray] = []
    model_pred: list[np.ndarray] = []
    base_pred: list[np.ndarray] = []

    for fold in range(usable_folds):
        cut = n - (usable_folds - fold) * horizon
        if cut < min_train:
            continue
        train = series[:cut]
        actual = series[cut : cut + horizon]
        if len(actual) < horizon:
            continue
        model_actual.append(actual)
        model_pred.append(exponential_smoothing_forecast(train, horizon))
        base_pred.append(moving_average_forecast(train, horizon))

    if not model_actual:
        empty = {"mae": 0.0, "rmse": 0.0, "smape": 0.0}
        return BacktestResult(0, dict(empty), dict(empty), dict(empty))

    actual_all = np.concatenate(model_actual)
    model_all = np.concatenate(model_pred)
    base_all = np.concatenate(base_pred)

    model_metrics = {
        "mae": round(mae(actual_all, model_all), 4),
        "rmse": round(rmse(actual_all, model_all), 4),
        "smape": round(smape(actual_all, model_all), 4),
    }
    baseline_metrics = {
        "mae": round(mae(actual_all, base_all), 4),
        "rmse": round(rmse(actual_all, base_all), 4),
        "smape": round(smape(actual_all, base_all), 4),
    }
    plain_mape = mape(actual_all, model_all)
    if plain_mape is not None:
        model_metrics["mape"] = round(plain_mape, 4)

    improvement = {
        key: round(
            (baseline_metrics[key] - model_metrics[key]) / baseline_metrics[key] * 100.0, 2
        )
        if baseline_metrics[key]
        else 0.0
        for key in ("mae", "rmse", "smape")
    }
    return BacktestResult(
        folds=len(model_actual),
        model_metrics=model_metrics,
        baseline_metrics=baseline_metrics,
        improvement=improvement,
    )


# ------------------------------------------------------------------- service
class ForecastingService:
    """Generates, evaluates and persists operational forecasts."""

    def __init__(self, session: Session, settings: Settings | None = None) -> None:
        self.session = session
        self.settings = settings or get_settings()

    def _series_for(
        self, aggregates: list[DailyAggregate], indicator: str
    ) -> tuple[list[str], np.ndarray]:
        """Gap-filled daily series for one indicator."""
        if not aggregates:
            return [], np.zeros(0)
        indexed = {row.day: row for row in aggregates}
        days = sorted(indexed)
        start = datetime.fromisoformat(days[0]).date()
        end = datetime.fromisoformat(days[-1]).date()
        labels: list[str] = []
        values: list[float] = []
        cursor = start
        while cursor <= end:
            key = cursor.isoformat()
            row = indexed.get(key)
            labels.append(key)
            values.append(_indicator_value(row, indicator))
            cursor += timedelta(days=1)
        return labels, np.asarray(values, dtype=float)

    def forecast(
        self,
        *,
        organization_id: uuid.UUID,
        reader: CoreDataReader,
        indicator: str,
        currency: str = "BRL",
        horizon_days: int | None = None,
        history_days: int = 90,
        persist: bool = True,
        requested_by: uuid.UUID | None = None,
    ) -> ForecastResult:
        """Produce one forecast, refusing rather than inventing when data is thin."""
        if indicator not in SUPPORTED_INDICATORS:
            from ledgercore.shared.exceptions import ValidationError

            raise ValidationError(
                f"unsupported indicator {indicator}",
                code="forecast_indicator_invalid",
                details={"supported": list(SUPPORTED_INDICATORS)},
            )

        horizon = horizon_days or self.settings.ai_forecast_horizon_days
        horizon = max(1, min(horizon, 365))
        minimum = self.settings.ai_forecast_min_history_days

        aggregates = reader.daily_aggregates(
            organization_id, currency=currency, days=max(history_days, minimum * 2)
        )
        labels, series = self._series_for(aggregates, indicator)

        if len(series) < minimum:
            return ForecastResult(
                indicator=indicator,
                currency=currency,
                horizon_days=horizon,
                algorithm="none",
                points=[],
                is_reliable=False,
                history_days=len(series),
                limitations=(
                    f"Insufficient history: {len(series)} days available, "
                    f"{minimum} required. No forecast was produced."
                ),
            )

        bt = backtest(
            series,
            horizon=min(horizon, max(1, self.settings.ai_forecast_horizon_days)),
            folds=self.settings.ai_forecast_backtest_folds,
        )
        # Prefer exponential smoothing only when it beats the baseline on MAE.
        use_ets = bt.folds > 0 and bt.model_metrics["mae"] <= bt.baseline_metrics["mae"]
        if use_ets:
            algorithm = "HoltLinearSmoothing"
            predictions = exponential_smoothing_forecast(series, horizon)
            metrics_used = bt.model_metrics
        else:
            algorithm = "MovingAverage"
            predictions = moving_average_forecast(series, horizon)
            metrics_used = bt.baseline_metrics

        # Residuals from a one-step walk to size the interval honestly.
        residuals = _walk_forward_residuals(series)
        lower_delta, upper_delta = prediction_interval(residuals, horizon)

        last_day = datetime.fromisoformat(labels[-1]).date()
        points = [
            ForecastPoint(
                day=(last_day + timedelta(days=step + 1)).isoformat(),
                value=float(predictions[step]),
                lower=max(0.0, float(predictions[step]) + float(lower_delta[step])),
                upper=float(predictions[step]) + float(upper_delta[step]),
            )
            for step in range(horizon)
        ]

        limitations = (
            "Forecast of operational flow, not of account balances. Based on "
            f"{len(series)} days of history; assumes the recent regime persists."
        )
        if not use_ets:
            limitations += (
                " The smoothing model did not beat the moving-average baseline in "
                "backtesting, so the simpler baseline is reported."
            )

        result = ForecastResult(
            indicator=indicator,
            currency=currency,
            horizon_days=horizon,
            algorithm=algorithm,
            points=points,
            total_predicted=float(np.sum(predictions)),
            metrics=metrics_used,
            baseline_metrics=bt.baseline_metrics,
            is_reliable=True,
            limitations=limitations,
            history_days=len(series),
        )

        metrics.ai_forecast_generated_total.labels(indicator=indicator).inc()

        if persist:
            self._persist(
                organization_id=organization_id,
                result=result,
                labels=labels,
                requested_by=requested_by,
            )
        return result

    def _persist(
        self,
        *,
        organization_id: uuid.UUID,
        result: ForecastResult,
        labels: list[str],
        requested_by: uuid.UUID | None,
    ) -> AIForecast:
        now = datetime.now(UTC)
        record = AIForecast(
            organization_id=organization_id,
            indicator=result.indicator,
            currency=result.currency,
            granularity="day",
            horizon_days=result.horizon_days,
            model_code=FORECAST_MODEL_CODE,
            algorithm=result.algorithm,
            points=[p.as_dict() for p in result.points],
            total_predicted=Decimal(str(round(result.total_predicted, 4))),
            confidence_level=Decimal("0.950"),
            metrics=result.metrics,
            baseline_metrics=result.baseline_metrics,
            is_reliable=result.is_reliable,
            limitations=result.limitations[:2000],
            history_start=datetime.fromisoformat(labels[0]) if labels else None,
            history_end=datetime.fromisoformat(labels[-1]) if labels else None,
            generated_at=now,
            requested_by=requested_by,
        )
        self.session.add(record)
        self.session.flush()
        return record

    # ------------------------------------------------------------------ reads
    def get(self, organization_id: uuid.UUID, forecast_id: uuid.UUID) -> AIForecast:
        from ledgercore.shared.exceptions import NotFoundError

        record = self.session.get(AIForecast, forecast_id)
        if record is None or record.organization_id != organization_id:
            raise NotFoundError(f"forecast {forecast_id} not found")
        return record

    def list_forecasts(
        self,
        organization_id: uuid.UUID,
        *,
        indicator: str | None = None,
        limit: int = 25,
        offset: int = 0,
    ) -> tuple[list[AIForecast], int]:
        from sqlalchemy import func

        conditions = [AIForecast.organization_id == organization_id]
        if indicator:
            conditions.append(AIForecast.indicator == indicator)
        total = self.session.execute(
            select(func.count(AIForecast.id)).where(*conditions)
        ).scalar_one()
        rows = list(
            self.session.execute(
                select(AIForecast)
                .where(*conditions)
                .order_by(AIForecast.generated_at.desc())
                .limit(limit)
                .offset(offset)
            ).scalars()
        )
        return rows, int(total)


def _indicator_value(row: DailyAggregate | None, indicator: str) -> float:
    if row is None:
        return 0.0
    if indicator == "transaction_volume":
        return float(row.total_volume)
    if indicator == "transaction_count":
        return float(row.transaction_count)
    if indicator == "average_ticket":
        return float(row.average_amount)
    if indicator == "failure_count":
        return float(row.failed_count)
    return 0.0


def _walk_forward_residuals(series: np.ndarray, *, window: int = 14) -> np.ndarray:
    """One-step-ahead residuals, used to size prediction intervals."""
    if len(series) <= window:
        return np.zeros(0)
    residuals = []
    for index in range(window, len(series)):
        train = series[:index]
        prediction = exponential_smoothing_forecast(train, 1)[0]
        residuals.append(float(series[index]) - float(prediction))
    return np.asarray(residuals, dtype=float)


__all__ = [
    "FORECAST_MODEL_CODE",
    "SUPPORTED_INDICATORS",
    "BacktestResult",
    "ForecastPoint",
    "ForecastResult",
    "ForecastingService",
    "backtest",
    "exponential_smoothing_forecast",
    "mae",
    "mape",
    "moving_average_forecast",
    "prediction_interval",
    "rmse",
    "smape",
]
