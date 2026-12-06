# Tri-Mode Coding Task Factory

A generator **and a hermetic verification spine** for coding-agent benchmark tasks.
Instead of hand-writing tasks, this project produces candidate tasks from a real
repository (`pallets/click`), then proves each one is a *valid* task before it is
allowed into a dataset.

Built for the Innodata AI Hackathon, Track 1.

The core idea is simple: a task is only worth something if it **fails before the
fix**, **passes after the fix**, **does not break anything else**, and **cannot be
solved by a shortcut**. Those are the four gates in this repository, and nothing
is saved as valid until it clears all of them.

---

## Table of contents

- [What it does](#what-it-does)
- [The verification gates](#the-verification-gates)
- [Quickstart](#quickstart)
- [CLI reference](#cli-reference)
- [Generation modes](#generation-modes)
- [Pluggable generator engines](#pluggable-generator-engines)
- [Task bundle format](#task-bundle-format)
- [Project layout](#project-layout)
- [Verified results](#verified-results)
- [Running the tests](#running-the-tests)
- [Design notes and gotchas](#design-notes-and-gotchas)
- [Current limitations](#current-limitations)

---

## What it does

1. **Generate** candidate tasks in one of three modes (`ablation`, `timemachine`,
   `rulemixer`), each described below.
2. **Verify** every candidate against four gates on a throwaway copy of the
   repository, in Docker or locally.
3. **Persist** the result as a self-contained bundle: metadata, three patches,
   and a machine-readable `verification.json`.
4. **Report** a generation funnel and a leaderboard so a rejected candidate is
   always traceable to the gate that killed it.

A candidate task is four artifacts:

| Artifact | Purpose |
| --- | --- |
| `base.patch` | Breaks the starting repo — the public API exists, the behaviour does not |
| `gold.patch` | The reference solution |
| `test.patch` | Hidden grading tests |
| `task.json` | Metadata: target files, mode, category, difficulty, problem statement |

The problem statement is scrubbed: symbol names that would give away the
implementation are recorded in `leaked_symbols_removed` and removed from the
prose.

---

## The verification gates

Every gate runs in its own throwaway workspace (a temp copy of the repo at
`base_commit`, patched with `git apply`), so a rejected task never leaves the
reference checkout dirty.

| Gate | Question it answers | Failure means |
| --- | --- | --- |
| **Gate 1** | Does the base repo **fail** the hidden tests? | The task was already solved — it tests nothing |
| **Gate 2** | Does the gold patch **pass** the new tests? | The expected solution does not satisfy the stated behaviour |
| **Gate 3** | Does the gold patch keep the **entire suite** green? | The "fix" is a regression |
| **Gate 4** | Do the tests **kill >= 80% of mutants**? | The tests are weak — a shortcut solution would pass them |

Gate 4 is the anti-shortcut guardrail. It runs `mutmut` over the files named in
`target_files`, limited to the tests touched by `test.patch`, and counts killed
mutants from `mutmut result-ids`. A task whose tests are vague (e.g. asserting
"returns a string") dies here.

Sanity check on the guards: a mutation score is only meaningful if the sandbox
is actually hermetic. Docker verification therefore runs with `--network none`,
`--memory 1g`, `--cpus 1.0` and a read-write mount of the ephemeral workspace
only.

---

## Quickstart

Requirements: Python 3.11+ (developed on 3.12.10), `git`, and optionally Docker
Desktop for hermetic verification.

```bash
git clone https://github.com/kshitijm7-tech/TriTest.git
cd TriTest

python -m venv .venv
# Windows (Git Bash):
source .venv/Scripts/activate
# macOS / Linux:
# source .venv/bin/activate

pip install -r requirements.txt
```

Clone the repository under test and generate a batch of tasks:

```bash
# 1. Clone pallets/click into repos/click (skipped when it already exists)
python -m src.cli seed-demo --force

# 2. Generate and verify candidates
python -m src.cli generate --mode all --count 3 --no-docker

# 3. Re-verify every bundle on disk and print the leaderboard
python -m src.cli verify-all --no-docker
```

`--no-docker` runs the gates on the host interpreter. Drop it to run inside the
sandbox image (see [Docker](#docker-sandbox)) once the daemon is running.

---

## CLI reference

All commands are exposed through `python -m src.cli`.

### `verify <task_dir>`

Runs all four gates for a single bundle, writes `verification.json` next to the
patches, and prints a per-gate table.

```bash
python -m src.cli verify tasks/seed_click_001 --no-docker
python -m src.cli verify tasks/seed_click_001 --no-mutation          # skip Gate 4
python -m src.cli verify tasks/seed_click_001 --min-mutation 90
```

Exit code `0` when the bundle is valid, `1` when any gate fails, `2` on bad
input.

### `verify-all`

Does the same for every directory under `--tasks-dir` that contains a
`task.json`, then prints a leaderboard (gates, mutation score, valid flag) and a
summary (total, valid, pass rate, average mutation score).

```bash
python -m src.cli verify-all --no-docker
python -m src.cli verify-all --tasks-dir tasks --no-docker --min-mutation 85
```

Exit code `0` only when every bundle is valid.

### `generate`

Generates candidates, verifies each one, saves every bundle (valid or not, so a
rejection stays debuggable), and prints the generation funnel.

```bash
python -m src.cli generate --mode all --count 3 --no-docker
python -m src.cli generate --mode ablation --count 5 --no-docker
python -m src.cli generate --mode ablation,timemachine --count 2 --no-docker
python -m src.cli generate --mode rulemixer --count 1 --out-dir tasks --no-mutation
```

| Option | Default | Meaning |
| --- | --- | --- |
| `--mode` | `all` | `all`, or one or more of `ablation`, `timemachine`, `rulemixer` (comma separated) |
| `--count` | `1` | Candidates **per selected mode** — `--mode all --count 3` yields 9 candidates |
| `--out-dir` | `tasks` | Where bundles are written |
| `--repos-dir` | `repos` | Where the `click` checkout lives / is cloned to |
| `--no-docker` | off | Run pytest/mutmut on the host instead of Docker |
| `--no-mutation` | off | Skip Gate 4 (fast iteration only — Gate 4 counts only candidates that cleared gates 1-3) |
| `--min-mutation` | `80.0` | Minimum mutation score to accept |

The funnel always prints these five rows:

```
Candidates Generated
Passed Gate 1 (Base Fail)
Passed Gate 2-3 (Gold + Regression)
Passed Gate 4 (Mutation >= 80%)
Final Valid Bundles Saved
```

Exit code `0` only when every candidate is valid.

### `seed-demo`

Clones `pallets/click` (depth 1) into `repos/click` if needed, then builds the
seed task `tasks/seed_click_001` from the current `HEAD`. It exists to prove the
spine end-to-end before any generator is involved.

```bash
python -m src.cli seed-demo
python -m src.cli seed-demo --force      # regenerate over an existing seed
```

---

## Generation modes

| Mode | Idea | Behaviour it exercises |
| --- | --- | --- |
| `ablation` | Remove a capability from a real API, ask for it back | Text shortening to a character budget (suffix handling) |
| `timemachine` | Recreate a behaviour that a later commit added | Bounded integer parsing with validation and error messages |
| `rulemixer` | Recombine documented rules into a new contract | Precedence resolution across CLI / env / config / default |

Mode does not change the gates — every mode produces the same bundle shape and
is judged by the same four checks.

Built-in fallback families (used when no teammate engine is installed):

| Mode | Modules generated |
| --- | --- |
| `ablation` | `shorten_text`, `clip_text`, `abbreviate_text` |
| `timemachine` | `bounded_int` (1-100), `range_int` (0-10), `limit_int` (5-50) |
| `rulemixer` | `setting_resolver` (default `None`), `output_mode` (default `"text"`), `retry_policy` (default `3`) |

Each variant is a separate module under `src/click/`, so candidates never
collide, and `--count` beyond the variant list keeps cycling with unique module
names.

---

## Pluggable generator engines

`src/generators/__init__.py` is the integration point for the other workstreams.
It dispatches to a module per mode and falls back to the built-in generator:

| Mode | Module | Callable |
| --- | --- | --- |
| `ablation` | `src.generators.ablation_engine` | `generate_ablation_tasks` |
| `timemachine` | `src.generators.timemachine_engine` | `generate_timemachine_tasks` |
| `rulemixer` | `src.generators.rulemixer_engine` | `generate_rulemixer_tasks` |

The callable is invoked as `engine(repo_path=..., count=..., mode=...)`, with
positional `(repo_path, count)` and `(count,)` shapes accepted as a fallback.
It must return `TaskBundle` objects (anything else is discarded). The dispatch
is intentionally forgiving:

- **Module missing** -> built-in generator.
- **Module raises** -> built-in generator.
- **Module returns nothing usable** -> built-in generator.

That means `main` is always runnable: an unfinished engine degrades the output
quality, it never breaks the pipeline.

```python
# src/generators/my_engine.py
from src.schemas.task_bundle import TaskBundle

def generate_ablation_tasks(repo_path, count, mode=None) -> list[TaskBundle]:
    ...
```

---

## Task bundle format

On disk, `tasks/<task_id>/` contains:

```
task.json          # metadata only - no patch bodies, no verification
base.patch         # diff that breaks the starting repository
gold.patch         # reference solution
test.patch         # hidden grading tests
verification.json  # VerificationReport, present only when verified
```

`task.json`:

```json
{
  "task_id": "click_ablation_shorten_text",
  "repo_name": "pallets/click",
  "base_commit": "08b803cf32ceb2ae6a772c62d5da42757a897d44",
  "mode": "ablation",
  "category": "error_handling_edge_cases",
  "difficulty": "medium",
  "problem_statement": "### ...",
  "leaked_symbols_removed": ["_SUFFIX"],
  "target_files": ["src/click/shorten_text.py"]
}
```

`verification.json` is a `VerificationReport`: the three gate booleans, the
mutation score with killed/total counts, wall-clock execution time, `is_valid`,
`failure_reason`, and per-gate logs (truncated head + tail so the failing command
and its error both survive).

Both are read and written through `src/schemas/task_bundle.py`
(`load_task_bundle` / `save_task_bundle`), which is the single source of truth
for the contract used by generation, verification, benchmarking and the
dashboard. Patches are written with LF endings on every platform so
`git apply` never injects CR into the files it recreates.

Categories: `cli_argument_parsing`, `state_env_resolution`,
`type_coercion_validation`, `error_handling_edge_cases`,
`cross_module_interaction`.

---

## Project layout

```
TriTes/
├── src/
│   ├── cli.py                      # typer CLI: verify, verify-all, generate, seed-demo
│   ├── schemas/task_bundle.py      # TaskBundle / VerificationReport contract (LF-safe IO)
│   ├── generators/__init__.py      # engine dispatch + built-in fallback generators
│   ├── verifier/
│   │   ├── sandbox_runner.py       # gates 1-3, gate 4 wiring, throwaway workspaces
│   │   └── mutation_auditor.py     # mutmut orchestration and mutant counting
│   ├── benchmark/                  # multi-model harness + failure taxonomy (members 2/3)
│   └── ...
├── dashboard/                      # Streamlit dashboard over verified bundles
├── docker/Dockerfile.sandbox       # hermetic click + pytest + mutmut image
├── tasks/                          # committed task bundles (seed + generated)
├── tests/                          # schema and verifier test suite
├── repos/                          # reference checkouts (gitignored)
├── reports/                        # verification artifacts (gitignored)
├── requirements.txt
└── pytest.ini
```

---

## Verified results

Measured on `pallets/click` at
`08b803cf32ceb2ae6a772c62d5da42757a897d44`, host execution
(Python 3.12.10, Windows), `--no-docker`:

| Run | Command | Outcome |
| --- | --- | --- |
| Seed task | `verify tasks/seed_click_001 --no-docker` | VALID, all gates pass, 100% mutation (6/6) |
| Batch generation | `generate --mode all --count 3 --no-docker` | 9 candidates, funnel 9 / 9 / 9 / 9 / 9, 9 VALID, exit 0 |
| Full sweep | `verify-all --no-docker` | 10 bundles, all gates pass, 100% mutation, pass rate 100%, exit 0 |
| Unit tests | `python -m pytest` | 15 passed (5 schema, 10 verifier) |

So 10/10 committed bundles are valid, every one at 100% mutation, with the
reference checkout left clean after each run.

---

## Running the tests

```bash
python -m pytest            # 15 tests: schemas + gates + mutation auditor
python -m pytest -q tests/test_verifier.py
```

The verifier tests build temporary git repositories, so they do not touch
`repos/click`.

### Docker sandbox

```bash
docker build -f docker/Dockerfile.sandbox -t click-sandbox:latest .
python -m src.cli verify tasks/seed_click_001        # no --no-docker
```

---

## Design notes and gotchas

These are the things that bite in practice; they are handled in code, and worth
knowing before changing the verifier.

- **Every gate gets a fresh copy.** `SandboxVerifier` copies the checkout into a
  temp directory, `git checkout -f`s the base commit, `git clean -fd`s, and
  applies patches there. The source checkout is never modified.
- **Patches are applied with `git apply --whitespace=nowarn`**, so a task with
  trailing whitespace still verifies, but nothing silently edits the workspace.
- **Only test files from `test.patch` are used as mutation tests.** Running the
  whole suite through mutmut would be slow and would reward tests unrelated to
  the feature.
- **`mutmut` 2.x parsing quirks.** Its `toml` parser fails on
  `pyproject.toml` files that nest inline tables inside arrays
  (`x = [["a", {b = [], c = true}]]`). The auditor hides `pyproject.toml` only
  in that case and restores it in a `finally` block.
- **`mutmut --no-progress` hides the summary line**, so counts are read from
  `mutmut result-ids <status>` rather than scraped from progress output.
- **mutmut exit codes are bit flags** (1 fatal, 2 survived, 4 timeout,
  8 suspicious) — they are not treated as "tests failed".
- **Windows console scripts can be blocked** (`WinError 4551` / "Permission
  denied" under Device Guard), so the toolchain is invoked as
  `python -m pytest` and `python -m mutmut`, and the pytest prefix is probed at
  runtime with a fallback.
- **Terminal output is ASCII.** `rich` crashed on `>=` as a literal glyph under
  cp1252, so comparison text is spelled out.
- **All file writes use LF**, including patches and JSON metadata, so a bundle
  produced on Windows verifies on Linux and inside Docker.

---

## Current limitations

- **Docker verification is unexercised on this machine.** The daemon was not
  running during development, so every recorded result comes from
  `--no-docker` host execution. The image, `--network none`, and the
  containerized mutmut path build/run only once Docker Desktop is started.
- **Mutation timing is host-dependent.** Gate 4 uses a 90 s timeout per audit;
  a slow machine can time out and report a failure rather than a low score.
- **Single target repository.** All generators currently emit tasks against
  `pallets/click`; the schema is repository-agnostic but the engines are not.
- **The built-in generator is a bootstrap, not the submission.** It exists so
  the pipeline and gates can be exercised end-to-end; the teammate engines
  behind the same `generate_candidates` interface are the real generators.
- **Bundle count.** 10 bundles are committed; the dataset target is 30-40.

---

## License

Hackathon project — no license declared yet.
