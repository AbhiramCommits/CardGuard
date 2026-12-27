import json
import time
from datetime import UTC, datetime
from pathlib import Path

import joblib
import lightgbm as lgb
import numpy as np
import pandas as pd

from app.risk.features import (
    FEATURE_NAMES,
    FEATURE_SCHEMA_VERSION,
    build_features,
    build_features_batch,
)
from app.risk.model import SCORE_SCALE, RiskModel
from ml.evaluation import (
    evaluate,
    false_positive_rate_at,
    fit,
    recall_at,
    score_latency_ms,
    time_split,
)

ROOT = Path(__file__).resolve().parent
DATA_PATH = ROOT / "data" / "transactions.csv"
ARTIFACT_PATH = ROOT / "artifacts" / "model_v1.joblib"
METRICS_PATH = ROOT / "artifacts" / "metrics.json"
MODEL_CARD_PATH = ROOT.parent / "docs" / "model-card.md"

DECLINE_DOLLAR_RECALL = 0.95
REVIEW_DOLLAR_RECALL = 0.99
# The only service features that the ULB data can also provide.
SHARED_FEATURES = ["amount_cents", "hour_sin", "hour_cos"]


def threshold_for_dollar_recall(
    y: np.ndarray, scores: np.ndarray, amounts: np.ndarray, target: float
) -> float:
    """Highest threshold that still catches *target* of the fraud dollars."""
    order = np.argsort(scores[y])[::-1]
    caught = np.cumsum(amounts[y][order]) / amounts[y].sum()
    return float(scores[y][order][int(np.searchsorted(caught, target - 1e-12))])


def dollar_recall_at(
    y: np.ndarray, scores: np.ndarray, amounts: np.ndarray, threshold: float
) -> float:
    return float(amounts[y & (scores >= threshold)].sum() / amounts[y].sum())


def risk_step_latency_ms(path: Path, df: pd.DataFrame) -> dict[str, dict]:
    """Time what one authorization costs: build features, then score.

    The service looks at up to 1,000 earlier authorizations of the card.
    """
    model = RiskModel(str(path))
    model.load()
    records = [
        {
            "ts": row.ts.to_pydatetime(),
            "amount_cents": row.amount_cents,
            "mcc": row.mcc,
            "merchant_name": row.merchant_name,
        }
        for row in df.head(1001).itertuples()
    ]
    now, timings = records[-1], {}
    for length in (0, 100, 1000):
        history = records[:length]
        samples = []
        for _ in range(500):
            started = time.perf_counter()
            model.score(build_features(now, history))
            samples.append((time.perf_counter() - started) * 1000)
        p50, p95, p99 = np.percentile(samples, [50, 95, 99])
        timings[f"history_{length}"] = {
            "p50": round(p50, 3),
            "p95": round(p95, 3),
            "p99": round(p99, 3),
        }
    return timings


def load_data() -> pd.DataFrame:
    if not DATA_PATH.exists():
        from ml.generate_synthetic import generate

        generate()
    df = pd.read_csv(DATA_PATH, dtype={"mcc": str, "card_id": str, "merchant_id": str})
    df["ts"] = pd.to_datetime(df["ts"], format="mixed", utc=True)
    return df.sort_values("ts").reset_index(drop=True)


def render_model_card(metrics: dict) -> str:
    data, result = metrics["dataset"], metrics["held_out"]
    rows = "\n".join(
        f"| {point['target']:.1%} | {point['actual_on_test']:.2%} | {point['recall']:.1%} |"
        for point in result["at_false_positive_rate"]
    )
    operating = metrics["operating_point"]
    return f"""# Model Card: cardguard risk model v1

- **Model**: LightGBM gradient-boosted trees (binary classifier)
- **Feature schema**: `{metrics["schema_version"]}`: `{", ".join(metrics["feature_names"])}`
- **Trained at**: {metrics["trained_at"]}
- **Trained on synthetic data.** The service loads this model. The test on real card
  fraud is in the README and in `ml/artifacts/ulb_metrics.json`; it does not show that
  this model works on real cards.

## Data

{data["n_rows"]:,} transactions from `ml/generate_synthetic.py`, {data["n_fraud"]:,} fraudulent
({data["fraud_rate"]:.2%}). Rows are ordered by time: the first 60% train the model, the next 20% stop the
training and set the thresholds, and the last 20% ({result["test_rows"]:,} rows, {result["test_fraud"]} fraudulent)
are used only for the numbers below.

## Features

All features use card history strictly before the transaction. `amount_zscore_30d` is the
amount z-score against the card's trailing 30-day mean and standard deviation;
`mcc_share_30d` is the share of the card's 30-day activity at this MCC; `count_1h` and
`count_24h` count earlier authorizations; `seconds_since_last` is the gap to the previous
one; `hour_sin` and `hour_cos` encode the time of day; `merchant_new_to_card` is 1 when the
card has never used the merchant.

## Held-out results

- PR-AUC: {result["pr_auc"]} (95% interval {result["pr_auc_95"][0]} to {result["pr_auc_95"][1]})
- ROC-AUC: {result["roc_auc"]}

| False-positive rate aimed for | On held-out data | Fraud caught |
|---:|---:|---:|
{rows}

## Operating thresholds

- `threshold_high` (decline): {metrics["threshold_high"]:.4f}, set to catch {DECLINE_DOLLAR_RECALL:.0%} of fraud dollars on the
  validation rows. On held-out rows it catches {operating["fraud_dollar_recall"]:.1%} of fraud dollars and declines
  {operating["false_decline_rate"]:.3%} of legitimate transactions ({operating["false_declines"]:,}).
- `threshold_low` (approve below): {metrics["threshold_low"]:.4f}, set to catch {REVIEW_DOLLAR_RECALL:.0%} of fraud dollars. Scores in
  between go to a reviewer: {operating["review_rate"]:.2%} of held-out transactions.

## Known limitations

- The synthetic fraud is built from the same signals the features measure, so these
  numbers say that the pipeline works, not how well it would catch real fraud.
- Serving uses the card's most recent 1,000 authorizations, so very busy cards get a
  shorter window than 30 days.
- Cards with no history score on neutral features: z-score 0, zero counts, merchant new.

## Fairness

Feature values depend on how long a card has existed, so new employees and new cards
differ from established ones. False declines per group were not measured. Measure them by
card age and company before using a model like this for real decisions.
"""


def main() -> None:
    df = load_data()
    features = build_features_batch(df)
    y = df["is_fraud"].astype(bool).to_numpy()
    amounts = df["amount_cents"].to_numpy(dtype=float)
    split = time_split(len(df))

    booster = fit(features, y, split)
    scores = np.asarray(booster.predict(features))
    val, test = split.validation, split.test
    threshold_high, threshold_low = (
        threshold_for_dollar_recall(y[val], scores[val], amounts[val], target)
        for target in (DECLINE_DOLLAR_RECALL, REVIEW_DOLLAR_RECALL)
    )
    shared = features[SHARED_FEATURES]
    shared_scores = np.asarray(fit(shared, y, split).predict(shared))
    in_review = (scores[test] >= threshold_low) & (scores[test] < threshold_high)

    metrics = {
        "schema_version": FEATURE_SCHEMA_VERSION,
        "feature_names": FEATURE_NAMES,
        "trained_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "model_library": f"lightgbm {lgb.__version__}",
        "dataset": {
            "source": "synthetic, ml/generate_synthetic.py",
            "n_rows": len(df),
            "n_fraud": int(y.sum()),
            "fraud_rate": float(y.mean()),
            "median_fraud_amount_cents": float(np.median(amounts[y])),
            "median_legitimate_amount_cents": float(np.median(amounts[~y])),
        },
        "held_out": evaluate(y, scores, split),
        "held_out_amount_and_hour_only": evaluate(y, shared_scores, split),
        "threshold_high": threshold_high,
        "threshold_low": threshold_low,
        "operating_point": {
            "fraud_dollar_recall": round(
                dollar_recall_at(y[test], scores[test], amounts[test], threshold_high),
                4,
            ),
            "fraud_recall": round(recall_at(y[test], scores[test], threshold_high), 4),
            "false_decline_rate": round(
                false_positive_rate_at(y[test], scores[test], threshold_high), 6
            ),
            "false_declines": int((scores[test][~y[test]] >= threshold_high).sum()),
            "review_rate": round(float(in_review.mean()), 5),
        },
        "score_latency_ms": score_latency_ms(booster, features),
    }
    artifact = {
        "model": booster,
        "schema_version": FEATURE_SCHEMA_VERSION,
        "feature_names": FEATURE_NAMES,
        "score_scale": SCORE_SCALE,
        "threshold_low": threshold_low,
        "threshold_high": threshold_high,
        "trained_at": metrics["trained_at"],
        "model_library": metrics["model_library"],
    }
    ARTIFACT_PATH.parent.mkdir(parents=True, exist_ok=True)
    joblib.dump(artifact, ARTIFACT_PATH)
    metrics["risk_step_latency_ms"] = risk_step_latency_ms(ARTIFACT_PATH, df)
    METRICS_PATH.write_text(json.dumps(metrics, indent=2) + "\n")
    MODEL_CARD_PATH.write_text(render_model_card(metrics))
    print(json.dumps(metrics, indent=2))


if __name__ == "__main__":
    main()
