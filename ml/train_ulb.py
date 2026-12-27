"""Test the fraud model on real transactions: the ULB credit-card data.

284,807 European card transactions over two days in September 2013. The bank
replaced its features with 28 anonymous components (V1 to V28), and only the
time and the amount are readable. There is no card, merchant or MCC, so the
service's history features cannot be computed. Two models are compared:

* amount and hour of day, the only service features this data can provide;
* the same plus V1 to V28.

Usage: python -m ml.train_ulb
"""

import hashlib
import json
import urllib.request
from pathlib import Path

import numpy as np
import pandas as pd

from ml.evaluation import evaluate, fit, score_latency_ms, time_split

ROOT = Path(__file__).resolve().parent
DATA_PATH = ROOT / "data" / "creditcard.arff"
METRICS_PATH = ROOT / "artifacts" / "ulb_metrics.json"
URL = "https://openml.org/data/v1/download/1673544/creditcard.arff"
MD5 = "178bcf9bb1f31a3dfe12d0e577884add"
COMPONENTS = [f"V{i}" for i in range(1, 29)]
COLUMNS = ["Time", *COMPONENTS, "Amount", "Class"]


def download(path: Path = DATA_PATH) -> None:
    """Fetch the file from OpenML (151 MB) and check it against their MD5."""
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        partial = path.with_suffix(".part")
        urllib.request.urlretrieve(URL, partial)
        partial.rename(path)
    digest = hashlib.md5(usedforsecurity=False)
    with path.open("rb") as handle:
        while block := handle.read(1 << 20):
            digest.update(block)
    if digest.hexdigest() != MD5:
        raise ValueError(f"{path.name} does not match the published checksum")


def read_arff(path: Path) -> pd.DataFrame:
    with path.open() as handle:
        header = 1
        while handle.readline().strip().lower() != "@data":
            header += 1
    frame = pd.read_csv(
        path, skiprows=header, header=None, names=COLUMNS, quotechar="'"
    )
    if not frame["Class"].isin([0, 1]).all() or frame.isna().any().any():
        raise ValueError("unexpected values in the ULB file")
    return frame.sort_values("Time", kind="stable").reset_index(drop=True)


def service_features(frame: pd.DataFrame) -> pd.DataFrame:
    """Amount and time of day. The clock starts at the first transaction."""
    angle = 2 * np.pi * (frame["Time"] / 3600 % 24) / 24
    return pd.DataFrame(
        {
            "amount_cents": frame["Amount"] * 100,
            "hour_sin": np.sin(angle),
            "hour_cos": np.cos(angle),
        }
    )


def main() -> None:
    download()
    frame = read_arff(DATA_PATH)
    y = frame["Class"].astype(bool).to_numpy()
    split = time_split(len(frame))
    readable = service_features(frame)
    everything = pd.concat([readable, frame[COMPONENTS]], axis=1)
    models = {}
    for name, features in (
        ("amount_and_hour_only", readable),
        ("with_bank_features", everything),
    ):
        booster = fit(features, y, split)
        models[name] = {
            "features": features.shape[1],
            "trees": booster.best_iteration,
            "held_out": evaluate(y, np.asarray(booster.predict(features)), split),
            "score_latency_ms": score_latency_ms(booster, features),
        }
    amounts = frame["Amount"].to_numpy()
    metrics = {
        "source": "ULB credit-card fraud, https://www.openml.org/d/1597",
        "n_rows": len(frame),
        "n_fraud": int(y.sum()),
        "fraud_rate": float(y.mean()),
        "hours_covered": round(float(frame["Time"].max() / 3600), 1),
        "median_fraud_amount": float(np.median(amounts[y])),
        "median_legitimate_amount": float(np.median(amounts[~y])),
        "models": models,
    }
    METRICS_PATH.write_text(json.dumps(metrics, indent=2) + "\n")
    print(json.dumps(metrics, indent=2))


if __name__ == "__main__":
    main()
