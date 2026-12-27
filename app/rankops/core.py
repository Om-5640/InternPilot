"""Shared contract for training, offline replay and in-process serving."""
from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

FEATURES = ("semantic", "skills", "response", "ghost")
VERSION = "rank-v1"
BASE = "baseline"
BINS = 10
K = 10
Vector = tuple[float, float, float, float]
Model = tuple[float, ...] | None


def encode(value: Any) -> str:
    return json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":"))


def identity(value: Any) -> str:
    return hashlib.sha256(encode(value).encode()).hexdigest()


def check(x: Vector) -> Vector:
    if len(x) != 4 or any(type(v) not in (int, float) or not 0 <= v <= 1 for v in x):
        raise ValueError("Expected four finite features in [0,1]")
    return x


def score(row: Vector, model: Model) -> float:
    sim, skills, response, ghost = row
    if model is None:
        return min(1.0, .7 * sim + .3 * skills) * response * (1 - min(.7, ghost))
    a, b, c, d = model
    return a * sim + b * skills + c * response + d * ghost


def order(rows: Sequence[Vector], model: Model) -> list[int]:
    # Input order breaks ties, just like MatchingService.
    return sorted(range(len(rows)), key=lambda i: score(rows[i], model), reverse=True)


def histogram(rows: Sequence[Vector]) -> list[list[int]]:
    bins = [[0] * BINS for _ in FEATURES]
    for row in rows:
        for counts, v in zip(bins, row, strict=True):
            counts[min(int(v * BINS), BINS - 1)] += 1
    return bins


def drift(reference: list[list[int]], live: list[list[int]]) -> dict[str, float]:
    """Population stability index, smoothed with a half-count per bin."""
    result = {}
    for name, old, new in zip(FEATURES, reference, live, strict=True):
        a, b = sum(old) + .5 * BINS, sum(new) + .5 * BINS
        psi = 0.0
        for x, y in zip(old, new, strict=True):
            p, q = (x + .5) / a, (y + .5) / b
            psi += (p - q) * math.log(p / q)
        result[name] = round(psi, 6)
    return result


@dataclass(frozen=True)
class Slate:
    group: str
    at: datetime
    jobs: tuple[str, ...]
    features: tuple[Vector, ...]
    labels: tuple[int, ...]


def _token(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", value):
        raise ValueError("Use opaque group and job IDs")
    return value


def parse(data: list[dict[str, Any]]) -> list[Slate]:
    if not data:
        raise ValueError("Empty dataset")
    seen = set()
    slates = []
    for entry in data:
        if set(entry) != {"group", "at", "items"}:
            raise ValueError("Unexpected slate fields")
        group = _token(entry["group"])
        at = datetime.fromisoformat(entry["at"])
        if at.tzinfo is None or group in seen:
            raise ValueError("Use unique slates with timezone-aware timestamps")
        seen.add(group)
        jobs, vectors, labels = [], [], []
        if not 2 <= len(entry["items"]) <= 100:
            raise ValueError("Judge 2 to 100 jobs together")
        for item in entry["items"]:
            if set(item) != {"job", "x", "y"}:
                raise ValueError("Unexpected item fields")
            jobs.append(_token(item["job"]))
            x = item["x"]
            if not isinstance(x, list) or len(x) != 4:
                raise ValueError("Expected four numeric features")
            vec = check((x[0], x[1], x[2], x[3]))
            vectors.append(vec)
            y = item["y"]
            if type(y) is not int or y not in range(4):
                raise ValueError("Relevance must be 0, 1, 2 or 3")
            labels.append(y)
        if len(set(jobs)) != len(jobs) or len(set(labels)) < 2:
            raise ValueError("Need distinct jobs and informative judgments per slate")
        slates.append(Slate(group, at, tuple(jobs), tuple(vectors), tuple(labels)))
    return sorted(slates, key=lambda s: (s.at, s.group))


def split(slates: list[Slate]) -> tuple[list[Slate], list[Slate], list[Slate]]:
    if len(slates) < 15:
        raise ValueError("At least 15 judged groups required")
    n = len(slates) // 5
    parts = slates[:-2*n], slates[-2*n:-n], slates[-n:]
    seen: set[str] = set()
    previous = None
    for part in parts:
        jobs = {j for s in part for j in s.jobs}
        if jobs & seen or (previous and previous >= part[0].at):
            raise ValueError("Job or timestamp crosses a split")
        seen.update(jobs)
        previous = part[-1].at
    return parts


def metrics(slate: Slate, model: Model) -> tuple[float, float]:
    labels = slate.labels
    predicted = order(slate.features, model)
    ideal = sorted(range(len(labels)), key=labels.__getitem__, reverse=True)

    def dcg(indices: list[int]) -> float:
        return sum((2 ** labels[i] - 1) / math.log2(pos + 2)
                   for pos, i in enumerate(indices[:K]))

    top = predicted[:5]
    return dcg(predicted) / dcg(ideal), sum(labels[i] >= 2 for i in top) / len(top)
