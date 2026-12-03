"""Orchestrator: the migration loop.

Shared lifecycle across experimental configurations. Memory, Context, and repair
strategies are selectable; validation and checkpoint handling remain shared.

Per file:
    gather context + memory -> migrate -> validate -> repair -> accept or roll back

Code and memory are checkpointed together. Rolling back the code but keeping
the memory would leave memory describing files that no longer exist, and every
later file would inherit that inconsistency.
"""
from __future__ import annotations

import json
import os
import shutil
import re
import subprocess
import time
from collections import Counter
from dataclasses import asdict, dataclass, field

from .imports import update_callers
from .llm import (SYSTEM_PROMPT, AgentResponse, LLMClient, Usage, build_migration_prompt,
                  build_repair_prompt, build_repair_prompt_with_context)
from .slicing import es_exports, runtime_exports
from .strategies import Context, Memory
from .planner import MigrationPlan, plan_migration
from .reporting import completion, test_comparison
from .repair import dependency_context, diagnostic_counts, repair_choice, root_cause_prompt
from .trace import Trace

# One module convention (--module-convention on). tsx compiles ES `export`
# declarations to getters, which changes what CommonJS require() returns, so a
# migrated module exposes its API with a single `export =`.
MODULE_CONVENTION = (
    "Module convention: other files import this module, so expose its API only with "
    "TypeScript `export =`, never with `module.exports`, `exports.x =`, "
    "`Object.defineProperty(exports, ...)`, ES `export` declarations or `export default`. "
    "TypeScript sees no typed exports from runtime assignments. A function or class: "
    "`export = fn;` with a merged `namespace fn { ... }` for attached properties and public types. "
    "An object of keys: `const api = { ... }; namespace api { /* types only */ } export = api;`. "
    "require() must return the same keys and kinds as before. This rule is about exports only: "
    "leave `const { a, b } = require('./x')` imports as they are. `import x = require('./x')` "
    "binds the whole module and cannot destructure; `import { a } = require(...)` is invalid.")
from .validator import Validator, TestResult, TypeError_, normalize_path


@dataclass
class FileOutcome:
    rel_path: str
    status: str                 # "accepted" | "rejected" | "skipped"
    repair_iterations: int = 0
    first_pass_clean: bool = False
    error_codes: list[str] = field(default_factory=list)
    context_files: list[str] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)


@dataclass
class RunResult:
    config: dict
    outcomes: list[FileOutcome] = field(default_factory=list)
    final_compile_ok: bool = False
    final_errors: int = 0
    tests_ok: bool = False
    checkpoint_failures: int = 0
    usage: Usage = field(default_factory=Usage)
    wall_seconds: float = 0.0
    final_repair_iterations: int = 0
    final_repaired_files: list[str] = field(default_factory=list)
    final_repair_usage: Usage = field(default_factory=Usage)
    final_config_errors: int = 0
    final_execution_failure: str | None = None
    final_test_output: str = ""
    compiled_migrations: dict = field(default_factory=dict)
    test_comparison: dict = field(default_factory=dict)
    pre_tests_ok: bool | None = None

    @property
    def migration_success(self) -> bool:
        return (bool(self.outcomes) and self.final_compile_ok and self.tests_ok
                and self.pre_tests_ok is not False
                and self.compiled_migrations.get("available", False)
                and not self.compiled_migrations["unverified"]
                and not self.test_comparison.get("lost_test_report")
                and not self.test_comparison.get("regressions")
                and not self.test_comparison.get("previously_passing_now_pending_or_missing")
                and all(o.status == "accepted" for o in self.outcomes))

    def summary(self) -> dict:
        acc = [o for o in self.outcomes if o.status == "accepted"]
        task_usage = Usage()
        for outcome in self.outcomes:
            task_usage.add(outcome.usage)
        return {
            "config": self.config,
            "files_total": len(self.outcomes),
            "files_accepted": len(acc),
            "first_pass_clean": sum(1 for o in acc if o.first_pass_clean),
            "repair_iterations": sum(o.repair_iterations for o in self.outcomes),
            "final_compile_ok": self.final_compile_ok,
            "final_errors": self.final_errors,
            "tests_ok": self.tests_ok,
            "test_comparison": self.test_comparison,
            "compiled_migrations": self.compiled_migrations,
            "final_repair_iterations": self.final_repair_iterations,
            "final_repaired_files": self.final_repaired_files,
            "final_repair_usage": asdict(self.final_repair_usage),
            "task_usage": asdict(task_usage),
            "migration_estimated_usd": self.usage.estimated_usd,
            "final_config_errors": self.final_config_errors,
            "final_execution_failure": self.final_execution_failure,
            "migration_success": self.migration_success,
            "final_test_output": self.final_test_output,
            "checkpoint_failures": self.checkpoint_failures,
            "llm_calls": self.usage.calls,
            "input_tokens": self.usage.input_tokens,
            "output_tokens": self.usage.output_tokens,
            "wall_seconds": round(self.wall_seconds, 1),
        }


def prepare_working_copy(source_repo: str, dest: str) -> str:
    """Copy the repo, symlinking node_modules so the copy is cheap but runnable.

    The original repository is never touched.
    """
    if os.path.exists(dest):
        shutil.rmtree(dest)
    shutil.copytree(
        source_repo, dest,
        ignore=shutil.ignore_patterns("node_modules", ".git"),
        symlinks=True,
    )
    src_modules = os.path.join(os.path.abspath(source_repo), "node_modules")
    if os.path.isdir(src_modules):
        os.symlink(src_modules, os.path.join(dest, "node_modules"))

    subprocess.run("git init -q && git add -A && "
                   "git -c user.email=codeshift@local -c user.name=codeshift "
                   "commit -q -m baseline",
                   cwd=dest, shell=True, check=True, capture_output=True)
    return dest


def _git(args: list[str], cwd: str) -> None:
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if proc.returncode:
        raise RuntimeError(f"Git checkpoint operation failed: {proc.stderr.strip()}")


class Orchestrator:
    def __init__(self, work_dir: str, index, validator: Validator,
                 memory: Memory, context: Context, llm: LLMClient,
                 trace: Trace, repair: str = "R1", max_repairs: int = 2,
                 context_budget: int = 16000, checkpoint_every: int = 0,
                 plan: MigrationPlan | None = None, repair_context: bool = False,
                 module_convention: bool = False):
        self.plan = plan if plan is not None else plan_migration(index).plan
        self.task_constraints = {t.file: t.constraints for t in self.plan.tasks}
        self.work = work_dir
        self.index = index
        self.validator = validator
        self.memory = memory
        self.context = context
        self.llm = llm
        self.trace = trace
        self.repair = repair
        self.max_repairs = 0 if repair == "R0" else max_repairs
        self.context_budget = context_budget
        self.checkpoint_every = checkpoint_every
        self.repair_context = repair_context
        self.module_convention = module_convention
        self.pre_tests = None
        self.export_shapes = {}
        self.accepted_constraints = {}
        validator.type_exports = {os.path.splitext(file)[0] + ".ts": sf.required_types
                                  for file, sf in index.files.items() if sf.required_types}

    # ----------------------------------------------------------------- run

    def run(self, pre_tests: TestResult | None = None) -> RunResult:
        cfg = {"memory": self.memory.name, "context": self.context.name,
               "repair": self.repair, "model": self.llm.model,
               "provider": self.llm.provider, "max_repairs": self.max_repairs,
               "repair_context": self.repair_context,
               "module_convention": self.module_convention}
        if self.repair == "R2":
            cfg["r2_acceptance_policy"] = "task_boundary"
        self.pre_tests = pre_tests
        result = RunResult(config=cfg)
        started = time.time()
        self.trace.log("run_start", **cfg, files=len(self.index.order), system_prompt=SYSTEM_PROMPT,
                       max_output_tokens=self.llm.max_tokens, temperature=self.llm.temperature)

        order = [t.file for t in self.plan.tasks]
        for i, rel_path in enumerate(order, 1):
            self.trace.log("task_started", file=rel_path, position=i)
            print(f"  [{i}/{len(self.index.order)}] {rel_path} ...",
                  end="", flush=True)
            memory_before = self.memory.checkpoint()
            try:
                outcome = self._migrate_one(rel_path, i)
            except Exception:
                self._rollback(FileOutcome(rel_path, "rejected"), memory_before)
                self.trace.log("task_aborted", file=rel_path)
                raise
            mark = {"accepted": "ok", "rejected": "FAILED",
                    "skipped": "skipped"}[outcome.status]
            print(f" {mark} ({outcome.repair_iterations} repairs, "
                  f"{outcome.usage.calls} calls)", flush=True)
            result.outcomes.append(outcome)
            result.usage.add(outcome.usage)
            self.trace.log("task_finished", file=rel_path, status=outcome.status,
                           repairs=outcome.repair_iterations, calls=outcome.usage.calls)

            if self.checkpoint_every and i % self.checkpoint_every == 0:
                tr = self.validator.test()
                self.trace.log("checkpoint_tests", after_files=i, ok=tr.ok)
                if not tr.ok:
                    result.checkpoint_failures += 1

        self.trace.log("final_validation_start")
        final = self._compile("final")
        if self.repair in {"R1", "R2"} and not final.ok and not self._infrastructure_failed(final):
            final = self._final_repair(final, result)
        result.final_compile_ok = final.ok
        result.final_errors = len(final.errors)
        result.final_config_errors = len(final.config_errors)
        result.final_execution_failure = final.execution_failure
        self.trace.log("unresolved_diagnostics", **self._compile_details(final))
        tests = self.validator.test()
        result.compiled_migrations = completion(self.work, result.outcomes, self.validator.compiled_files())
        if pre_tests is not None:
            result.pre_tests_ok = pre_tests.ok
            result.test_comparison = test_comparison(pre_tests, tests)
        result.tests_ok = tests.ok
        result.final_test_output = os.path.join(os.path.dirname(self.trace.path), "final_tests.log")
        with open(result.final_test_output, "w", encoding="utf-8") as fh:
            fh.write(tests.raw)
        self.trace.log("final_tests", ok=tests.ok, output_path=result.final_test_output,
                       output_truncated=tests.output_truncated)
        result.wall_seconds = time.time() - started

        self.trace.log("run_end", **result.summary())
        return result

    @staticmethod
    def _infrastructure_failed(res) -> bool:
        return bool(res.config_errors or res.execution_failure
                    or (not res.ok and not res.errors))

    @staticmethod
    def _compile_details(res) -> dict:
        return {"diagnostics": [asdict(e) for e in res.errors],
                "config_errors": res.config_errors,
                "execution_failure": res.execution_failure, "ok": res.ok,
                "returncode": res.returncode, "stdout": res.stdout, "stderr": res.stderr,
                "raw": res.raw}

    def _model_call(self, prompt: str, stage: str, file: str, attempt: int) -> AgentResponse:
        fields = {"stage": stage, "file": file, "attempt": attempt}
        self.trace.log("model_request", **fields, prompt=prompt)
        try:
            response = self.llm.complete(prompt)
        except Exception as exc:
            self.trace.log("model_error", **fields, error_type=type(exc).__name__)
            raise
        for i, err in enumerate(response.retry_errors, 1):
            self.trace.log("model_retry", **fields, retry=i, error_type=err)
        self.trace.log("model_response", **fields, raw=response.raw, usage=asdict(response.usage),
                       stop_reason=response.stop_reason, response_model=response.model)
        return response

    def _compile(self, stage: str, **fields):
        res = self.validator.compile()
        self.trace.log("compile", stage=stage, **fields, **self._compile_details(res))
        return res

    def _abort_compiler(self, res, file: str) -> None:
        if res.config_errors:
            self.trace.log("config_error", file=file, errors=res.config_errors)
        if res.execution_failure:
            self.trace.log("compiler_execution_failure", file=file, detail=res.execution_failure)
        raise RuntimeError("Compiler infrastructure/configuration failure: "
                           + (res.execution_failure or "; ".join(res.config_errors)
                              or "Compilation failed without diagnostics"))

    def _final_repair(self, current, result: RunResult):
        sources = {os.path.splitext(o.rel_path)[0] + ".ts": o.rel_path for o in result.outcomes
                   if o.status == "accepted"}
        eligible = set(sources)
        attempts: dict[str, int] = {}
        while not current.ok:
            targets = sorted({normalize_path(e.file, self.work) for e in current.errors}
                             & eligible)
            targets = [f for f in targets if attempts.get(f, 0) < 2
                       and os.path.isfile(os.path.join(self.work, f))]
            if not targets:
                break
            for target in targets:
                errors = current.for_file(target)
                if not errors:
                    continue
                attempts[target] = attempts.get(target, 0) + 1
                result.final_repair_iterations += 1
                path = os.path.join(self.work, target)
                with open(path, "rb") as fh:
                    original = fh.read()
                before = self._compile_details(current)
                self.trace.log("final_repair_start", file=target, attempt=attempts[target],
                               before=before)
                prompt = build_repair_prompt(target, original.decode("utf-8"), errors)
                if self._convention_applies(sources[target]):
                    prompt = "## Migration constraints\n" + json.dumps([MODULE_CONVENTION]) + "\n\n" + prompt
                fix = self._model_call(prompt, "final_repair", target, attempts[target])
                result.final_repair_usage.add(fix.usage)
                result.usage.add(fix.usage)
                if not fix.code.strip():
                    self.trace.log("final_repair_end", file=target, attempt=attempts[target],
                                   outcome="empty_response", before=before, after=before)
                    continue
                _write(path, fix.code)
                trial = self._compile("final_repair", file=target, attempt=attempts[target])
                infrastructure_failed = self._infrastructure_failed(trial)
                # Ignore position shifts, but count each distinct file/code/message
                # diagnostic with multiplicity so adding errors can never count as progress.
                def signatures(res):
                    return Counter((normalize_path(e.file, self.work), e.code, e.message)
                                   for e in res.errors)
                improved = (not infrastructure_failed
                            and len(trial.errors) < len(current.errors)
                            and not (signatures(trial) - signatures(current)))
                if improved:
                    improved = not self._behavior_errors(target, self.export_shapes.get(target),
                                                         "final_repair", attempts[target])
                if improved:
                    # A final-repair patch must not bring back runtime CommonJS exports.
                    improved = not self._convention_errors(target, sources[target], attempts[target],
                                                           "final_repair")
                if improved:
                    current = trial
                    if target not in result.final_repaired_files:
                        result.final_repaired_files.append(target)
                else:
                    with open(path, "wb") as fh:
                        fh.write(original)
                self.trace.log("final_repair_end", file=target, attempt=attempts[target],
                               outcome="accepted" if improved else "rolled_back",
                               decisions=fix.decisions, before=before, after=self._compile_details(trial))
                if infrastructure_failed:
                    # The patch is restored, but further validation is unavailable.
                    return trial
                if current.ok:
                    return current
        return current

    # ------------------------------------------------------------ one file

    def _behavior_errors(self, ts_file, expected_shape, stage, attempt):
        errors = []
        if expected_shape is not None:
            actual = self.validator.module_shape(ts_file)
            if actual != expected_shape:
                errors.append(TypeError_(ts_file, 1, 1, "EXPORTS",
                    f"CommonJS require() originally exposed {expected_shape}; now exposes {actual}."))
        tests = self.validator.test()
        comparison = test_comparison(self.pre_tests, tests) if self.pre_tests is not None else {}
        lost = comparison.get("previously_passing_now_pending_or_missing", [])
        if not tests.ok or lost or comparison.get("lost_test_report") or comparison.get("regressions"):
            detail = "\n".join(tests.messages or [tests.raw[-3000:]])
            errors.append(TypeError_(ts_file, 1, 1, "TESTS",
                f"Behavioral suite failed or lost tests. Failed: {tests.failed[:4]}. Missing: {lost[:4]}. {detail}"))
        self.trace.log("behavior_validation", stage=stage, file=ts_file, attempt=attempt,
                       command_ok=tests.ok, passed=len(tests.passed), failed=len(tests.failed), missing=len(lost),
                       export_check=expected_shape is not None, issues=[e.short() for e in errors])
        return errors

    def _task_errors(self, res, ts_rel, rel_path, shape, iteration):
        # Other migrated consumers can acquire diagnostics at their import sites.
        affected = {ts_rel, *(os.path.splitext(f)[0] + ".ts" for f in self.index.get(rel_path).importers)}
        errors = [e for e in res.errors if normalize_path(e.file, self.work) in affected]
        errors += self._convention_errors(ts_rel, rel_path, iteration)
        return errors + self._behavior_errors(ts_rel, shape, "task", iteration)

    def _convention_applies(self, rel_path):
        return self.module_convention and bool(self.index.get(rel_path).importers)

    def _convention_errors(self, ts_rel, rel_path, iteration, stage="task"):
        if not self._convention_applies(rel_path):
            return []
        try:
            with open(os.path.join(self.work, ts_rel)) as fh:
                text = fh.read()
        except OSError:
            return []
        writes, declared = runtime_exports(text), es_exports(text)
        self.trace.log("module_convention", stage=stage, file=ts_rel, iteration=iteration,
                       violations=[f"{line}: {what}" for line, what in writes + declared])
        return ([TypeError_(ts_rel, line, 1, "CONVENTION",
                            f"`{what}` is a runtime CommonJS export; importers get no types from it. "
                            "Use a single `export =` (merge a namespace for keys and types).")
                 for line, what in writes]
                + [TypeError_(ts_rel, line, 1, "CONVENTION",
                              f"`{what}` is an ES export; under tsx it changes what require() returns. "
                              "Use a single `export =` and put public types in a merged namespace.")
                   for line, what in declared])

    def _r2_errors(self, res, ts_rel, rel_path, shape, iteration, baseline, changed_dependencies):
        """The task gate: local feedback plus new repository errors and all edited exports."""
        errors = self._task_errors(res, ts_rel, rel_path, shape, iteration)
        introduced = diagnostic_counts(res.errors, self.work) - diagnostic_counts(baseline.errors, self.work)
        # Edited dependencies must be clean too, even if a diagnostic predates
        # this task. Only unrelated, unchanged baseline errors may remain.
        required = introduced | diagnostic_counts(
            [e for e in res.errors if normalize_path(e.file, self.work) in changed_dependencies], self.work)
        remaining = required - diagnostic_counts(errors, self.work)
        for error in res.errors:
            signature = (normalize_path(error.file, self.work), error.code, error.message)
            if remaining[signature] <= 0:
                continue
            remaining[signature] -= 1
            errors.append(error)
        for target in sorted(changed_dependencies):
            source = next(f for f in self.index.files if os.path.splitext(f)[0] + ".ts" == target)
            errors += self._convention_errors(target, source, iteration, "task_r2")
            expected = self.export_shapes[target]
            if expected is not None and self.validator.module_shape(target) != expected:
                errors.append(TypeError_(target, 1, 1, "EXPORTS",
                    "R2 changed a previously accepted module's runtime exports."))
        self.trace.log("r2_validation", file=ts_rel, iteration=iteration,
                       new_repository_errors=sum(introduced.values()),
                       changed_dependencies=sorted(changed_dependencies),
                       validation_errors=[asdict(e) for e in errors])
        return errors

    def _root_cause_attempt(self, rel_path, ts_rel, res, errors, decisions,
                            out, constraints, memory, dependency_records, shape, baseline, history):
        """One budgeted diagnosis+patch call; dependency changes join this task's checkpoint."""
        context = dependency_context(self.index, rel_path, self.export_shapes,
                                     errors, self.context_budget)
        attempt = out.repair_iterations
        self.trace.log("r2_context", file=ts_rel, attempt=attempt, files=context.files,
                       omitted=context.omitted, allowed_files=context.allowed,
                       chars=len(context.text), budget_tokens=self.context_budget)
        with open(self.index.abs_path(ts_rel), encoding="utf-8") as fh:
            current = fh.read()
        if dependency_records:
            memory += "\nProvisional dependency decisions for this task (uncommitted; supersede older memory):\n"
            memory += json.dumps(dependency_records)
        repair_constraints = list(constraints)
        if self.module_convention and MODULE_CONVENTION not in repair_constraints:
            if any(self._convention_applies(f) for f in self.index.files
                   if os.path.splitext(f)[0] + ".ts" in context.allowed):
                repair_constraints.append(MODULE_CONVENTION)
        prompt = root_cause_prompt(ts_rel, current, errors, context, repair_constraints, memory, history)
        fix = self._model_call(prompt, "root_cause_repair", ts_rel, attempt)
        out.usage.add(fix.usage)
        try:
            if not fix.code.strip() or fix.stop_reason not in (None, "end_turn"):
                raise ValueError("Empty or incomplete R2 replacement")
            if self.llm.provider == "fake" and fix.raw == "<fake>":
                target, rationale, replacement_decisions = ts_rel, "Simulated current-file repair", []
            else:
                target, rationale, replacement_decisions = repair_choice(fix.raw, context.allowed)
            path = os.path.join(self.work, target)
            if not os.path.realpath(path).startswith(os.path.realpath(self.work) + os.sep):
                raise ValueError("R2 target is outside the working copy")
            with open(path, "rb") as fh:
                original = fh.read()
            if len(fix.code) < 0.4 * len(original.decode("utf-8")):
                raise ValueError("R2 replacement is abbreviated or truncated")
        except ValueError as exc:
            history.append({"attempt": attempt, "outcome": "invalid_response", "reason": str(exc)})
            self.trace.log("r2_repair_end", file=ts_rel, attempt=attempt,
                           outcome="invalid_response", reason=str(exc))
            return res, errors, decisions

        before = self._compile_details(res)
        self.trace.log("r2_diagnosis", file=ts_rel, attempt=attempt, target=target,
                       rationale=rationale, before=before)
        # No candidate is committed or written to memory before the task passes.
        # The outer task rollback restores all provisional dependency patches too.
        retained = False
        try:
            _write(path, fix.code)
            trial = self._compile("task_r2", file=rel_path, target=target, iteration=attempt)
            if self._infrastructure_failed(trial):
                self._abort_compiler(trial, rel_path)
            changed = set(dependency_records)
            if target != ts_rel:
                changed.add(target)
            trial_errors = self._r2_errors(trial, ts_rel, rel_path, shape, attempt, baseline, changed)
            history.append({"attempt": attempt, "target": target, "rationale": rationale,
                            "outcome": "provisional", "validation_errors": [asdict(e) for e in trial_errors]})
            # Intermediate error changes are feedback, not an acceptance decision.
            # Stop only when the full task gate passes, or the call budget expires.
            retained = True
            self.trace.log("r2_repair_end", file=ts_rel, target=target, attempt=attempt,
                           rationale=rationale, outcome="provisional", task_ready=not trial_errors,
                           before=before, after=self._compile_details(trial),
                           validation_errors=[asdict(e) for e in trial_errors])
            if target == ts_rel:
                decisions = replacement_decisions
            else:
                dependency_records[target] = replacement_decisions
            return trial, trial_errors, decisions
        except Exception as exc:
            self.trace.log("r2_repair_end", file=ts_rel, target=target, attempt=attempt,
                           outcome="aborted", error_type=type(exc).__name__)
            raise
        finally:
            if not retained:
                with open(path, "wb") as fh:
                    fh.write(original)

    def _migrate_one(self, rel_path: str, position: int) -> FileOutcome:
        out = FileOutcome(rel_path=rel_path, status="rejected")
        abs_js = self.index.abs_path(rel_path)
        if not os.path.exists(abs_js):
            out.status = "skipped"
            return out

        ts_rel = os.path.splitext(rel_path)[0] + ".ts"
        abs_ts = self.index.abs_path(ts_rel)
        if os.path.lexists(abs_ts):
            self.trace.log("file_rejected", file=rel_path, reason="TypeScript destination exists")
            return out
        mem_snapshot = self.memory.checkpoint()
        r2_baseline = None
        if self.repair == "R2":
            # Capture errors before renames/import updates or any model edits.
            r2_baseline = self._compile("task_r2_baseline", file=rel_path)
            if self._infrastructure_failed(r2_baseline):
                self._rollback(out, mem_snapshot)
                self._abort_compiler(r2_baseline, rel_path)

        with open(abs_js, encoding="utf-8") as fh:
            source = fh.read()

        ctx = self.context.select(rel_path, self.index, self.context_budget)
        mem = self.memory.recall(rel_path, self.index)
        self.trace.log("memory_recalled", file=rel_path, records=self.memory.recalled_records())
        out.context_files = self.context.last_selection().get("files", [])

        self.trace.log("migrate_start", file=rel_path, position=position,
                       context_files=out.context_files,
                       context_chars=len(ctx), memory_chars=len(mem))

        prompt = build_migration_prompt(rel_path, source, ctx, mem)
        constraints = list(self.task_constraints.get(rel_path, []))
        public_types = self.index.get(rel_path).required_types
        if public_types:
            constraints.append("Preserve these externally referenced type exports: " + ", ".join(public_types))
        if self._convention_applies(rel_path):
            constraints.append(MODULE_CONVENTION)
        if constraints:
            prompt = "## Migration constraints\n" + json.dumps(constraints) + "\n\n" + prompt
        resp = self._model_call(prompt, "migration", rel_path, 0)
        out.usage.add(resp.usage)
        if not resp.code.strip():
            self.trace.log("migrate_empty", file=rel_path)
            return self._rollback(out, mem_snapshot)

        # Guard against a truncated or abbreviated response. Models sometimes
        # return "... rest of file unchanged ...", and a bad fence parse can
        # silently cut a file short. Either way the migration is invalid, and
        # without this check it looks like an ordinary compile failure.
        if len(resp.code) < 0.4 * len(source):
            self.trace.log("migrate_truncated", file=rel_path,
                           source_chars=len(source), returned_chars=len(resp.code))
            return self._rollback(out, mem_snapshot)

        shape = None
        if re.search(r"\b(?:module\.exports|exports\s*[.\[])", source):
            shape = self.validator.module_shape(rel_path)
            self.trace.log("baseline_exports", file=rel_path, shape=shape)
        callers = update_callers(self.index, rel_path, ts_rel)
        self.trace.log("updated_imports", file=rel_path, callers=callers)
        # The caller edits and file rename share one Git checkpoint.
        os.remove(abs_js)
        _write(abs_ts, resp.code)

        res = self._compile("task", file=rel_path, iteration=0)
        if self._infrastructure_failed(res):
            self._rollback(out, mem_snapshot)
            self._abort_compiler(res, rel_path)
        if self.repair == "R2":
            file_errors = self._r2_errors(res, ts_rel, rel_path, shape, 0, r2_baseline, set())
        else:
            file_errors = self._task_errors(res, ts_rel, rel_path, shape, 0)
        out.first_pass_clean = not file_errors
        out.error_codes = sorted({e.code for e in file_errors})
        self.trace.log("validate", file=rel_path, iteration=0,
                       errors=len(file_errors),
                       codes=out.error_codes, decisions=resp.decisions,
                       input_tokens=resp.usage.input_tokens,
                       output_tokens=resp.usage.output_tokens)

        resolved = []
        dependency_records = {}
        repair_history = []
        current = resp.code
        decisions = resp.decisions

        while file_errors and out.repair_iterations < self.max_repairs:
            out.repair_iterations += 1
            if self.repair == "R2":
                previous_errors = file_errors
                try:
                    res, file_errors, decisions = self._root_cause_attempt(
                        rel_path, ts_rel, res, file_errors, decisions, out,
                        constraints, mem, dependency_records, shape, r2_baseline, repair_history)
                except Exception:
                    self._rollback(out, mem_snapshot)
                    raise
                remaining = {(e.file, e.code, e.message) for e in file_errors}
                resolved.extend(asdict(e) for e in previous_errors
                                if (e.file, e.code, e.message) not in remaining)
                self.trace.log("validate", file=rel_path, iteration=out.repair_iterations,
                               errors=len(file_errors), codes=sorted({e.code for e in file_errors}),
                               decisions=decisions)
                continue
            if self.repair_context and ctx:
                repair_prompt = build_repair_prompt_with_context(ts_rel, current, file_errors, ctx)
            else:
                repair_prompt = build_repair_prompt(ts_rel, current, file_errors)
            if mem:
                repair_prompt = "## Decisions already made\n" + mem + "\n\n" + repair_prompt
            if constraints:
                repair_prompt = "## Migration constraints\n" + json.dumps(constraints) + "\n\n" + repair_prompt
            fix = self._model_call(repair_prompt, "task_repair", ts_rel, out.repair_iterations)
            out.usage.add(fix.usage)
            if not fix.code.strip():
                break
            current = fix.code
            decisions = fix.decisions
            _write(abs_ts, current)
            res = self._compile("task", file=rel_path, iteration=out.repair_iterations)
            if self._infrastructure_failed(res):
                self._rollback(out, mem_snapshot)
                self._abort_compiler(res, rel_path)
            previous_errors = file_errors
            file_errors = self._task_errors(res, ts_rel, rel_path, shape, out.repair_iterations)
            remaining = {(e.code, e.message) for e in file_errors}
            resolved.extend(asdict(e) for e in previous_errors if (e.code, e.message) not in remaining)
            self.trace.log("validate", file=rel_path,
                           iteration=out.repair_iterations, decisions=fix.decisions,
                           errors=len(file_errors),
                           codes=sorted({e.code for e in file_errors}))

        if file_errors:
            self.trace.log("file_rejected", file=rel_path,
                           remaining_errors=len(file_errors),
                           repairs=out.repair_iterations)
            outcome = self._rollback(out, mem_snapshot)
            if self.repair == "R2":
                self.trace.log("r2_task_end", file=ts_rel, outcome="rolled_back",
                               provisional_dependencies=sorted(dependency_records),
                               validation_errors=[asdict(e) for e in file_errors])
            return outcome

        # accepted: commit code and memory together
        dependency_memory = {}
        try:
            if self.repair == "R2":
                for target, updated_decisions in dependency_records.items():
                    dependency_memory[target] = self.memory.record(
                        target, updated_decisions,
                        constraints=self.accepted_constraints.get(target, []), resolved_errors=resolved)
                record = self.memory.record(ts_rel, decisions, constraints=constraints, resolved_errors=resolved)
            _git(["add", "-A"], self.work)
            _git(["-c", "user.email=codeshift@local", "-c", "user.name=codeshift",
                  "commit", "-q", "-m", f"migrate {rel_path}"], self.work)
        except Exception:
            if self.repair == "R2":
                # Unstage a failed commit before checkout restores the accepted
                # checkpoint; otherwise checkout would restore the staged patch.
                _git(["reset", "--mixed", "HEAD"], self.work)
                self._rollback(out, mem_snapshot)
            raise
        self.export_shapes[ts_rel] = shape
        self.accepted_constraints[ts_rel] = constraints
        if self.repair != "R2":
            record = self.memory.record(ts_rel, decisions, constraints=constraints, resolved_errors=resolved)
        for target, updated_record in dependency_memory.items():
            self.trace.log("r2_memory_updated", file=target, task=rel_path, record=updated_record)
        if record is not None:
            self.trace.log("memory_written", file=ts_rel, record=record)
        out.status = "accepted"
        if self.repair == "R2":
            self.trace.log("r2_task_end", file=ts_rel, outcome="accepted",
                           repaired_dependencies=sorted(dependency_records))
        self.trace.log("file_accepted", file=rel_path,
                       repairs=out.repair_iterations,
                       decisions=len(decisions),
                       memory=self.memory.stats())
        return out

    def _rollback(self, out: FileOutcome, mem_snapshot: bytes) -> FileOutcome:
        """Undo the code and the memory together."""
        _git(["checkout", "--", "."], self.work)
        _git(["clean", "-fdq"], self.work)
        self.memory.restore(mem_snapshot)
        out.status = "rejected"
        return out


def _write(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text if text.endswith("\n") else text + "\n")
