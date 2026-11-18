"""Orchestrator: the migration loop.

Fixed across every experimental configuration. Only the Memory and Context
objects handed to it change, which is what makes the comparison controlled.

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
import subprocess
import time
from collections import Counter
from dataclasses import asdict, dataclass, field

from .analyzer import analyze
from .llm import (AgentResponse, LLMClient, Usage, build_migration_prompt,
                  build_repair_prompt)
from .strategies import Context, Memory
from .planner import MigrationPlan, plan_migration
from .trace import Trace
from .validator import Validator, normalize_path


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

    @property
    def migration_success(self) -> bool:
        return (self.final_compile_ok and self.tests_ok
                and all(o.status == "accepted" for o in self.outcomes))

    def summary(self) -> dict:
        acc = [o for o in self.outcomes if o.status == "accepted"]
        return {
            "config": self.config,
            "files_total": len(self.outcomes),
            "files_accepted": len(acc),
            "first_pass_clean": sum(1 for o in acc if o.first_pass_clean),
            "repair_iterations": sum(o.repair_iterations for o in self.outcomes),
            "final_compile_ok": self.final_compile_ok,
            "final_errors": self.final_errors,
            "tests_ok": self.tests_ok,
            "final_repair_iterations": self.final_repair_iterations,
            "final_repaired_files": self.final_repaired_files,
            "final_repair_usage": asdict(self.final_repair_usage),
            "task_usage": asdict(Usage(
                self.usage.input_tokens - self.final_repair_usage.input_tokens,
                self.usage.output_tokens - self.final_repair_usage.output_tokens,
                self.usage.calls - self.final_repair_usage.calls)),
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


def _git(cmd: str, cwd: str) -> subprocess.CompletedProcess:
    return subprocess.run(f"git {cmd}", cwd=cwd, shell=True,
                          capture_output=True, text=True)


class Orchestrator:
    def __init__(self, work_dir: str, index, validator: Validator,
                 memory: Memory, context: Context, llm: LLMClient,
                 trace: Trace, repair: str = "R1", max_repairs: int = 2,
                 context_budget: int = 16000, checkpoint_every: int = 0,
                 plan: MigrationPlan | None = None):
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

    # ----------------------------------------------------------------- run

    def run(self) -> RunResult:
        cfg = {"memory": self.memory.name, "context": self.context.name,
               "repair": self.repair, "model": self.llm.model,
               "provider": self.llm.provider, "max_repairs": self.max_repairs}
        result = RunResult(config=cfg)
        started = time.time()
        self.trace.log("run_start", **cfg, files=len(self.index.order))

        order = [t.file for t in self.plan.tasks]
        for i, rel_path in enumerate(order, 1):
            print(f"  [{i}/{len(self.index.order)}] {rel_path} ...",
                  end="", flush=True)
            outcome = self._migrate_one(rel_path, i)
            mark = {"accepted": "ok", "rejected": "FAILED",
                    "skipped": "skipped"}[outcome.status]
            print(f" {mark} ({outcome.repair_iterations} repairs, "
                  f"{outcome.usage.calls} calls)", flush=True)
            result.outcomes.append(outcome)
            result.usage.add(outcome.usage)

            if self.checkpoint_every and i % self.checkpoint_every == 0:
                tr = self.validator.test()
                self.trace.log("checkpoint_tests", after_files=i, ok=tr.ok)
                if not tr.ok:
                    result.checkpoint_failures += 1

        final = self._compile("final")
        if self.repair == "R1" and not final.ok and not self._infrastructure_failed(final):
            final = self._final_repair(final, result)
        result.final_compile_ok = final.ok
        result.final_errors = len(final.errors)
        result.final_config_errors = len(final.config_errors)
        result.final_execution_failure = final.execution_failure
        self.trace.log("unresolved_diagnostics", **self._compile_details(final))
        tests = self.validator.test()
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
        eligible = {os.path.splitext(o.rel_path)[0] + ".ts" for o in result.outcomes
                    if o.status == "accepted"}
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
                fix = self.llm.complete(build_repair_prompt(target, original.decode("utf-8"), errors))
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
                    current = trial
                    if target not in result.final_repaired_files:
                        result.final_repaired_files.append(target)
                else:
                    with open(path, "wb") as fh:
                        fh.write(original)
                self.trace.log("final_repair_end", file=target, attempt=attempts[target],
                               outcome="accepted" if improved else "rolled_back",
                               before=before, after=self._compile_details(trial))
                if infrastructure_failed:
                    # The patch is restored, but further validation is unavailable.
                    return trial
                if current.ok:
                    return current
        return current

    # ------------------------------------------------------------ one file

    def _migrate_one(self, rel_path: str, position: int) -> FileOutcome:
        out = FileOutcome(rel_path=rel_path, status="rejected")
        abs_js = self.index.abs_path(rel_path)
        if not os.path.exists(abs_js):
            out.status = "skipped"
            return out

        ts_rel = os.path.splitext(rel_path)[0] + ".ts"
        abs_ts = self.index.abs_path(ts_rel)
        mem_snapshot = self.memory.checkpoint()

        with open(abs_js, encoding="utf-8") as fh:
            source = fh.read()

        ctx = self.context.select(rel_path, self.index, self.context_budget)
        mem = self.memory.recall(rel_path, self.index)
        out.context_files = self.context.last_selection().get("files", [])

        self.trace.log("migrate_start", file=rel_path, position=position,
                       context_files=out.context_files,
                       context_chars=len(ctx), memory_chars=len(mem))

        prompt = build_migration_prompt(rel_path, source, ctx, mem)
        constraints = self.task_constraints.get(rel_path, [])
        if constraints:
            prompt = "## Migration constraints\n" + json.dumps(constraints) + "\n\n" + prompt
        resp = self.llm.complete(prompt)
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

        # swap .js for .ts, then let the compiler judge
        os.remove(abs_js)
        _write(abs_ts, resp.code)

        res = self._compile("task", file=rel_path, iteration=0)
        if self._infrastructure_failed(res):
            self._rollback(out, mem_snapshot)
            self._abort_compiler(res, rel_path)
        file_errors = res.for_file(ts_rel)
        out.first_pass_clean = not file_errors
        out.error_codes = sorted({e.code for e in file_errors})
        self.trace.log("validate", file=rel_path, iteration=0,
                       errors=len(file_errors),
                       codes=out.error_codes,
                       input_tokens=resp.usage.input_tokens,
                       output_tokens=resp.usage.output_tokens)

        current = resp.code
        decisions = resp.decisions

        while file_errors and out.repair_iterations < self.max_repairs:
            out.repair_iterations += 1
            repair_prompt = build_repair_prompt(ts_rel, current, file_errors)
            if constraints:
                repair_prompt = "## Migration constraints\n" + json.dumps(constraints) + "\n\n" + repair_prompt
            fix = self.llm.complete(repair_prompt)
            out.usage.add(fix.usage)
            if not fix.code.strip():
                break
            current = fix.code
            decisions = fix.decisions or decisions
            _write(abs_ts, current)
            res = self._compile("task", file=rel_path, iteration=out.repair_iterations)
            if self._infrastructure_failed(res):
                self._rollback(out, mem_snapshot)
                self._abort_compiler(res, rel_path)
            file_errors = res.for_file(ts_rel)
            self.trace.log("validate", file=rel_path,
                           iteration=out.repair_iterations,
                           errors=len(file_errors),
                           codes=sorted({e.code for e in file_errors}))

        if file_errors:
            self.trace.log("file_rejected", file=rel_path,
                           remaining_errors=len(file_errors),
                           repairs=out.repair_iterations)
            return self._rollback(out, mem_snapshot)

        # accepted: commit code and memory together
        self.memory.record(ts_rel, decisions)
        _git("add -A", self.work)
        _git(f'-c user.email=codeshift@local -c user.name=codeshift '
             f'commit -q -m "migrate {rel_path}"', self.work)
        out.status = "accepted"
        self.trace.log("file_accepted", file=rel_path,
                       repairs=out.repair_iterations,
                       decisions=len(decisions),
                       memory=self.memory.stats())
        return out

    def _rollback(self, out: FileOutcome, mem_snapshot: bytes) -> FileOutcome:
        """Undo the code and the memory together."""
        _git("checkout -- .", self.work)
        _git("clean -fdq", self.work)
        self.memory.restore(mem_snapshot)
        out.status = "rejected"
        return out


def _write(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text if text.endswith("\n") else text + "\n")
