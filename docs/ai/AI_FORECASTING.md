# AI_FORECASTING

## What is forecast, and what is not

| Forecast | Not forecast |
| --- | --- |
| Transaction volume | Account balances |
| Transaction count | Ledger totals |
| Average ticket | Profit or loss |
| Failure count | Liquidity positions |

The distinction matters: a balance forecast would be a **prediction of an
accounting fact**, which no statistical model can legitimately produce. These
forecasts describe *operational flow* — how much activity to expect — and the API
says so in every response:

> "Forecast of operational flow, not of account balances."

## Models

### Baseline: moving average

```python
level = mean(series[-window:])     # window = 7
forecast = [level] * horizon
```

Flat, deliberately. It is the bar every other model must clear.

### Holt's linear exponential smoothing

```python
level = α·y_t + (1−α)(level + slope)
slope = β(level − previous_level) + (1−β)slope
forecast_h = level + slope · Σ_{i=1..h} φ^i      # φ = 0.9 damping
```

Implemented directly in ~20 lines, with **no statsmodels dependency**. α = 0.35,
β = 0.1, damping φ = 0.9.

The damping term is essential on short histories: an undamped linear trend
extrapolates a three-day spike into a permanent regime.

### Model selection is empirical, not assumed

```python
use_ets = bt.folds > 0 and bt.model_metrics["mae"] <= bt.baseline_metrics["mae"]
```

If smoothing does not beat the moving average in backtesting, **the moving average
is reported**. The response then explains that the more complex model did not
earn its place.

This is the opposite of the usual failure mode, where a complex model is deployed
because it is more sophisticated and nobody checks whether it is better.

## Evaluation

### Temporal backtesting only

```python
for fold in range(usable_folds):
    cut = n − (usable_folds − fold) · horizon
    train = series[:cut]                 # everything before the cut
    actual = series[cut : cut + horizon] # the future it must predict
```

Folds are expanding and strictly chronological. **Random splitting is not
implemented**, because shuffling a time series lets the model see the future and
produces beautiful, worthless metrics.

`test_backtest_respects_chronology` asserts the fold structure, and the forecast
service refuses below `ai_forecast_min_history_days` (default 21) rather than
backtesting on noise. A test confirms the refusal (`test_backtest_refuses_without_history`).

### Metrics

| Metric | When reported |
| --- | --- |
| MAE | Always |
| RMSE | Always |
| sMAPE | Always |
| MAPE | **Only when mathematically valid** |

MAPE divides by the actual value, so it is undefined at zero — which is common
for daily counts. The implementation returns `None` rather than infinity:

```python
def mape(actual, predicted) -> float | None:
    if len(actual) == 0 or np.any(actual == 0):
        return None
```

sMAPE is used instead, and labelled as such, because presenting "infinite MAPE"
or substituting a wrong number would both be misleading.

### Measured result

Temporal backtest, 3 folds, horizon 7, on a synthetic series with trend and noise:

| Model | MAE | RMSE | sMAPE |
| --- | --- | --- | --- |
| Moving average | 8.50 | — | — |
| Holt smoothing | **7.47** | — | — |
| Improvement | **+12.2%** | +13.9% | +12.1% |

A 12% improvement over the baseline is real but modest — which is the honest
outcome for a series with this much noise. The system reports both numbers so a
reader can judge.

## Prediction intervals

```python
sigma = std(one_step_residuals)
width_h = 1.96 · sigma · sqrt(h)
```

Residuals come from a walk-forward one-step-ahead evaluation, not from in-sample
fit (which would be optimistically narrow). The interval widens with the horizon,
which is the correct behaviour: uncertainty compounds.

Intervals are approximate. They assume homoscedastic residuals, which real
financial series violate. The response labels them as approximate.

## Refusal over fabrication

```python
if len(series) < minimum:
    return ForecastResult(
        is_reliable=False,
        points=[],
        limitations=f"Insufficient history: {len(series)} days available, {minimum} required. "
                    "No forecast was produced.",
    )
```

An empty forecast with a reason is more useful than a number computed from five
data points. The API returns `201` with `is_reliable: false` and no points — a
successful request that honestly reports it cannot forecast.

## API

| Endpoint | Purpose |
| --- | --- |
| `POST /api/v1/ai/forecast` | Generate a forecast |
| `GET /api/v1/ai/forecast` | List stored forecasts |
| `GET /api/v1/ai/forecast/{id}` | One forecast |
| `GET /api/v1/ai/forecast-accuracy` | Aggregate accuracy across runs |

```json
POST /api/v1/ai/forecast
{
  "indicator": "transaction_volume",
  "currency": "BRL",
  "horizon_days": 14,
  "history_days": 90
}
```

Response:

```json
{
  "indicator": "transaction_volume",
  "currency": "BRL",
  "horizon_days": 14,
  "algorithm": "HoltLinearSmoothing",
  "points": [{ "day": "2026-07-01", "value": 1523.4, "lower": 1200.1, "upper": 1846.7 }],
  "total_predicted": 21327.6,
  "metrics": { "mae": 7.4697, "rmse": 9.11, "smape": 8.4 },
  "baseline_metrics": { "mae": 8.5024, "rmse": 10.58, "smape": 9.6 },
  "is_reliable": true,
  "limitations": "Forecast of operational flow, not of account balances...",
  "disclaimer": "..."
}
```

## Persistence

`ai_forecasts` stores the indicator, currency, horizon, algorithm, the full point
series, both metric sets, the reliability flag, the limitations text and the
history window. That is enough to audit a forecast months later: which model,
which data range, which accuracy, which caveats.

## Why not Prophet / ARIMA / a neural model

[ADR-014](../adr/ADR-014-training-strategy.md) records it:

* Each adds a heavy dependency (Prophet brings cmdstan; ARIMA needs statsmodels)
  for a domain where the series are short and noisy.
* With ~90 daily points and high variance, a damped Holt model is at the
  complexity limit that the data can support.
* The evaluation protocol is what matters — a complex model evaluated with
  temporal backtesting would still need the same harness, so the marginal cost is
  pure dependency risk.

Reconsidering is explicitly documented as future work, contingent on longer
history.

## Limitations

| Limitation | Consequence |
| --- | --- |
| Univariate only | Cannot use day-of-week, holidays or promotions as regressors |
| No exogenous variables | A marketing campaign is invisible to the model |
| Assumes the recent regime persists | A structural break invalidates the forecast |
| Approximate intervals | Assume homoscedastic residuals |
| Daily granularity | No intra-day forecasting |
| Synthetic evaluation | The 12% improvement is on synthetic data |

## Related

* [ADR-014 Training strategy](../adr/ADR-014-training-strategy.md)
* [AI_DATA_PIPELINE](AI_DATA_PIPELINE.md)
