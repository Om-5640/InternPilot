"""Operator commands for local ranking experiments."""
from __future__ import annotations

import argparse
import json
import random
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from . import registry as reg
from .core import parse
from .serve import infer


def example(n: int, start: int = 0) -> list[dict[str, Any]]:
    # A synthetic preference for demonstrated skills. Deliberately unlike production weights.
    data = []
    for t in range(start, start+n):
        rng = random.Random(9300+t)
        items = []
        for i in range(25):
            x = [round(rng.random(), 5) for _ in range(4)]
            value = .24*x[0]+.64*x[1]+.06*x[2]+.06*(1-x[3])+rng.gauss(0, .05)
            items.append({"job": f"j{t}_{i}", "x": x, "y": sum(value > v for v in (.32,.5,.68))})
        dt = datetime(2025, 1, 1, tzinfo=UTC) + timedelta(hours=t)
        data.append({"group": f"q{t}", "at": dt.isoformat(), "items": items})
    return data


def demo(path: Path) -> dict[str, Any]:
    if path.exists():
        raise ValueError("Use a new disposable path")
    reg.init(path, demo=True)
    dataset = reg.snapshot(path, example(100), synthetic=True)
    result = reg.train(path, dataset)
    reg.release(path, "stage", 0, result["run"])
    for slate in parse(example(40, 100)):
        infer(path, list(slate.features), sandbox=True)
    review = reg.snapshot(path, example(50, 140), synthetic=True)
    reg.review(path, review)
    with reg.connect(path) as db:
        report = reg.status(db)
    reg.release(path, "promote", 1)
    slate_rows = list(parse(example(1, 200))[0].features)
    learned = infer(path, slate_rows, sandbox=True)
    reg.release(path, "rollback", 2)
    original = infer(path, slate_rows, sandbox=True)
    with reg.connect(path) as db:
        restored = reg.state(db)
    return {"training": result, "before_promotion": report, "restored": restored,
            "changed_order": learned != original}


def main() -> None:
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--db", type=Path, default=Path(".rankops/registry.sqlite"))
    commands = cli.add_subparsers(dest="action", required=True)
    for action in ("init", "status", "history", "demo"):
        commands.add_parser(action)
    for action in ("stage", "promote", "cancel", "rollback", "baseline"):
        cmd = commands.add_parser(action)
        cmd.add_argument("epoch", type=int)
        if action == "stage":
            cmd.add_argument("key")
    for action in ("train", "review", "show"):
        commands.add_parser(action).add_argument("key")
    cmd = commands.add_parser("snapshot")
    cmd.add_argument("file", type=Path)
    cmd.add_argument("--human-judged", required=True, action="store_true")
    args = cli.parse_args()
    action, path = args.action, args.db
    result: Any
    if action == "demo":
        result = demo(path)
    elif action == "init":
        reg.init(path)
        result = {"initialized": str(path)}
    elif action == "snapshot":
        data = [json.loads(line) for line in args.file.read_text(encoding="utf8").splitlines() if line.strip()]
        result = {"dataset": reg.snapshot(path, data, synthetic=False)}
    elif action == "train":
        result = reg.train(path, args.key)
    elif action == "review":
        result = reg.review(path, args.key)
    elif action in ("show", "status", "history"):
        with reg.connect(path) as db:
            if action == "show":
                result = reg.document(db, "runs", args.key)
            elif action == "status":
                result = reg.status(db)
            else:
                result = {
                    "runs": db.execute("SELECT id,created FROM runs ORDER BY created").fetchall(),
                    "releases": db.execute("SELECT * FROM releases ORDER BY epoch").fetchall(),
                    "reviews": db.execute("SELECT * FROM reviews ORDER BY epoch").fetchall(),
                }
    else:
        result = {"epoch": reg.release(path, action, args.epoch, getattr(args, "key", ""))}
    print(json.dumps(result, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
