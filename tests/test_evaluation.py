import numpy as np
import pandas as pd
import pytest

from ml.evaluation import (
    evaluate,
    false_positive_rate_at,
    recall_at,
    threshold_for_false_positive_rate,
    time_split,
)
from ml.train import dollar_recall_at, threshold_for_dollar_recall
from ml.train_ulb import COLUMNS, read_arff, service_features


def test_split_is_in_time_order_and_covers_every_row():
    split = time_split(1003)
    parts = (split.train, split.validation, split.test)
    rows = np.concatenate([np.arange(1003)[part] for part in parts])
    assert rows.tolist() == list(range(1003))


@pytest.mark.parametrize("rate", [0.0, 0.01, 0.1])
def test_threshold_never_exceeds_the_false_positive_rate(rate):
    rng = np.random.default_rng(1)
    y = np.zeros(1000, dtype=bool)
    y[:50] = True
    scores = np.round(rng.random(1000), 1)  # many ties
    threshold = threshold_for_false_positive_rate(y, scores, rate)
    assert false_positive_rate_at(y, scores, threshold) <= rate


def test_dollar_recall_threshold_is_the_highest_that_reaches_the_target():
    y = np.array([True, True, True, False])
    scores = np.array([0.9, 0.5, 0.1, 0.7])
    amounts = np.array([60.0, 35.0, 5.0, 1000.0])
    threshold = threshold_for_dollar_recall(y, scores, amounts, 0.95)
    assert threshold == 0.5
    assert dollar_recall_at(y, scores, amounts, threshold) == pytest.approx(0.95)
    assert threshold_for_dollar_recall(y, scores, amounts, 1.0) == 0.1


def test_reported_threshold_comes_from_validation_rows_only():
    rng = np.random.default_rng(2)
    y = rng.random(5000) < 0.05
    scores = np.where(y, rng.normal(2, 1, 5000), rng.normal(0, 1, 5000))
    split = time_split(5000)
    first = evaluate(y, scores, split)["at_false_positive_rate"][0]["threshold"]
    scores[split.test] += 5
    second = evaluate(y, scores, split)["at_false_positive_rate"][0]
    assert second["threshold"] == first
    assert second["recall"] == 1.0
    assert recall_at(y[split.test], scores[split.test], first) == 1.0


def test_read_arff_and_service_features(tmp_path):
    header = "@relation creditcard\n" + "".join(
        f"@attribute {c} numeric\n" for c in COLUMNS
    )
    row = ",".join(["21600", *["0.5"] * 28, "12.34", "'1'"])
    early = ",".join(["0", *["0.1"] * 28, "1", "'0'"])
    path = tmp_path / "creditcard.arff"
    path.write_text(f"{header}@data\n{row}\n{early}\n")
    frame = read_arff(path)
    assert frame["Class"].tolist() == [0, 1]  # sorted by time
    features = service_features(frame)
    assert features["amount_cents"].iloc[1] == pytest.approx(1234)
    assert features["hour_sin"].iloc[1] == pytest.approx(1.0)  # six hours in
    assert isinstance(features, pd.DataFrame)
