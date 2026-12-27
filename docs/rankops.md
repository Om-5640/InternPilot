# InternPilot ranking experiments and releases

This is the first model pipeline for the internship feed. The application still uses the existing expected-value order by default. The model learns a single set of weights from judged candidate–job matches. Its inputs are personalized. It does not train a separate model per user or infer a hiring probability.

## Reproduce offline

Use the project's Python 3.12+ environment and locked dependencies. From the repository root run the following commands. The demo requires a **new** path and never overwrites a previous experiment.

```sh
python -m unittest discover -s tests -p 'test_rankops.py' -v
python -m app.rankops --db .rankops/demo-1.sqlite demo
python -m app.rankops --db .rankops/demo-1.sqlite history
```

The sandbox uses synthetic judgments favoring skill overlap. It trains on 60 slates, tunes on 20, tests on 20, shadows on 40, reviews on 50 more and rolls back after a sandbox promotion. All slates contain 25 items. This checks plumbing. Never use the synthetic gain as evidence of real user benefit. The serving adapter rejects sandbox registries.

## Collect useful training data

A slate is a set of 2 to 100 openings ranked together for one candidate at one point in time. Supply UTF-8 JSON Lines with one object per line. This minimal example illustrates the schema.

```json
{"group":"slate_001","at":"2026-09-01T10:00:00+05:30","items":[{"job":"job_a","x":[0.89,0.75,0.8,0.12],"y":3},{"job":"job_b","x":[0.52,0.25,0.64,0.25],"y":1}]}
```

Use opaque IDs. Keep raw names, contact information, resumes, text and keys out of the store. Collect judgments with permission. All features must be recorded **before** outcomes are known. In Python use `app.rankops.serve.features(matches, cosine_distances)` before sorting so that item order and distances align. The four numeric values are in [0,1].

1. Clipped cosine similarity between profile and posting.
2. Matched skill count divided by total requirements, using zero for an empty denominator.
3. Current response-likelihood heuristic.
4. Current ghost score.

Use relevance 0 for unsuitable, 1 for marginal, 2 for worth reviewing and 3 for strong. Have a person judge all displayed jobs independently of the algorithm. Unseen or ignored jobs are unlabelled. The CLI rejects constant-label slates, which are uninformative for pairwise learning. This means measured quality applies only to mixed-relevance slates. Keep item order consistent with the source feed before its final sort. Each group must be unique. Use stable job IDs across snapshots. Avoid repeated people and employers in separate evaluation sets, and avoid biased sampling of only successful applications.

The registry stores immutable JSON snapshots keyed by content and version. Input rows are sorted by time and group, with original item order preserved for ties. There is a minimum of 15 slates for training. Approximately 60/20/20 chronological splits keep whole groups together. Shared job IDs or tied timestamps across boundaries are rejected. A review must be later and job-disjoint from the active and staged training datasets. A given review snapshot is consumed once. Manual curation is required to prevent overlap via aliases, alternate exports or correlated slates. Human labels are an operator attestation. No automatic collection of private feedback occurs.

## Train, compare and release

The following commands use the default registry .rankops/registry.sqlite. Substitute the IDs printed by previous commands. Use the same DB path for the worker and backend. Restrict file access and use a persistent local volume. Do not commit the registry or raw datasets.

```sh
python -m app.rankops init
python -m app.rankops snapshot .rankops/train.jsonl --human-judged
python -m app.rankops train DATASET_ID
python -m app.rankops show RUN_ID
python -m app.rankops status
python -m app.rankops stage 0 RUN_ID
```

The training worker fits a regularized pairwise logistic ranker on feature differences. Slates have equal total weight. At most 128 distinct unequal-label pairs per slate are retained, with a deterministic seed. Three regularization strengths compete on validation NDCG@10. Inspect all trial scores, held-out NDCG@10, precision@5 change, feature histograms, code digest, runtime versions and dataset ID in the run record. Repeat training with identical inputs and runtime reuses the same content ID. The data and artifact integrity checks detect accidental modifications. Only numeric JSON weights are served. Inference requires no model downloads, API key, external service or scikit-learn import.

Set RANKOPS_DB to the absolute path of the live registry in the FastAPI worker environment. Restart when enabling or disabling the integration. Until a candidate is promoted, both feed sorts preserve the original order. A staged model is compared against the current ranking without replacing it. After promotion, request the authenticated feed with `sort=learned` to opt into the active model. Existing score fields retain their original meanings. The list order alone changes before pagination. Detail, user filtering, unranked cold-start, research and submission paths are unchanged.

```sh
python -m app.rankops status
python -m app.rankops snapshot .rankops/independent-review.jsonl --human-judged
python -m app.rankops review REVIEW_DATASET_ID
python -m app.rankops status
python -m app.rankops promote 1
python -m app.rankops history
python -m app.rankops rollback 2
```

Use the epoch from status for every release operation. A stale epoch fails instead of writing over another operator. The example uses a fresh registry. Use `cancel EPOCH` to drop a pending shadow, `rollback EPOCH` to restore the preceding active model, or `baseline EPOCH` to reset to deterministic ordering and clear the rollback stack. The release log remains available. No automatic deployment or retraining occurs.

## Interpret monitoring

- Inspect `status` regularly or poll it from a scheduler. It reports the last 200 requests in the current epoch over seven days, top-ten overlap, recorded artifact errors, and feature drift against training histograms. Retention is capped at 5,000 anonymous events. Counts represent exposures and can include repeat requests.
- The detector uses population stability index with ten fixed bins and half-count smoothing. An alert at 0.25 is a starting policy that needs calibration. It measures input drift. Relevance is checked separately with human review. Neither overlap nor drift establishes accuracy.
- Promotion requires at least 20 valid shadow requests and 500 candidate exposures, no recorded artifact errors or drift alert in the window, no negative test NDCG difference, and at least 30 independent review slates. The lower endpoint of the 95% paired bootstrap interval for review NDCG improvement must exceed zero and precision@5 cannot fall by more than 0.01. These are conservative initial thresholds. Ensure independence before interpreting the bootstrap. Keep the review set fresh.
- Serving is in-process with one registry read per request and the telemetry write off the event loop. Requests use baseline ordering if a model cannot be loaded or the 250 ms wait expires. A timeout stops waiting but an already-running thread may finish. Watch `rankops.*` warnings for fallback, lock contention and telemetry failure. Lost events cannot be inferred from the registry alone. Investigate warnings before any release.
- The backend still materializes all candidates. Shadow top-ten uses a bounded heap. The registry is SQLite WAL for a single durable host. Replicas on separate disks require a shared registry implementation. Before a fleet deployment, add centralized monitoring and alerts, storage retention and deletion controls, and run the full PostgreSQL/pgvector integration suite. To recover from a damaged registry unset RANKOPS_DB and restore a known-good backup using SQLite's backup API.
