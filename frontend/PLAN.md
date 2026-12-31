# Stage 5 · Training runs

[Scope](../SPEC.md#training-runs) · [Training API](API.md#stage-5--training-runs)

Done when a tiny network trains on the Pi’s CPU and its loss curve appears in the project. Reopening the project restores the run, settings, commit, metrics and saved weight details.

## 1. Define the project interface

Claude builds the back end first. In network repos the compute layer owns root `training.json` and `train.py`. The hub reads settings without executing code. Inside a sandbox, `train` reports step and loss and writes final weights. A fresh sandbox calls `score` with read-only weights and the first date to evaluate. The project computes the metric defined at creation.

Give planning, writing and audit steps the contract, installed packages, limits and a bounded training preview. Keep previews out of web critique. Preserve Stage 4 frozen instructions and fallback. Require small offline tests with invented examples. Older projects remain editable and get migration guidance when training is unavailable.

## 2. Freeze the inputs

**Train** pins clean merged `main`, the config and project score. Serialize availability and acceptance with merges. A manual merge starts no job. Export the pinned commit for each phase. A later merge cannot change the run.

Jason supplies local CSVs such as `SPY.csv` outside Git. The hub checks names, file types and each row’s date. During preparation choose the latest month with at least ten distinct dates across the dataset for final scoring. Exclude later rows. Validate on the immediately preceding calendar month and train on everything earlier. Show the actual boundaries even for historical or partial months. Synthetic projects generate independent examples and skip final scoring.

Store three disjoint filtered partitions once per digest. Mount training alone for training, add validation for validation scoring and add the final month only for final scoring. Older rows provide lookback history. Tests and audit check prediction timing, full horizons and training-only scaling saved with the weights. The hub enforces row access but cannot detect future information hidden in a feature.

**Train** includes validation. **Score final month** requires confirmation showing the dates and all other accepted finals for that range in this project. Explain how repeated use weakens the holdout. Record even failed or stopped requests. Allow one per completed dated run using its original snapshot and weights. Keep final results out of model instructions and automatic comparisons.

## 3. Run and recover jobs

Use one durable FIFO worker for training and scoring, independent of the Barrack worker. Allow one active job per project. Keep archive blocked during either kind of work. Store receipts, phases, attempts, metrics and bounded training diagnostics in SQLite. Keep private snapshots and opaque weights on disk.

Extend the test sandbox with a trusted launcher, a separate profile and a verified startup gate. Keep test limits unchanged. This Pi has 15 GiB usable, so allow one test and one training job together. Use four threads, low CPU weight, 64 tasks, 6 GiB watched PSS and separately bounded memory-backed scratch. Allow 90 minutes for training and 15 per score. Claude measured 2.7 seconds for one step of a 3.16M-parameter transformer. That projects to 45 minutes for 1,000 steps before overhead or contention. Include this estimate in project instructions.

Drain metrics, diagnostics and weights concurrently. Publish verified weights atomically after scope cleanup. Discard scoring diagnostics. Stop targets training or final independently of metric updates. Persist stops before signalling. On restart verify abandoned scopes are gone, reconcile artifacts, finish stops and restart only the interrupted phase. Keep separate loss series per training attempt. Never resume partial weights.

## 4. Show results in the hub

GPT fills **Training results** in `frontend/public` beside **Current task**. Keep Train, active status and Stop reachable while browsing **Past runs**. Show validation and final scores separately, metric direction, settings, commit, dates, weights and training diagnostics. Poll through final scoring. Draw loss against step in accessible inline SVG with a summary, sampling notice and values table. Stack panels on phones.

## 5. Verify before review

- Use temporary repos, a fixed clock, fake CLIs and the real sandbox. Train a seeded CPU linear network for a few steps. Verify live loss, validation, reopen, later merge, changed source data and final scoring from the original inputs.
- Check the nine-to-ten-date transition, December and January boundaries, historical data, missing months, long lookbacks, future rows, unsafe files, final-only symbols and preview isolation. Verify snapshot reuse and synthetic runs.
- Exercise FIFO order, concurrent tests and merges, replay, archive, Stop during metric updates, restart at phase boundaries and final requests out of creation order. Check sampled charts, keyboard navigation, phone layout and stale responses.
- Test read-only mounts with sentinels, broken gates, inherited pipe descriptors, streams larger than pipe buffers, caught report errors, malformed results and reduced resource limits. Use no downloads, paid calls, long jobs or real market data.

Leave Automate, rollback, GPU support and checkpoint resume for later. Stage 6 can compare validation scores on matching inputs. Gemini audits the diff and test results before Jason reviews.
