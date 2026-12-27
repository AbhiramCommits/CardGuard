# Model Card: cardguard risk model v1

- **Model**: LightGBM gradient-boosted trees (binary classifier)
- **Feature schema**: `v1`: `amount_cents, amount_zscore_30d, mcc_share_30d, seconds_since_last, count_1h, count_24h, hour_sin, hour_cos, merchant_new_to_card`
- **Trained at**: 2026-12-27T14:11:03+00:00
- **Trained on synthetic data.** The service loads this model. The test on real card
  fraud is in the README and in `ml/artifacts/ulb_metrics.json`; it does not show that
  this model works on real cards.

## Data

200,416 transactions from `ml/generate_synthetic.py`, 634 fraudulent
(0.32%). Rows are ordered by time: the first 60% train the model, the next 20% stop the
training and set the thresholds, and the last 20% (40,084 rows, 120 fraudulent)
are used only for the numbers below.

## Features

All features use card history strictly before the transaction. `amount_zscore_30d` is the
amount z-score against the card's trailing 30-day mean and standard deviation;
`mcc_share_30d` is the share of the card's 30-day activity at this MCC; `count_1h` and
`count_24h` count earlier authorizations; `seconds_since_last` is the gap to the previous
one; `hour_sin` and `hour_cos` encode the time of day; `merchant_new_to_card` is 1 when the
card has never used the merchant.

## Held-out results

- PR-AUC: 0.984 (95% interval 0.966 to 0.996)
- ROC-AUC: 1.0

| False-positive rate aimed for | On held-out data | Fraud caught |
|---:|---:|---:|
| 0.1% | 0.08% | 98.3% |
| 1.0% | 0.91% | 99.2% |

## Operating thresholds

- `threshold_high` (decline): 0.3519, set to catch 95% of fraud dollars on the
  validation rows. On held-out rows it catches 94.9% of fraud dollars and declines
  0.013% of legitimate transactions (5).
- `threshold_low` (approve below): 0.0165, set to catch 99% of fraud dollars. Scores in
  between go to a reviewer: 0.14% of held-out transactions.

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
