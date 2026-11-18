# CodeShift

CodeShift migrates Node.js JavaScript repositories to TypeScript and records the
process for controlled experiments. The baseline is **M0 + C0 + R1, Planner OFF**:
no persistent memory, current-file context, and compiler-feedback repair.

The core loop has been verified with a real Anthropic migration of `braces` under
strict compilation: 7/7 files accepted, 5 task repair attempts, final compilation
passing, and all 894 original tests passing. This is one repository/run, not a
claim that migration always succeeds. Phase 1 reliability and metrics work remains.

## Set up CodeShift

Run the commands below from the directory containing `run.py`.
You need Python (development uses 3.11), Git, Node.js, and npm. Node must support
`--import tsx`, which the Validator uses to run mixed JavaScript/TypeScript tests.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python run.py --help
```

Real LLM calls require an exported `ANTHROPIC_API_KEY`. Either export it in your
shell or copy `.env.example` to `.env`, fill in your key, and load it explicitly:

```bash
cp -n .env.example .env
# Edit .env before the next commands; cp -n preserves an existing file.
set -a
source .env
set +a
```

**The application does not load `.env` automatically.** Do not commit API keys.
No credentials are needed for offline tests, Planner OFF planning-only runs, or
fake-provider migration with Planner OFF.

## Prepare the target repository

Keep the target checkout outside the CodeShift source tree. The examples below
use a sibling checkout at `../braces-master`; replace it with your repository path.
Use a fixed source version for comparisons.

Install dependencies in the **original target checkout**, not in `runs/.../work`:

```bash
(
  cd ../braces-master
  npm install
  npm install --save-dev typescript tsx @types/node
  ./node_modules/.bin/tsc --version
  ./node_modules/.bin/tsx --version
  NODE_OPTIONS="--import tsx" npx mocha -r ./test/mocha-initialization.js
)
```

The final command is specific to `braces`; use your repository's actual test
command for other targets. For repositories with a lockfile, `npm ci` can replace
`npm install` when restoring their original dependencies. Record the installed
versions and keep them fixed across compared runs.

| Dependency | Why it is needed |
| --- | --- |
| `typescript` | Provides the local compiler used for validation. |
| `tsx` | Loads migrated `.ts` files during tests while other files remain `.js`. |
| `@types/node` | Required by the generated config's `"types": ["node"]`; supplies Node globals and module types. |

CodeShift creates a working copy and links its `node_modules` to this checkout.
Migration edits are made in the working copy; installing dependencies above does
modify the original checkout's package files. Keep test and dependency setup
consistent across experiments.

`configs/braces.json` defaults to `~/repos/braces`. Pass `--repo-path` to override
it, as in the examples below. Relative paths are resolved from your shell's
current directory, not from the config file's directory.

## Run the baseline

### 1. Check deterministic planning without migration

```bash
python run.py \
  --config configs/braces.json \
  --repo-path ../braces-master \
  --planner off --planner-only \
  --seed-label setup-plan-1
```

This analyzes the repository and saves a plan. It needs no API key or target
compiler/test dependencies and does not create a working copy or invoke the
Migration Agent or Validator.

### 2. Exercise the pipeline without API calls

```bash
python run.py \
  --config configs/braces.json \
  --repo-path ../braces-master \
  --planner off --provider fake --no-strict \
  --seed-label smoke-1
```

The fake provider returns the JavaScript unchanged and estimates token usage.
It tests orchestration, validation, repair limits, and rollback; it does **not**
perform real type generation. Files can fail compilation even with `--no-strict`.
A partial migration and exit status 1 are therefore possible and are not proof
that the pipeline is broken. Inspect diagnostics and the final summary.

### 3. Perform a real strict migration

Export your API key first, then run:

```bash
python run.py \
  --config configs/braces.json \
  --repo-path ../braces-master \
  --memory M0 --context C0 --repair R1 \
  --planner off --provider anthropic --model claude-haiku-5-5 \
  --seed-label real-strict-1
```

This incurs API usage for migration and any repair calls. Strict compilation is
**enabled by default**. Omit `--no-strict` for actual evaluation. API success only
means the model responded; compiler and behavioral results determine migration
success.

Use a **new `--seed-label` for each run**. It is an artifact label, not a model
random seed. Reusing the same run directory replaces its working copy and result
files, while `trace.jsonl` is appended, mixing traces from multiple executions.

## Optional LLM Planner

The Analyzer always produces dependency information, symbols, and a deterministic
order. Both Planner modes produce the same typed `MigrationPlan`, containing one
`MigrationTask(file, constraints, rationale)` per source file.

| Setting | Behavior |
| --- | --- |
| `--planner off` (default) | Analyzer order, empty constraints, rationale `"Analyzer-derived order"`; zero Planner LLM calls. |
| `--planner on` | Anthropic generates task order, constraints, and rationale. JSON and exact source-file coverage are validated. |
| `--planner-only` | Saves planning artifacts and exits before migration or validation, in either mode. |
| `--planner-model` | Planner model, default `claude-haiku-5-5`; independent of Migration Agent `--model`. |
| `--provider fake` | Disables real Migration Agent calls only. Planner ON still calls Anthropic. |

Test real planning alone:

```bash
python run.py \
  --config configs/braces.json \
  --repo-path ../braces-master \
  --planner on --planner-only \
  --seed-label llm-plan-1
```

To run real planning followed by real migration, use `--planner on` in the real
baseline command and choose a new seed label. Planner OFF is the baseline for
memory/context/repair comparisons. Planner ON may add constraints even if it
chooses the same file order.

Malformed Planner JSON stops execution explicitly; it is a known reliability gap.
Inspect `plan.json` for the raw response and recorded usage. The shared internal
plan structure does not itself guarantee valid JSON from the LLM. There is no
dynamic replanning or multi-file task execution.

## Validation and repair behavior

1. Run the original tests before migration. A failure currently emits a warning
   and does not stop the run; check `pre_migration_tests_ok` before interpreting
   behavioral preservation.
2. Migrate each file and compile with `tsc --noEmit -p tsconfig.codeshift.json`.
   Task acceptance and task repair use diagnostics attributed to that file only.
3. With R1, attempt up to **2 task repairs** by default. Unresolved tasks are
   rolled back along with their memory snapshot; later tasks still run.
4. Compile the repository after all tasks. With R1, final repair can target only
   accepted `.ts` files directly named by diagnostics, up to **2 attempts per file**.
   Keep a patch only when total diagnostics decrease without introducing new
   file/code/message diagnostics; otherwise restore the previous source.
5. Run the full behavioral suite after compilation and final repair. Test failure
   makes the migration unsuccessful and does not trigger LLM repair.

Compiler configuration failures, unexpected exits, and timeouts are distinguished
from file diagnostics. Task-level compiler infrastructure failures abort the run;
final-stage infrastructure failures stop final repair and are recorded in results.
Compiler configuration is regenerated if rollback removes it. The generated
settings include `allowJs: true`, `checkJs: false`, `noEmit: true`, and
`skipLibCheck: true`; `strict` follows `--no-strict`.

| Flag | Effect |
| --- | --- |
| `--repair R0` | No task or final repair calls. Initial migrations still use the selected provider. |
| `--max-repairs N` | Task repair limit, default 2; does not change the fixed final repair limit. |
| `--checkpoint-every N` | Runs intermediate tests every N processed files; default 0 means final tests only, in addition to the pre-migration suite. |
| `--context-budget N` | Context selection budget, default 16000; current C1 uses a character-based token estimate. |
| `--runs-dir PATH` | Artifact root, default `runs`. |

Exit status is 0 for a successful migration or planning-only run, and 1 for a
completed but unsuccessful migration. Missing repository paths, handled planning
failures, and task-level compiler infrastructure aborts return 2. Other setup/API
errors can still exit separately or produce a traceback without a complete result.

## Artifacts and diagnostics

Normal runs write to `runs/<repo>__<M>-<C>-<R>__<seed>/`. Planner ON adds
`__planner-on`; planning-only adds `__planner-only`.

| Artifact | Contents |
| --- | --- |
| `work/` | Migrated working copy with Git checkpoints for task-accepted files; absent in planning-only runs. Retained final-stage repairs are applied after those task checkpoints. |
| `plan.json` | Common `plan.tasks`, Planner mode/model, raw response, usage, timing, and Analyzer/execution order. |
| `trace.jsonl` | Task events, compiler diagnostics and process output, repair attempts, unresolved errors, and final outcomes. |
| `result.json` | Completed-run summary and per-file outcomes; not produced by planning-only runs or early aborts. |
| `final_tests.log` | Final test output, capped at 20,000 characters with a marker when truncated. |

`migration_success` requires final compilation and tests to pass and every intended
file to be accepted. A passing final compile alone can describe a partial migration
because rejected files are restored as JavaScript.

`repair_iterations` counts task repairs only. `final_repair_iterations`,
`final_repaired_files`, and `final_repair_usage` describe the separate final stage.
Top-level LLM/token totals include task and final repairs; Planner usage is recorded
separately under `planner`. Full experiment metrics are not yet implemented:
unsafe-typing counts, cost estimates, repeated-failure/decision-consistency analysis,
and a report aggregator remain pending.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| `repo not found` | Correct `--repo-path`; the config's default may point to another person's checkout. |
| `ANTHROPIC_API_KEY is not set` | Export it or explicitly load `.env` in the same shell. For zero API calls, use Planner OFF and provider fake. |
| TypeScript not installed | Install `typescript` in the original target checkout. |
| `TS2688: Cannot find type definition file for 'node'` | Install `@types/node` in that checkout; `--no-strict` does not remove this requirement. |
| Tests cannot load `tsx` | Install `tsx` in the target checkout and confirm its original test command and initialization hooks. |
| Fake run rejects files with TS errors | Expected when unchanged JavaScript is not valid TypeScript; fake repair cannot fix types. |
| `Planning failed` with a JSON parsing error | Inspect the raw response in `plan.json`. Use Planner OFF to isolate migration while Planner response reliability is improved. |
| Compiler exits 127 / executable not found | Check the saved compiler stderr and target compiler installation. Update to the current Validator, which resolves relative working-copy paths correctly. |
| Missing `result.json` | Check terminal output and the latest events in `trace.jsonl` for an early abort. |

## Add a repository

1. Check out the target source version outside CodeShift and install its original
   dependencies plus `typescript`, `tsx`, and `@types/node` as above.
2. Copy `configs/TEMPLATE.json` to `configs/<name>.json`.
3. Set `repo` (artifact label), `path`, `source_dirs`, `extra_files`, `test_command`,
   and `exclude` (regex patterns). Check whether source code lives in `lib` or `src`.
4. Use the actual test runner command, including setup hooks. Avoid conflating
   unrelated lint failures with behavioral tests; preserve the original test files.
5. Verify original tests directly with the same `tsx` loader before spending on
   migration. Then run planning-only, a fake smoke run, and a real strict baseline.

## Team handoff and verification

```bash
python -m unittest discover -s tests -v
```

Tests use mocked LLM/compiler responses, plus temporary working-copy checks, with
no API charges. They cover Planner ON/OFF, file coverage, compiler failures and
path handling, task repair, final repair, rollback of final patches, metrics,
output artifacts, and unsuccessful CLI exit status. They do not establish real
migration quality on additional repositories.

| File | Responsibility |
| --- | --- |
| `codeshift/analyzer.py` | File discovery, regex-based import/symbol extraction, deterministic order. |
| `codeshift/planner.py` | Optional Planner and common task/plan dataclasses. |
| `codeshift/llm.py` | Shared Anthropic/fake client, Migration Agent prompts and response parsing. |
| `codeshift/strategies.py` | Pluggable Memory and Context interfaces and implementations. |
| `codeshift/validator.py` | Compilation and behavioral test execution. |
| `codeshift/orchestrator.py` | Migration loop, repair stages, checkpoints, and rollback. |
| `codeshift/trace.py` | JSONL event logging. |
| `run.py`, `configs/` | CLI, artifact serialization, and repository setup. |

M0/C0/R0/R1 are available; M2 and C1 are initial implementations for extension and
verification. M1, M3, and C2 are stubs. The CLI accepts R2, but genuine root-cause
repair is **not implemented**: it currently uses basic task repair and has no R1
final repair stage. Do not report it as an implemented experimental strategy.

Strategy owners should preserve the M0/C0/R1 Planner-OFF baseline and existing
interfaces. Memory snapshots must be restored with task rollback; accepted files
must supply consistent decisions/context to later tasks. Git command return-code
checks and broader memory/context integration verification remain pending.

Further shared work includes LLM response/error reliability, type-quality metrics,
reproducibility metadata, and reporting. Additional strategy development and
verification on other repositories can proceed alongside it. `runs/` is gitignored;
share selected summaries and diagnostic excerpts rather than committing working
copies. A metrics/report generator has not yet been added.
