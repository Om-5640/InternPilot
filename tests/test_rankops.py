"""Offline tests using disposable stores. Run with python -m unittest discover."""
from __future__ import annotations

import asyncio
import json
import os
import random
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app.rankops import registry as reg
from app.rankops.__main__ import example
from app.rankops.core import BASE, check, metrics, order, parse, score, split
from app.rankops.serve import features, infer, ranked_feed


class ContractTests(unittest.TestCase):
    def test_no_pii_columns(self):
        raw = example(1)
        raw[0]["email"] = "private"
        with self.assertRaises(ValueError):
            parse(raw)

    def test_numeric_validation(self):
        for bad in (float("nan"), float("inf"), 1.1, -1, True, "0"):
            with self.assertRaises(ValueError):
                check((bad, 0., 0., 0.))

    def test_bad_label_and_duplicate_group(self):
        with self.assertRaises(ValueError):
            parse(example(1) * 2)
        data = example(1)
        data[0]["items"][0]["y"] = None
        with self.assertRaises(ValueError):
            parse(data)

    def test_temporal_group_split(self):
        raw = example(30)
        random.Random(2).shuffle(raw)
        a, b, c = split(parse(raw))
        self.assertLess(a[-1].at, b[0].at)
        self.assertLess(b[-1].at, c[0].at)

    def test_repeated_job_rejected(self):
        raw = example(30)
        raw[-1]["items"][0]["job"] = raw[0]["items"][0]["job"]
        with self.assertRaises(ValueError):
            split(parse(raw))

    def test_ndcg_ties(self):
        data = example(1)
        data[0]["items"].sort(key=lambda i: -i["y"])
        self.assertEqual(metrics(parse(data)[0], (0, 0, 0, 0))[0], 1.0)

    def test_baseline(self):
        self.assertAlmostEqual(score((.8, .6, .5, .9), None), (.7*.8+.3*.6)*.5*.3)
        self.assertEqual(order([(.5, .5, .5, 0.)]*4, None), [0, 1, 2, 3])

    def test_training_serving_feature_contract(self):
        m = SimpleNamespace(matched_skills=["a"], missing_skills=["b"], response_likelihood=.8,
                            ghost_score=.1)
        self.assertEqual(features([m], [.25]), [(.75, .5, .8, .1)])


class PipelineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.root = Path(cls.tmp.name)
        cls.db = cls.root/"template.sqlite"
        reg.init(cls.db, True)
        cls.data = reg.snapshot(cls.db, example(60), synthetic=True)
        cls.run_id = reg.train(cls.db, cls.data)["run"]
        cls.review = reg.snapshot(cls.db, example(40, 100), synthetic=True)
        cls.groups = parse(example(25, 65))

    def setUp(self):
        self.path = self.root / (self._testMethodName + ".sqlite")
        with reg.connect(self.db) as source, reg.connect(self.path, create=True) as target:
            source.backup(target)
        self.rows = list(self.groups[0].features)

    def stage(self):
        reg.release(self.path, "stage", 0, self.run_id)

    def report(self):
        with reg.connect(self.path) as db:
            return reg.status(db)

    def replay(self, drift=False):
        for group in self.groups:
            rows = [(1., 0., 1., 0.)]*25 if drift else list(group.features)
            infer(self.path, rows, sandbox=True)

    def test_reproducible_versions(self):
        key = reg.snapshot(self.path, list(reversed(example(60))), synthetic=True)
        self.assertEqual(key, self.data)
        self.assertEqual(reg.train(self.path, key)["run"], self.run_id)
        changed = example(60)
        changed[0]["items"][0]["x"][0] = .32
        self.assertNotEqual(reg.snapshot(self.path, changed, synthetic=True), key)

    def test_demo_isolation(self):
        with self.assertRaises(ValueError):
            infer(self.path, self.rows)
        with self.assertRaises(ValueError):
            reg.snapshot(self.path, example(1), synthetic=False)
        with self.assertRaises(ValueError):
            reg.init(self.path)

    def test_serving_corrupt_model(self):
        self.stage()
        with reg.connect(self.path, write=True) as db:
            db.execute("UPDATE runs SET doc='{}'")
        self.assertEqual(infer(self.path, self.rows, sandbox=True), order(self.rows, None))
        with reg.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT failed FROM events").fetchone()[0], 1)

    def test_concurrent_stage(self):
        def attempt(_):
            try:
                self.stage()
                return True
            except ValueError:
                return False
        with ThreadPoolExecutor(2) as executor:
            self.assertEqual(sum(executor.map(attempt, range(2))), 1)

    def test_drift_blocks_promotion(self):
        self.stage()
        reg.review(self.path, self.review)
        self.replay(True)
        self.assertTrue(self.report()["alert"])
        with self.assertRaises(ValueError):
            reg.release(self.path, "promote", 1)
        self.assertEqual(self.report()["active"], BASE)

    def test_needs_live_shadow_samples(self):
        self.stage()
        reg.review(self.path, self.review)
        with self.assertRaises(ValueError):
            reg.release(self.path, "promote", 1)
        reg.release(self.path, "cancel", 1)
        self.assertIsNone(self.report()["shadow"])

    def test_skip_review_forbidden(self):
        self.stage()
        self.replay()
        with self.assertRaises(ValueError):
            reg.release(self.path, "promote", 1)

    def test_reject_regression(self):
        self.stage()
        self.replay()
        negative = example(40, 160)
        for slate in negative:
            for item in slate["items"]:
                item["y"] = 3 - item["y"]
        key = reg.snapshot(self.path, negative, synthetic=True)
        self.assertLess(reg.review(self.path, key)["ndcg_delta"], 0)
        with self.assertRaises(ValueError):
            reg.release(self.path, "promote", 1)

    def test_replay_leakage(self):
        self.stage()
        with self.assertRaises(ValueError):
            reg.review(self.path, self.data)
        reg.review(self.path, self.review)
        with self.assertRaises(ValueError):
            reg.train(self.path, self.review)
        with self.assertRaises(sqlite3.IntegrityError):
            reg.review(self.path, self.review)

    def test_release_and_rollback(self):
        before = infer(self.path, self.rows, sandbox=True)
        self.stage()
        self.assertEqual(before, infer(self.path, self.rows, sandbox=True))
        self.replay()
        reg.review(self.path, self.review)
        reg.release(self.path, "promote", 1)
        self.assertNotEqual(before, infer(self.path, self.rows, sandbox=True))
        reg.release(self.path, "rollback", 2)
        self.assertEqual(before, infer(self.path, self.rows, sandbox=True))
        with self.assertRaises(ValueError):
            reg.release(self.path, "rollback", 3)

    def test_no_raw_telemetry(self):
        self.stage()
        self.replay()
        with reg.connect(self.path) as db:
            events = db.execute("SELECT * FROM events").fetchall()
        self.assertNotIn("j65_", json.dumps(events))
        self.assertEqual(sum(json.loads(events[0][4])[0]), 25)

    def test_feed_disabled_or_unavailable(self):
        ms = [SimpleNamespace(expected_value=v) for v in (.1, .4)]
        for path in ("", str(self.root/"absent.db")):
            with patch.dict(os.environ, RANKOPS_DB=path):
                self.assertEqual(asyncio.run(ranked_feed(ms, [], "learned")), ms[::-1])
        self.assertFalse((self.root/"absent.db").exists())

    def test_live_feed_bridge(self):
        ms = [SimpleNamespace(expected_value=v, matched_skills=[], missing_skills=["a"],
                              response_likelihood=.3, ghost_score=.1) for v in (.1, .4)]
        with patch.dict(os.environ, RANKOPS_DB=str(self.path)):
            with patch("app.rankops.serve.infer", return_value=[0, 1]) as mock:
                self.assertEqual(asyncio.run(ranked_feed(ms, [.1, .2], "learned")), ms)
                self.assertEqual(asyncio.run(ranked_feed(ms, [.1, .2], "expected_value")), ms[::-1])
                self.assertEqual(mock.call_count, 2)
            self.assertEqual(asyncio.run(ranked_feed(ms, [.1, .2], "learned")), ms[::-1])

    def test_shadow_topk_matches_full_sort(self):
        self.stage()
        with reg.connect(self.path) as db:
            weights = reg.model(db, self.run_id)
        current = order(self.rows, None)
        challenger = order(self.rows, weights)
        expected = len(set(current[:10]).intersection(challenger[:10])) / 10
        self.assertEqual(infer(self.path, self.rows, sandbox=True), current)
        self.assertEqual(self.report()["top10_overlap"], expected)

    def test_bad_active_falls_back(self):
        self.stage()
        self.replay()
        reg.review(self.path, self.review)
        reg.release(self.path, "promote", 1)
        with reg.connect(self.path, write=True) as db:
            db.execute("UPDATE runs SET doc='{}'")
        self.assertEqual(infer(self.path, self.rows, sandbox=True), order(self.rows, None))
        reg.release(self.path, "rollback", 2)
        self.assertEqual(self.report()["active"], BASE)
