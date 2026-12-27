"""In-process serving, one model snapshot per feed request. No training imports."""
from __future__ import annotations

import asyncio
import heapq
import logging
import os
import sqlite3
from collections.abc import Sequence
from pathlib import Path
from typing import Protocol, TypeVar

from .core import BASE, K, Vector, check, histogram, order, score
from .registry import connect, is_demo, model, observe, state

log = logging.getLogger(__name__)


class Match(Protocol):
    matched_skills: list[str]
    missing_skills: list[str]
    response_likelihood: float
    ghost_score: float
    expected_value: float


T = TypeVar("T", bound=Match)


def features(matches: Sequence[T], distances: Sequence[float]) -> list[Vector]:
    rows = []
    for m, d in zip(matches, distances, strict=True):
        n = len(m.matched_skills)
        if not -1e-6 <= d <= 2.000001:
            raise ValueError("Invalid embedding distance")
        rows.append(check((min(1., max(0., 1.-d)), n / max(1, n+len(m.missing_skills)),
                           m.response_likelihood, m.ghost_score)))
    return rows


def infer(path: Path, rows: list[Vector], *, sandbox: bool = False,
          baseline: list[int] | None = None) -> list[int]:
    if not rows:
        return []
    for row in rows:
        check(row)
    if baseline is None:
        baseline = order(rows, None)
    with connect(path, timeout=.03) as db:
        if is_demo(db) != sandbox:
            raise ValueError("Sandbox and live serving are isolated")
        epoch, active, shadow = state(db)
        try:
            result = baseline if active == BASE else order(rows, model(db, active))
        except (ValueError, KeyError, TypeError, ArithmeticError):
            observe(db, epoch, [], 0, 0., failed=True)
            log.warning("rankops.active_artifact_error")
            return baseline
        if not shadow and active == BASE:
            return result
        overlap = 1.
        if shadow:
            try:
                candidate = model(db, shadow)
                compare = heapq.nlargest(K, range(len(rows)), key=lambda i: score(rows[i], candidate))
                overlap = len(set(compare[:K]).intersection(result[:K])) / min(K, len(rows))
            except (ValueError, KeyError, TypeError, ArithmeticError):
                observe(db, epoch, [], 0, 0., failed=True)
                log.warning("rankops.shadow_artifact_error")
                return result
        try:
            observe(db, epoch, histogram(rows), len(rows), overlap)
        except sqlite3.OperationalError:
            log.warning("rankops.telemetry_unavailable")
        return result


def _apply(path: Path, matches: list[T], distances: list[float], learned: bool) -> list[T]:
    standard = sorted(range(len(matches)), key=lambda i: matches[i].expected_value, reverse=True)
    rows = features(matches, distances)
    ranked = infer(path, rows, baseline=standard)
    return [matches[i] for i in (ranked if learned else standard)]


async def ranked_feed(matches: list[T], distances: list[float], sort: str) -> list[T]:
    path = os.getenv("RANKOPS_DB")
    if path and matches:
        try:
            async with asyncio.timeout(.25):
                return await asyncio.to_thread(_apply, Path(path), matches, distances, sort == "learned")
        except Exception as exc:
            log.warning("rankops.baseline_fallback reason=%s", type(exc).__name__)
    return sorted(matches, key=lambda m: m.expected_value, reverse=True)
