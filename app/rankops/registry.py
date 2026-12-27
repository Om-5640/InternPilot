"""Single-host registry. Artifacts, snapshots and release history are append-only."""
from __future__ import annotations

import json
import math
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any, Iterator

from .core import BASE, VERSION, Model, drift, encode, identity, parse

DDL = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS settings(id INTEGER PRIMARY KEY CHECK(id=1), demo INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS datasets(id TEXT PRIMARY KEY, doc TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY, doc TEXT NOT NULL, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS releases(
  epoch INTEGER PRIMARY KEY, active TEXT, shadow TEXT, action TEXT, created REAL);
CREATE TABLE IF NOT EXISTS reviews(
  epoch INTEGER PRIMARY KEY, dataset TEXT UNIQUE, result TEXT);
CREATE TABLE IF NOT EXISTS events(
  epoch INTEGER, created REAL, n INTEGER, overlap REAL, hist TEXT, failed INTEGER);
CREATE INDEX IF NOT EXISTS by_epoch ON events(epoch,created DESC);
"""


@contextmanager
def connect(path: Path, *, create: bool = False, write: bool = False,
            timeout: float = 3.0) -> Iterator[sqlite3.Connection]:
    url = path.resolve().as_uri() + ("?mode=rwc" if create else "?mode=rw")
    with closing(sqlite3.connect(url, uri=True, timeout=timeout)) as db, db:
        if write:
            db.execute("BEGIN IMMEDIATE")
        yield db


def init(path: Path, demo: bool = False) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with connect(path, create=True) as db:
        db.executescript(DDL)
        db.execute("INSERT OR IGNORE INTO settings VALUES(1,?)", (demo,))
        if is_demo(db) != demo:
            raise ValueError("Cannot change registry mode")
        db.execute("INSERT OR IGNORE INTO releases VALUES(0,?,?,?,?)",
                   (BASE, None, "init", time.time()))


def is_demo(db: sqlite3.Connection) -> bool:
    return bool(db.execute("SELECT demo FROM settings WHERE id=1").fetchone()[0])


def state(db: sqlite3.Connection) -> tuple[int, str, str | None]:
    row = db.execute("SELECT epoch,active,shadow FROM releases ORDER BY epoch DESC LIMIT 1").fetchone()
    return row[0], row[1], row[2]


def document(db: sqlite3.Connection, table: str, key: str) -> dict[str, Any]:
    if table not in {"datasets", "runs"}:
        raise ValueError("Invalid collection")
    row = db.execute(f"SELECT doc FROM {table} WHERE id=?", (key,)).fetchone()
    if row is None:
        raise ValueError("Unknown immutable version")
    obj: dict[str, Any] = json.loads(row[0])
    if identity(obj) != key or obj["version"] != VERSION:
        raise ValueError("Artifact integrity or schema mismatch")
    return obj


def model(db: sqlite3.Connection, key: str) -> Model:
    if key == BASE:
        return None
    values = document(db, "runs", key)["weights"]
    if len(values) != 4 or not all(math.isfinite(v) for v in values):
        raise ValueError("Corrupt model")
    return tuple(values)


def snapshot(path: Path, raw: list[dict[str, Any]], *, synthetic: bool) -> str:
    groups = parse(raw)
    by_id = {row["group"]: row for row in raw}
    obj = {"version": VERSION, "synthetic": synthetic, "rows": [by_id[s.group] for s in groups]}
    key = identity(obj)
    with connect(path, write=True) as db:
        if synthetic != is_demo(db):
            raise ValueError("Synthetic and human datasets must stay separate")
        db.execute("INSERT OR IGNORE INTO datasets VALUES(?,?)", (key, encode(obj)))
    return key


def train(path: Path, dataset: str) -> dict[str, Any]:
    from .train import fit

    with connect(path) as db:
        obj = document(db, "datasets", dataset)
        if db.execute("SELECT 1 FROM reviews WHERE dataset=?", (dataset,)).fetchone():
            raise ValueError("Reserved evaluation dataset")
    source = {name: Path(__file__).with_name(name).read_text(encoding="utf8")
              for name in ("core.py", "train.py")}
    result = fit(parse(obj["rows"]))
    run = {**result, "dataset": dataset, "version": VERSION, "code": identity(source),
           "synthetic": obj["synthetic"]}
    key = identity(run)
    with connect(path, write=True) as db:
        if db.execute("SELECT 1 FROM reviews WHERE dataset=?", (dataset,)).fetchone():
            raise ValueError("Reserved evaluation dataset")
        db.execute("INSERT OR IGNORE INTO runs VALUES(?,?,?)", (key, encode(run), time.time()))
    return {"run": key, **run}


def observe(db: sqlite3.Connection, epoch: int, counts: list[list[int]],
            n: int, overlap: float, failed: bool = False) -> None:
    db.execute("INSERT INTO events VALUES(?,?,?,?,?,?)",
               (epoch, time.time(), n, overlap, encode(counts), failed))
    # Bound telemetry cost and retention. No resume, identity, query or posting text.
    db.execute("DELETE FROM events WHERE rowid <= (SELECT max(rowid)-5000 FROM events)")


def status(db: sqlite3.Connection) -> dict[str, Any]:
    epoch, active, shadow = state(db)
    out: dict[str, Any] = {"epoch": epoch, "active": active, "shadow": shadow, "demo": is_demo(db)}
    row = db.execute("SELECT result FROM reviews WHERE epoch=?", (epoch,)).fetchone()
    out["review"] = json.loads(row[0]) if row else None
    records = db.execute(
        "SELECT n,overlap,hist,failed FROM events WHERE epoch=? AND created>=? "
        "ORDER BY created DESC LIMIT 200", (epoch, time.time()-86400*7)
    ).fetchall()
    clean = [r for r in records if not r[3]]
    total = sum(r[0] for r in clean)
    out.update(requests=len(clean), errors=len(records)-len(clean), samples=total,
               top10_overlap=sum(r[1] for r in clean)/len(clean) if clean else None)
    out["drift"] = {}
    if total >= 500 and len(clean) >= 20:
        hist = [json.loads(r[2]) for r in clean]
        pooled = [[sum(counts) for counts in zip(*feat, strict=True)]
                  for feat in zip(*hist, strict=True)]
        for key in (active, shadow):
            if key and key != BASE:
                out["drift"][key] = drift(document(db, "runs", key)["reference"], pooled)
    out["alert"] = any(v >= .25 for d in out["drift"].values() for v in d.values())
    return out


def review(path: Path, key: str) -> dict[str, Any]:
    from .train import compare

    with connect(path) as db:
        epoch, active, shadow = state(db)
        if not shadow:
            raise ValueError("Stage a model first")
        slates = parse(document(db, "datasets", key)["rows"])
        previous = [parse(document(db, "datasets", document(db, "runs", k)["dataset"])["rows"])
                    for k in (active, shadow) if k != BASE]
        for groups in previous:
            used = {j for s in groups for j in s.jobs}
            if groups[-1].at >= slates[0].at or any(used.intersection(s.jobs) for s in slates):
                raise ValueError("Use newer disjoint review data")
        result = compare(slates, model(db, active), model(db, shadow))
    with connect(path, write=True) as db:
        if epoch != state(db)[0]:
            raise ValueError("Release changed during review")
        if db.execute("SELECT 1 FROM runs WHERE json_extract(doc, '$.dataset')=?", (key,)).fetchone():
            raise ValueError("Use a review dataset that has never been used to train")
        db.execute("INSERT INTO reviews VALUES(?,?,?)", (epoch, key, encode(result)))
    return result


def release(path: Path, action: str, expected_epoch: int, key: str = "") -> int:
    with connect(path, write=True) as db:
        epoch, active, shadow = state(db)
        if expected_epoch != epoch:
            raise ValueError("Stale release epoch")
        if action == "stage":
            if not key or key == active or key == BASE or shadow:
                raise ValueError("Choose a new candidate and clear the current shadow first")
            model(db, key)
            if document(db, "runs", key)["synthetic"] != is_demo(db):
                raise ValueError("Wrong model provenance")
            shadow = key
        elif action == "cancel" and shadow:
            shadow = None
        elif action == "promote" and shadow:
            report = status(db)
            trial = document(db, "runs", shadow)["test"]
            check = report["review"]
            if (not check or check["groups"] < 30 or check["lower95"] <= 0
                    or check["p5_delta"] < -.01 or trial["ndcg_delta"] < 0
                    or report["errors"] or report["alert"] or shadow not in report["drift"]):
                raise ValueError("Release gates failed. Inspect status and the stored run.")
            model(db, shadow)
            active, shadow = shadow, None
        elif action == "rollback":
            stack = [BASE]
            for target, action_name in db.execute(
                "SELECT active,action FROM releases ORDER BY epoch"
            ):
                if action_name == "promote":
                    stack.append(target)
                elif action_name == "rollback":
                    stack.pop()
                elif action_name == "baseline":
                    stack = [BASE]
            if len(stack) < 2:
                raise ValueError("No previous model")
            active, shadow = stack[-2], None
            model(db, active)
        elif action == "baseline":
            active, shadow = BASE, None
        else:
            raise ValueError("Incompatible action or no staged candidate")
        db.execute("INSERT INTO releases VALUES(?,?,?,?,?)",
                   (epoch+1, active, shadow, action, time.time()))
        return epoch + 1
