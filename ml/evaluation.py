"""Training and evaluation shared by the synthetic and the real-data models.

Rows are in time order: the first 60% train the model, the next 20% stop the
training and set the thresholds, and the last 20% are only used for reporting.
"""

import time
from dataclasses import dataclass

import lightgbm as lgb
import numpy as np
import pandas as pd
from sklearn.metrics import average_precision_score, roc_auc_score

SEED = 42
TRAIN_FRACTION = 0.6
VALIDATION_FRACTION = 0.2
FALSE_POSITIVE_RATES = (0.001, 0.01)
BOOTSTRAP_ROUNDS = 1000

LGB_PARAMS = {
    "objective": "binary",
    "metric": "average_precision",
    "learning_rate": 0.02,
    "num_leaves": 15,
    "min_child_samples": 100,
    "feature_fraction": 0.8,
    "bagging_fraction": 0.7,
    "bagging_freq": 1,
    "reg_lambda": 1.0,
    "seed": SEED,
    "deterministic": True,
    "force_row_wise": True,
    "num_threads": 4,
    "verbosity": -1,
}


@dataclass(frozen=True)
class Split:
    train: slice
    validation: slice
    test: slice


def time_split(n_rows: int) -> Split:
    first = int(n_rows * TRAIN_FRACTION)
    second = int(n_rows * (TRAIN_FRACTION + VALIDATION_FRACTION))
    return Split(slice(0, first), slice(first, second), slice(second, n_rows))


def fit(
    features: pd.DataFrame, y: np.ndarray, split: Split, **overrides
) -> lgb.Booster:
    params = LGB_PARAMS | overrides
    train = lgb.Dataset(features.iloc[split.train], label=y[split.train])
    validation = lgb.Dataset(
        features.iloc[split.validation], label=y[split.validation], reference=train
    )
    return lgb.train(
        params,
        train,
        num_boost_round=2000,
        valid_sets=[validation],
        callbacks=[lgb.early_stopping(100, verbose=False)],
    )


def threshold_for_false_positive_rate(
    y: np.ndarray, scores: np.ndarray, rate: float
) -> float:
    """Lowest threshold that flags at most *rate* of the legitimate rows."""
    legitimate = np.sort(scores[~y])[::-1]
    allowed = int(len(legitimate) * rate)
    return float(np.nextafter(legitimate[allowed], np.inf))


def recall_at(y: np.ndarray, scores: np.ndarray, threshold: float) -> float:
    return float((scores[y] >= threshold).mean())


def false_positive_rate_at(
    y: np.ndarray, scores: np.ndarray, threshold: float
) -> float:
    return float((scores[~y] >= threshold).mean())


def _interval(draws: list[float]) -> list[float]:
    return [round(float(edge), 3) for edge in np.percentile(draws, [2.5, 97.5])]


def evaluate(
    y: np.ndarray, scores: np.ndarray, split: Split, seed: int = SEED
) -> dict[str, object]:
    """Report the held-out rows, with thresholds taken from the validation rows."""
    y_val, s_val = y[split.validation], scores[split.validation]
    y_test, s_test = y[split.test], scores[split.test]
    fraud, legitimate = s_test[y_test], s_test[~y_test]
    labels = np.r_[np.ones(len(fraud), bool), np.zeros(len(legitimate), bool)]
    rng = np.random.default_rng(seed)
    thresholds = {
        rate: threshold_for_false_positive_rate(y_val, s_val, rate)
        for rate in FALSE_POSITIVE_RATES
    }
    pr_draws: list[float] = []
    recall_draws: dict[float, list[float]] = {rate: [] for rate in thresholds}
    for _ in range(BOOTSTRAP_ROUNDS):
        fraud_draw = rng.choice(fraud, len(fraud))
        drawn = np.r_[fraud_draw, rng.choice(legitimate, len(legitimate))]
        pr_draws.append(float(average_precision_score(labels, drawn)))
        for rate, threshold in thresholds.items():
            recall_draws[rate].append(float((fraud_draw >= threshold).mean()))
    return {
        "test_rows": len(y_test),
        "test_fraud": int(y_test.sum()),
        "pr_auc": round(float(average_precision_score(y_test, s_test)), 3),
        "pr_auc_95": _interval(pr_draws),
        "pr_auc_of_guessing": round(float(y_test.mean()), 4),
        "roc_auc": round(float(roc_auc_score(y_test, s_test)), 3),
        "at_false_positive_rate": [
            {
                "target": rate,
                "threshold": round(threshold, 4),
                "actual_on_test": round(
                    false_positive_rate_at(y_test, s_test, threshold), 5
                ),
                "recall": round(recall_at(y_test, s_test, threshold), 3),
                "recall_95": _interval(recall_draws[rate]),
            }
            for rate, threshold in thresholds.items()
        ],
    }


def score_latency_ms(
    booster: lgb.Booster, features: pd.DataFrame, rows: int = 5000
) -> dict[str, float]:
    """Time one-row predictions, the way the authorization path scores."""
    matrix = features.iloc[-rows:].to_numpy(dtype=float)
    samples = []
    for row in matrix:
        started = time.perf_counter()
        booster.predict(row.reshape(1, -1))
        samples.append((time.perf_counter() - started) * 1000)
    p50, p95, p99 = np.percentile(samples, [50, 95, 99])
    return {"p50": round(p50, 3), "p95": round(p95, 3), "p99": round(p99, 3)}
