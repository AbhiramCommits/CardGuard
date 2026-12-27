# CardGuard

CardGuard decides in real time whether to approve, decline or review a corporate card payment.
Each request goes through spend policies and a fraud model, and approved money is recorded in a double-entry ledger.
Reviews and hold expiries run as durable Temporal workflows, so a crash can't lose or repeat them.

I ran everything below on my M3 MacBook Air (8 cores, 16 GB).

## Fraud model on real card data

I tested the model on the [ULB credit-card data](https://www.openml.org/d/1597): 284,807 real European card
transactions over two days, 492 of them fraud (0.17%). The first 60% by time trains the model, the next 20%
sets the thresholds, and the last 20% gives these numbers.

| Data and features | PR-AUC | Fraud caught at 0.1% false positives | At 1% |
|---|---:|---:|---:|
| **Real**, amount and time only | 0.003 (0.002 to 0.004) | 0% (0% to 0%) | 0% (0% to 0%) |
| **Real**, plus the bank's 28 hidden features | 0.788 (0.701 to 0.869) | 80% (71% to 89%) | 87% (79% to 93%) |
| Synthetic, amount and time only | 0.211 (0.165 to 0.287) | 14% (8% to 21%) | 63% (55% to 72%) |
| Synthetic, all 9 service features | 0.984 (0.966 to 0.996) | 98% (96% to 100%) | 99% (98% to 100%) |

Brackets are 95% intervals. The false-positive rates are targets set on the validation rows; the rates
reached on the test rows are in [`ulb_metrics.json`](ml/artifacts/ulb_metrics.json) and [`metrics.json`](ml/artifacts/metrics.json).

What changed from synthetic to real:

- **Amount stops helping.** My generator makes fraud large: a median of $792 against $89 for normal
  payments. Real fraud is smaller than normal: a median of €9.25 against €22.00.
- **The signal is in features I don't have.** With the bank's anonymous features the same model works well.
  With only amount and time it catches nothing at these rates.
- **The history features are still untested on real data.** ULB has no card, merchant or category, so
  spending pattern, velocity and new-merchant features can't be computed from it.

The service therefore still runs the model trained on synthetic data. Its scores show that the
pipeline works, not that it would catch real fraud. Details are in the [model card](docs/model-card.md).

Working on this turned up a bug: training and serving both applied a sigmoid to a score that was already a
probability, so every score fell between 0.50 and 0.73. The thresholds had also been picked on the test rows. Both are fixed.

## Latency

Building the features and scoring one payment:

| Card history | p50 | p95 | p99 |
|---|---:|---:|---:|
| No earlier authorizations | 0.04 ms | 0.05 ms | 0.06 ms |
| 100 earlier authorizations | 0.49 ms | 0.76 ms | 1.39 ms |
| 1,000 earlier authorizations (the limit) | 4.32 ms | 4.43 ms | 4.54 ms |

The model call itself takes 0.03 ms with the 31 real-data features, the same as with the 9 service features.

Whole requests, with k6 ramping to 50 requests a second against four API workers, PostgreSQL and Temporal in Docker:

| Scenario | Requests | Failed | p50 | p95 | p99 |
|---|---:|---:|---:|---:|---:|
| Mixed approve, decline and review | 3,550 | 0 | 20 ms | 67 ms | 205 ms |
| Retry storm, about 20% repeated requests | 3,549 | 0 | 18 ms | 74 ms | 347 ms |

The retry storm answered 763 repeats from the stored response. I ran both before fixing a bug that stopped
review and expiry workflows from finishing, so that background work is not part of the load.

## How it works

```mermaid
flowchart LR
    subgraph clients[" "]
        R[Card network / merchant gateway]
        RV[Human reviewer]
    end

    subgraph api["API (Flask + gunicorn)"]
        AUTH["POST /v1/authorizations"]
        CAP["capture / reverse"]
        REV["review-decision / review-status"]
    end

    subgraph decide["Decisioning"]
        POL["Policy rules<br/>MCC, limits, velocity"]
        ML["LightGBM model<br/>fraud score"]
    end

    subgraph data["PostgreSQL 16"]
        AUTHZ[(authorizations)]
        LEDGER[(double-entry ledger)]
        IDEM[(idempotency records)]
    end

    subgraph temporal["Temporal"]
        RW[ReviewWorkflow]
        HE[HoldExpiryWorkflow]
        W[Worker: cardguard-risk]
    end

    R -->|"auth request (idempotency key)"| AUTH
    AUTH --> POL --> ML
    ML -->|decline| R
    ML -->|approve| LEDGER
    ML -->|review| RW
    RW --> W --> LEDGER
    HE --> W --> LEDGER
    RV --> REV --> RW
    AUTH --> IDEM
    CAP --> LEDGER
    REV --> RW
```

- **Money** is stored as whole cents. Every posting has equal debits and credits, and balances are always computed from the entries.
- **Retries** are safe: a repeated request returns the stored response, and a database constraint blocks a second posting.
- **Temporal** handles only reviews and hold expiries. Approvals and declines don't wait for a workflow to finish.

## API

| Endpoint | Method | Purpose |
|---|---|---|
| `/v1/authorizations` | POST | Authorization + risk decision. Body: `idempotency_key`, `card_token`, `merchant_name`, `mcc`, `amount_cents`, `timestamp`. Returns `authorization_id` (uuid), `decision` (`approve`\|`decline`\|`review`), `decision_reason`, `risk_score`, `latency_ms`. Replays return the stored response with header `Idempotent-Replay: true`; the same key with a different body is a `409`. |
| `/v1/authorizations/<id>/capture` | POST | Capture the hold (`amount_cents <= held`); partial capture releases the remainder. Over-capture is a `409`. |
| `/v1/authorizations/<id>/reverse` | POST | Reverse captured and held amounts back to available credit. |
| `/v1/authorizations/<id>/review-decision` | POST | Signal the running `ReviewWorkflow`: `{"decision": "approve"\|"decline", "reviewer_id", "note"}`. |
| `/v1/authorizations/<id>/review-status` | GET | Query the workflow state: `pending_review`, `approved`, `declined`, or `auto_declined`. |
| `/v1/accounts/<id>/balance` | GET | Derived account balance computed from ledger entries. |
| `/healthz`, `/readyz` | GET | Liveness / readiness (readiness checks the database). |

`/metrics` serves Prometheus metrics. All `/v1/` routes need an `X-Api-Key` header and are rate limited.

## How to run

You need Docker and [uv](https://docs.astral.sh/uv/). The load tests also need k6.

```sh
make train       # generate synthetic data and train the model the service loads
make up          # PostgreSQL, Temporal, API and worker
make migrate
make seed
make test

make train-real  # download the ULB data (151 MB) and test on it
make demo        # approve, decline, review, capture and expiry
make demo-crash  # kill the worker during a review and check that it recovers
make loadtest
```

The test suite empties the database in `TEST_DATABASE_URL`, which defaults to `cardguard_test` on port 5432.

## Validated and not validated

Validated: the ledger stays balanced under random sequences of holds, captures, reversals and expiries;
repeated requests never post twice; and CI runs both demos on the full stack.

Not validated:

- The service's own fraud features on real data.
- The Terraform in [`infra/`](infra/README.md). I have not deployed it.
- False declines by group, such as new cards against old ones.

## Limitations

- The ULB test rows hold only 75 frauds from a two-day window, so the intervals are wide.
- Rate limits are kept in each API process, not shared between them.
- If Temporal is down, a payment is still answered but its review or expiry workflow is not started.

## What I learned

- TODO
- TODO
- TODO
