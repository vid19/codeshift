# CodeShift

CodeShift migrates Node.js JavaScript repositories to TypeScript and records the
process for controlled experiments. The baseline is **M0 + C0 + R1, Planner OFF**:
no persistent memory, current-file context, and validation-feedback repair.

The runner validates each migration candidate with the compiler and the original
test suite. It records per-file outcomes, repair calls, and test regressions.

## Contents

1. [Backend setup](#1-backend-setup)
2. [Prepare a target repository](#2-prepare-a-target-repository)
3. [Run migrations from the command line](#3-run-migrations-from-the-command-line)
4. [Run with the frontend](#4-run-with-the-frontend)
5. [Strategy reference](#5-strategy-reference)
6. [Validation, repair, and CLI options](#6-validation-repair-and-cli-options)
7. [Results and artifacts](#7-results-and-artifacts)
8. [Comparable experiments and sharing](#8-comparable-experiments-and-sharing)
9. [Add a repository](#9-add-a-repository)
10. [Troubleshooting](#10-troubleshooting)
11. [Tests and project layout](#11-tests-and-project-layout)

## 1. Backend setup

Run the commands below from the directory containing `run.py`.
You need Python (development uses 3.11), Git, Node.js, and npm. Node must support
`--import tsx`, which the Validator uses to run mixed JavaScript/TypeScript tests.

### Python environment

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python run.py --help
```

### API credentials

Real LLM calls require an exported `ANTHROPIC_API_KEY`. Either export it in your
shell or copy `.env.example` to `.env`, fill in your key, and load it explicitly:

```bash
cp -n .env.example .env
# Edit .env before the next commands; cp -n preserves an existing file.
set -a
source .env
set +a
```

**The terminal runner does not load `.env` automatically.** Do not commit API keys.
No credentials are needed for offline tests, Planner OFF planning-only runs, or
fake-provider migration with Planner OFF.

## 2. Prepare a target repository

Keep the target checkout outside the CodeShift source tree. The examples below
use a sibling checkout at `../braces-master`; replace it with your repository path.
Use a fixed source version for comparisons.

Install dependencies in the **original target checkout**, not in `runs/.../work`:

```bash
(
  cd ../braces-master
  npm install
  npm install --save-dev --save-exact typescript@7.0.2 tsx@4.23.15 @types/node@24.19.2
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

`configs/braces.json` defaults to `../braces-master`. Pass `--repo-path` to override
it, as in the examples below. Relative paths are resolved from your shell's
current directory, not from the config file's directory.

For the pinned regexp-tree checkout, its package entry loads `dist` while the
migration operates on `src`. If `dist` is absent, create the required symlink:

```bash
(cd ../regexp-tree && ln -s src dist)
```

If `dist` already exists, inspect it before making changes. The expected link is
`dist -> src`; this ensures tests execute the source being migrated.

## 3. Run migrations from the command line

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
random seed. The runner requires a fresh output directory for each execution.

## 4. Run with the frontend

After completing Python and target-repository setup, build the React frontend
and start the FastAPI backend from the repository root.
FastAPI loads the repository's `.env` at startup. An exported
`ANTHROPIC_API_KEY` takes precedence over the value in the file.

### Build the frontend

```bash
npm --prefix frontend ci
npm --prefix frontend run build
```

### Start the backend and open the dashboard

```bash
python -m uvicorn codeshift.api:app --host 127.0.0.1 --port 8765
```

Open `http://127.0.0.1:8765`. Choose a repository config and enter the checkout
path, or use **Browse** on macOS. The dashboard runs the entire configured
migration scope and uses dependencies installed in the checkout. R0, R1, and R2
are available; R1 is the default. Choose
**Fake (offline)** to exercise the workflow without an Anthropic key.
For a new repository, copy `configs/TEMPLATE.json` to a new file under
`configs/` and edit its source folders and test command. Click **Refresh**
below the config selector to update the dropdown.

### API endpoints

| Endpoint | Purpose |
| --- | --- |
| `POST /api/runs` | Start a migration and return its run ID. |
| `GET /api/runs/{id}/progress` | Read structured trace events. Pass the returned `offset` on the next poll. |
| `POST /api/runs/{id}/cancel` | Stop an active dashboard run and retain its progress. |
| `GET /api/runs/{id}/result` | Read `result.json` after the run finishes. |
| `GET /api/runs/{id}/trace` | Download `trace.jsonl`. |

FastAPI serves the React build and API from the same local process. Each
dashboard migration uses the same runner as `python run.py` and writes
artifacts under `runs/dashboard/`. Terminal migrations continue to print
their per-file progress as usual. API docs are available at `/docs`.

Use **Progress** for file activity and cancellation, and **Evaluation** for the
completed run's compilation, tests, token usage, cost, and file outcomes. Rebuild
the frontend after UI changes, restart the backend after Python or `.env` changes,
and refresh the browser. The backend inherits the Node/npm versions on its PATH.

## 5. Strategy reference

### Memory and context

| Strategy | Purpose |
| --- | --- |
| M0 | No persistent migration memory. |
| M2 | Accepted dependency type decisions, constraints, and resolved diagnostics. |
| C0 | No selected cross-file context for initial migration. |
| C1 | Related-file context selected for initial migration. |
| C2 | Imported-symbol signatures, referenced types, and consumer call sites. |

M2 stores accepted type decisions, constraints, and resolved diagnostics by
module. Migration and per-file repair prompts receive available records for
direct imports. The trace records `memory_written` and `memory_recalled`.

```bash
python run.py --config configs/braces.json --memory M2 --context C0 --repair R1 \
  --planner off --provider anthropic --model claude-haiku-5-5 --seed-label memory-1
```

### Optional LLM Planner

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

### R2 root-cause repair

Select R2 with the existing repair flag; R1 remains the default:

```bash
python run.py --config configs/regexp-tree.json \
  --memory M0 --context C0 --repair R2 --planner off \
  --provider anthropic --model claude-haiku-5-5 --seed-label r2-strict-1
```

R2 receives the current task and fresh validation errors, plus whole direct
dependency files from the working copy within `--context-budget`. Diagnostic
references are prioritized; omitted files and reasons are logged. Accepted `.ts`
versions are preferred. Unaccepted dependencies are read-only; transitive
dependencies and files outside the working copy are excluded.

This repair-specific context is supplied even with C0 and `--repair-context off`.
C0/C1/C2 still select initial-migration context. The repair-context switch controls
R1 task prompts; it does not disable R2's own dependency investigation.

Each R2 call diagnoses the likely cause and returns one complete replacement for
the current file or a supplied, already accepted direct dependency. There is no
additional diagnosis call: invalid/empty responses also consume an attempt.
The same `--max-repairs` budget applies to R1 and R2. Model/network retries remain
subject to the existing shared client behavior and retry logging.

R2 keeps valid replacements **provisionally between attempts**. Diagnostics may
change or increase: the next call receives updated source, fresh feedback, and
previous repair targets/rationales. Invalid targets, incomplete replacements, and
malformed responses are still rejected immediately and consume an attempt.

Acceptance is at the **task boundary**: task validation errors must be resolved,
behavioral tests and checked exports must pass, and no new repository diagnostics
may remain relative to the pre-task state. Every provisionally edited dependency's
exports are rechecked, even if a later attempt edits another file. R2 captures that
baseline with one extra compilation before each task; no extra LLM call is added.
Diagnostic comparison uses file/code/message with multiplicity, ignoring position
shifts. Existing unrelated baseline diagnostics do not by themselves block a task.

Provisional changes and decisions are not committed to accepted state until the
task passes. If its budget expires or compiler infrastructure fails, the task's
code, caller edits, dependency edits, and memory roll back together. Successful
dependency repairs update their module's memory record.
Tests, compiler configuration, and unmigrated files cannot be selected as targets.

`trace.jsonl` adds `r2_context`, `r2_diagnosis`, `r2_repair_end`, `r2_validation`,
`r2_task_end`, and `r2_memory_updated` events. An attempt's `provisional` outcome is
not task acceptance; `r2_task_end` records acceptance or rollback. R2 run config
records `r2_acceptance_policy: "task_boundary"` to distinguish earlier experiments.
Normal model/compile/validate events and usage metrics
remain available; R2 calls count as task repair calls. Final repair is the same
existing diagnostic-driven fallback for both R1 and R2, not another root-cause stage.
R2 is verified with mocked responses/validation and real temporary Git checkpoints;
its benefit on actual repositories still needs controlled API-backed experiments.

## 6. Validation, repair, and CLI options

1. Run the original tests before migration. A failure emits a warning and marks the
   final verdict unsuccessful. Check `pre_migration_tests_ok` before interpreting
   behavioral preservation.
2. For each candidate and per-file repair, compile with the generated project
   settings and run the original test suite. The validator checks the target and
   its direct TypeScript consumers. Temporary type imports check named types used
   by JSDoc callers, with failures attributed to the module defining the type.
3. When a CommonJS source module can be loaded, compare its runtime kind and
   enumerable export names and types before and after migration. The trace records
   the baseline probe and each validation outcome. Literal relative imports in
   eligible callers are updated with the target rename in the same checkpoint.
4. R1 sends compiler, export, and test failures to the migration model. R2 can
   instead investigate and patch a shared cause in an accepted direct dependency.
   Both use the same default budget of two repair calls per task.
   Rejected tasks roll back source, caller edits, and memory.
5. Compile and test the full repository after the tasks. Final compiler repairs
   have two attempts per accepted file. Retaining a candidate requires fewer
   diagnostics, no new diagnostic signatures, and passing behavioral validation.

Compiler configuration failures, unexpected exits, and timeouts are distinguished
from file diagnostics. Task-level compiler infrastructure failures abort the run;
final-stage infrastructure failures stop final repair and are recorded in results.
Compiler configuration is regenerated if rollback removes it. The generated
settings include `allowJs: true`, `checkJs: false`, `noEmit: true`, and
`skipLibCheck: true`; `strict` follows `--no-strict`.

| Flag | Effect |
| --- | --- |
| `--repair R0` | No task or final repair calls. Initial migrations still use the selected provider. |
| `--repair R2` | Root-cause task repair: one current-file or accepted direct-dependency replacement per call. Uses the same final-repair fallback as R1. |
| `--repair-context on\|off` | Default `off`. R1 task repairs reuse initial-migration context when enabled; C0 supplies none. R2 selects its own dependency context regardless of this flag. Final repair does not reuse selected context. |
| `--max-repairs N` | Task repair limit, default 2; does not change the fixed final repair limit. |
| `--checkpoint-every N` | Additional checkpoint tests every N processed files, default 0. Per-candidate and final validation still run. |
| `--max-output-tokens N` | Optional ceiling for migration and repair responses. By default the runner queries the model limit and streams the response. The effective value is recorded in `run_start`. |
| `--context-budget N` | Context selection budget, default 16000; also bounds R2 direct-dependency context. C1 and R2 use a four-characters-per-token estimate. |
| `--runs-dir PATH` | Artifact root, default `runs`. |

Exit status is 0 for a successful migration or planning-only run, and 1 for a
completed but unsuccessful migration. Missing repository paths, handled planning
failures, and task-level compiler infrastructure aborts return 2. Other setup/API
errors can still exit separately or produce a traceback without a complete result.

## 7. Results and artifacts

Normal runs write to `runs/<repo>__<M>-<C>-<R>__<seed>/`. Planner ON adds
`__planner-on`; planning-only adds `__planner-only`. Repair context ON adds
`__repair-context-on` and the setting is recorded in the run summary.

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
separately under `planner`.

## 8. Comparable experiments and sharing

Use the same pipeline commit, target checkout, dependency versions, model,
strict mode, two per-file repairs, and Planner OFF for each comparison. Run
five trials per configuration with distinct `--seed-label` values (`run-1` through
`run-5`) for the shared five-run protocol. Change the
strategy being measured and keep the other run settings fixed.

Start with the baseline command above and choose the repository's config.
The prepared targets use these upstream commits and source scopes.

| Config | Upstream commit | Eligible files | Original tests passing |
| --- | --- | ---: | ---: |
| `braces.json` | `e53730e6f935498326c72d768889ac194eedc0e0` | 7 | 894 |
| `webpack-sources.json` | `42cee8e4cdc8893875ebad19580f25500c5ba527` | 27 | 89,991 |
| `regexp-tree.json` | `ae3e1b2f82157437506983de680cf496e6c9e6be` | 45 | 404 |

The shared protocol pins Node 24.11.1, npm 11.6.2,
TypeScript 7.0.2, tsx 4.23.15 and @types/node 24.19.2. Use the freshly
prepared M0-C0-R1 run on the shared pipeline as the comparison baseline.

Webpack runs its native Node test suite with the upstream mappings validation
hook. Regexp-tree uses Jest with its original test files. Link the absent build directory to the current source with `ln -s src dist`
in a fresh regexp-tree checkout. The original package entry, analyzer and tests
then resolve the same source files throughout the migration. The transformer loads migrated TypeScript inside Jest's VM.
The generated parser is included in the 45 eligible files. Its large output
may reach the model's generation limit.

The trace saves the system prompt, migration and repair requests and responses,
model stop reasons, and token usage per call. Per-file repair receives the
current TypeScript and validation feedback. For R1, the repair-context flag controls
whether the prompt includes the source context selected for the file. R2 instead
selects its own direct-dependency context.

The result summary includes the run flags, source and runner commits, checkout
status, installed tool versions, lockfile hash, total elapsed time, and estimated
API cost. Cost uses standard synchronous Haiku 5.5 prices per request, including
its long-prompt tier. Other paid models produce a null estimate. The braces
config uses Mocha JSON, webpack-sources uses Node JUnit, and regexp-tree uses
Jest JSON. These reports retain individual test identities before and after migration.
Other output formats still report suite status.

`type_quality` counts syntax in the final accepted files, including explicit
`any`, suppression directives, assertions, double assertions, and non-null
assertions. Assertion counts identify code to review for safety. The summary
also records whether the generated compiler config changed during the run.

Keep valid unsuccessful runs; do not rerun them because their outcomes look bad.
For infrastructure failures, preserve the failed attempt for diagnosis and follow
the team's retry protocol. Share `result.json` and `trace.jsonl` from each run,
keeping the run-folder names when creating a ZIP.

## 9. Add a repository

1. Check out the target source version outside CodeShift and install its original
   dependencies plus `typescript`, `tsx`, and `@types/node` as above.
2. Copy `configs/TEMPLATE.json` to `configs/<name>.json`.
3. Set `repo` (artifact label), `path`, `source_dirs`, `extra_files`, `test_command`,
   and `exclude` (regex patterns). Check whether source code lives in `lib` or `src`.
4. Use the actual test runner command, including setup hooks. Avoid conflating
   unrelated lint failures with behavioral tests; preserve the original test files.
5. Verify original tests directly with the same `tsx` loader before spending on
   migration. Then run planning-only, a fake smoke run, and a real strict baseline.

## 10. Troubleshooting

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

## 11. Tests and project layout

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
| `codeshift/analyzer.py` | File discovery, dependency and symbol extraction, and deterministic order. |
| `codeshift/imports.py` | Updates eligible literal imports when a file migrates. |
| `codeshift/planner.py` | Optional Planner and common task/plan dataclasses. |
| `codeshift/llm.py` | Shared Anthropic/fake client, Migration Agent prompts and response parsing. |
| `codeshift/strategies.py` | Pluggable Memory and Context interfaces and implementations. |
| `codeshift/validator.py` | Compilation and behavioral test execution. |
| `codeshift/orchestrator.py` | Migration loop, repair stages, checkpoints, and rollback. |
| `codeshift/repair.py` | R2 dependency context, root-cause prompt, allowed-target validation, and diagnostic comparison. |
| `codeshift/slicing.py` | tree-sitter symbol slicing used by C2 (imported symbols, referenced types, call sites). |
| `codeshift/trace.py` | JSONL event logging. |
| `codeshift/reporting.py` | Provenance, test comparisons, migration coverage, and type-quality counts. |
| `run.py`, `configs/` | CLI, artifact serialization, and repository setup. |

The shared baseline uses M0, C0, and R1. M2, C1, C2, R0, and R2 are also available.
C2 includes the signatures of imported symbols, the types those signatures
reference, and call sites of the current file's exports, in that priority order.
The CLI rejects M1 and M3 before migration. `runs/` is gitignored. Share
selected summaries and diagnostic excerpts from the run artifacts.
