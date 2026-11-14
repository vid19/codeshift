# CodeShift

Agentic JavaScript-to-TypeScript migration, built as a controlled experiment.
The migration loop is fixed; only the **memory**, **context** and **repair**
strategies change between runs, which is what lets a difference in results be
attributed to the strategy rather than to the surrounding system.

## Status: Phase 1 complete

Working end to end on `braces` with M0 + C0 + R1. Verified with a fake model
provider (no API key, no cost):

| Check | Result |
| --- | --- |
| Dependency ordering | `constants, utils, compile, stringify, expand, parse, index` |
| Pre-migration tests | 894 passing |
| Migration, validation, repair, rollback | working |
| Tests after a partial migration | 894 passing |
| Context selection (C1) | selects real neighbours, prefers already-migrated `.ts` |

## Setup

```bash
pip install -r requirements.txt
export ANTHROPIC_API_KEY=...
```

**Each repository also needs two dev dependencies**, both discovered the hard
way in Phase 1:

```bash
cd ~/repos/braces
npm install --save-dev tsx @types/node
```

* `tsx` lets the test runner resolve `./utils` to `utils.ts`. Without it, Node
  cannot find a migrated file and the suite dies after the first migration.
* `@types/node` provides `module`, `require`, `process` and `Buffer`. Without
  it every CommonJS file fails with TS2591.

## Running

```bash
# no API key, no cost: proves the pipeline works
python run.py --config configs/braces.json --provider fake --no-strict

# a real run, cheap model
python run.py --config configs/braces.json --memory M0 --context C0 --repair R1 \
              --provider anthropic --model claude-haiku-5-5
```

Useful flags: `--repo-path` overrides the config, `--max-repairs` sets the
repair limit k, `--checkpoint-every N` runs the test suite every N files,
`--seed-label` distinguishes repeat runs, `--no-strict` disables strict mode
for smoke testing only.

Each run writes to `runs/<repo>__<M>-<C>-<R>__<seed>/`:

* `work/` the migrated working copy, one git commit per accepted file
* `trace.jsonl` every event; all trajectory metrics come from here
* `result.json` the summary and per-file outcomes

## Layout

| File | Role in the architecture |
| --- | --- |
| `codeshift/analyzer.py` | Repository Analyzer: import graph, symbols, migration order |
| `codeshift/strategies.py` | **Memory Manager and Context Manager: the swappable slots** |
| `codeshift/llm.py` | Migration Agent: prompts, model call, response parsing |
| `codeshift/validator.py` | Validator: `tsc --strict` and the test suite |
| `codeshift/orchestrator.py` | Orchestrator: the loop, checkpoints, rollback |
| `codeshift/trace.py` | Trace Logger |
| `run.py` | CLI |

## Phase 2: what to build next

The slots are defined and two are implemented as working examples. Each stub
raises `NotImplementedError` with a docstring describing what it should do.

| Owner | Task | Where |
| --- | --- | --- |
| Memory | `M1_Summary`, `M3_Retrieval` | `strategies.py` |
| Context | `C2_SymbolSlice` | `strategies.py` |
| Repair | `R2` root-cause repair | `orchestrator.py` |
| Analyzer | replace regex scanning with the TypeScript compiler API | `analyzer.py` |
| Metrics | read `trace.jsonl` and `result.json`, emit the report tables | new file |

`M2_TypeRegistry` and `C1_DirectDependencies` are implemented and working; use
them as the pattern for the rest.

## Adding a repository

1. Clone it outside this folder, e.g. `~/repos/<name>`.
2. Install the three dev dependencies it needs:

   ```bash
   npm install                                        # the repo's own deps
   npm install --save-dev typescript tsx @types/node
   ```

   All three are required. `typescript` provides `tsc` (without it the run
   used to hang, because `npx` tried to download a package and blocked on a
   prompt). `tsx` lets the test runner resolve `./utils` to `utils.ts` during a
   partial migration. `@types/node` provides `module`, `require` and `process`.

3. Copy `configs/TEMPLATE.json` to `configs/<name>.json` and fill it in.
   `source_dirs` is where the migratable code lives (check whether it is `lib`
   or `src`); `test_command` should invoke the test runner directly rather than
   `npm test`, because several repos wrap lint into `npm test` and a style
   violation would be counted against the agent.
4. Confirm the suite passes before migrating:
   `python run.py --config configs/<name>.json --provider fake --no-strict`

## Working as a team

Ownership is by file, so merge conflicts should be rare:

| Area | Files |
| --- | --- |
| Datasets, metrics, analysis | `configs/`, `metrics.py` |
| Memory and context strategies | `codeshift/strategies.py` |
| Analyzer, orchestrator, repair | `codeshift/analyzer.py`, `codeshift/orchestrator.py` |

`runs/` is gitignored. Experiment output is large and regenerable, so share
findings through `metrics.py` output, not by committing run directories.

Set your key with `export ANTHROPIC_API_KEY=...` or a `.env` file (see
`.env.example`). Never commit a real key.

## Design notes worth keeping

**Memory is checkpointed with the code.** When a file is rolled back, its type
decisions are rolled back too. Keeping them would leave memory describing files
that no longer exist, and every later file would inherit that inconsistency.

**Fence parsing is deliberately not naive.** Source files contain triple
backticks inside comments; `braces/index.js` has ```` ```js ```` in its JSDoc. A
non-greedy ```` ```...``` ```` match truncated it from 4,380 characters to 423,
which then failed to compile for reasons unrelated to the migration. The parser
takes the *last* fence before the JSON block as the closer, and the orchestrator
rejects any response under 40% of the source length.

**Project-level tsc errors are fatal, not ignored.** A rollback runs
`git clean`, which deleted the generated `tsconfig.json`; tsc then reported a
config error belonging to no file, every per-file check found nothing, and
files were accepted *without being validated*. The config is now regenerated
before each compile, and project-level errors stop the run.

**TypeScript 7 removed `moduleResolution: "node"`.** The generated config uses
`node16`.
