"""Offline only. Fit regularized pairwise logistic regression and export four weights."""
from __future__ import annotations

import platform
import random
import statistics
from itertools import combinations
from typing import Any

from .core import Model, Slate, histogram, metrics, split


def compare(groups: list[Slate], incumbent: Model, trial: Model) -> dict[str, Any]:
    left = [metrics(s, incumbent) for s in groups]
    right = [metrics(s, trial) for s in groups]
    delta = [b[0] - a[0] for a, b in zip(left, right, strict=True)]
    mean = statistics.fmean
    rng = random.Random(19)
    # Paired bootstrap at the slate level. Assumes independent judged slates.
    bootstrap = sorted(mean(rng.choices(delta, k=len(delta))) for _ in range(1000))
    return {
        "groups": len(groups),
        "ndcg10_current": mean(x[0] for x in left),
        "ndcg10_trial": mean(x[0] for x in right),
        "ndcg_delta": mean(delta),
        "lower95": bootstrap[24], "upper95": bootstrap[974],
        "p5_delta": mean(x[1] for x in right) - mean(x[1] for x in left),
    }


def fit(groups: list[Slate]) -> dict[str, Any]:
    import numpy as np
    import sklearn
    from sklearn.linear_model import LogisticRegression

    train, validation, test = split(groups)
    design, weights = [], []
    for slate in train:
        pairs = [(i, j) if a > b else (j, i)
                 for (i, a), (j, b) in combinations(enumerate(slate.labels), 2) if a != b]
        if len(pairs) > 128:
            pairs = random.Random(slate.group).sample(pairs, 128)
        for i, j in pairs:
            x, y = slate.features[i], slate.features[j]
            design.append([a-b for a, b in zip(x, y, strict=True)])
            weights.append(1.0 / len(pairs))
    matrix = np.asarray(design, dtype=float)
    X = np.concatenate((matrix, -matrix))
    target = np.repeat([1, 0], len(matrix))
    trials = []
    for c in (.1, 1., 10.):
        clf = LogisticRegression(C=c, fit_intercept=False, max_iter=500, tol=1e-8)
        clf.fit(X, target, sample_weight=np.tile(weights, 2))
        if int(clf.n_iter_[0]) >= 500:
            raise ValueError("Model did not converge")
        coef = tuple(float(v) for v in clf.coef_[0])
        val = statistics.fmean(metrics(s, coef)[0] for s in validation)
        trials.append({"C": c, "weights": coef, "validation_ndcg10": val})
    best = max(trials, key=lambda t: t["validation_ndcg10"])
    return {
        "python": platform.python_version(), "numpy": np.__version__, "sklearn": sklearn.__version__,
        "algorithm": "pairwise-logit-v1", "pairs": len(matrix), "trials": trials,
        "split": [len(train), len(validation), len(test)],
        "weights": best["weights"], "selected_C": best["C"],
        "test": compare(test, None, best["weights"]),
        "reference": histogram([row for s in train for row in s.features]),
    }
