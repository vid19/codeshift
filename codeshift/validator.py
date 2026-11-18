"""Validator: strict TypeScript compilation and behavioural tests.

Two tiers, as the design requires:
  * per task  -> tsc only (fast, errors attributable to the file just changed)
  * checkpoint -> the test suite (slow, catches runtime breakage that compiles)

Tests cannot be run per file: in nine of our ten repositories tests live in a
separate directory and are not organised one-to-one with source files.
"""
from __future__ import annotations

import json
import os
import posixpath
import re
import subprocess
from dataclasses import dataclass, field

# lib/parse.ts(12,5): error TS2345: Argument of type ...
_TSC_LINE = re.compile(
    r"^(?P<file>[^(\n]+)\((?P<line>\d+),(?P<col>\d+)\):\s+error\s+(?P<code>TS\d+):\s+(?P<msg>.*)$"
)

TSCONFIG_NAME = "tsconfig.codeshift.json"


def normalize_path(path: str, root: str | None = None) -> str:
    path = posixpath.normpath(path.replace("\\", "/"))
    if root and posixpath.isabs(path):
        path = posixpath.relpath(path, os.path.abspath(root).replace("\\", "/"))
    return path


def _output_text(value) -> str:
    return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else (value or "")


def _limited_output(out: str) -> tuple[str, bool]:
    marker = "[output truncated; showing final characters]\n"
    if len(out) > 20000:
        return marker + out[-(20000 - len(marker)):], True
    return out, False


@dataclass
class TypeError_:
    file: str
    line: int
    col: int
    code: str
    message: str

    def short(self) -> str:
        return f"{self.file}({self.line},{self.col}): {self.code}: {self.message}"


@dataclass
class CompileResult:
    ok: bool
    errors: list[TypeError_] = field(default_factory=list)
    config_errors: list[str] = field(default_factory=list)
    raw: str = ""

    execution_failure: str | None = None
    returncode: int | None = None
    stdout: str = ""
    stderr: str = ""
    root: str | None = None

    def for_file(self, rel_path: str) -> list[TypeError_]:
        target = normalize_path(rel_path, self.root)
        return [e for e in self.errors if normalize_path(e.file, self.root) == target]


@dataclass
class TestResult:
    ok: bool
    passed: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    raw: str = ""
    output_truncated: bool = False


class Validator:
    def __init__(self, root: str, source_dirs: list[str], extra_files: list[str],
                 test_command: str, strict: bool = True, timeout: int = 900):
        # Compiler commands run with cwd=self.root; keep the resolved local
        # executable absolute so relative run directories are not prefixed twice.
        self.root = os.path.abspath(root)
        self.source_dirs = source_dirs
        self.extra_files = extra_files
        self.test_command = test_command
        self.strict = strict
        self.timeout = timeout
        self.tsc = self._resolve_tsc()
        self._write_tsconfig()

    def _resolve_tsc(self) -> str:
        """Find a TypeScript compiler, or fail with a useful message.

        Never fall back to a bare `npx tsc`: with no local typescript, npx
        tries to DOWNLOAD a package and blocks forever on a confirmation
        prompt that nothing can answer. It also resolves bare `tsc` to
        `tsc@2.0.4`, an unrelated package that is not TypeScript.
        """
        local = os.path.join(self.root, "node_modules", ".bin", "tsc")
        if os.path.exists(local):
            return local
        probe = subprocess.run("npx --no-install tsc --version", cwd=self.root,
                               shell=True, capture_output=True, text=True, timeout=60)
        if probe.returncode == 0 and "Version" in (probe.stdout or ""):
            return "npx --no-install tsc"
        raise SystemExit(
            "TypeScript is not installed in the target repository.\n"
            f"    cd {self.root}\n"
            "    npm install --save-dev typescript\n"
            "(install it in the ORIGINAL repo, not the working copy.)"
        )

    # -- setup -------------------------------------------------------------

    def _write_tsconfig(self) -> None:
        """A tsconfig that tolerates a half-migrated repository.

        allowJs is what makes incremental migration possible: the repo stays
        compilable while some files are .js and some are .ts.
        """
        cfg = {
            "compilerOptions": {
                "allowJs": True,
                "checkJs": False,
                "strict": self.strict,
                "noEmit": True,
                "target": "ES2022",
                # TypeScript 7 removed moduleResolution "node" (node10).
                # node16 is the supported setting for a CommonJS package.
                "module": "node16",
                "moduleResolution": "node16",
                "esModuleInterop": True,
                "resolveJsonModule": True,
                "skipLibCheck": True,
                "forceConsistentCasingInFileNames": True,
                # A migrated Node file uses `module`, `require`, `process`,
                # `Buffer`. Without this, every CommonJS file fails with TS2591
                # even though @types/node is installed.
                "types": ["node"],
            },
            "include": [f"{d}/**/*" for d in self.source_dirs]
                       + [os.path.splitext(f)[0] + ".*" for f in self.extra_files],
            "exclude": ["node_modules", "test", "tests", "__tests__"],
        }
        with open(os.path.join(self.root, TSCONFIG_NAME), "w") as fh:
            json.dump(cfg, fh, indent=2)

    # -- tier 1: types -----------------------------------------------------

    def compile(self) -> CompileResult:
        # A rollback runs `git clean`, which removes this untracked file. If it
        # vanishes, tsc reports a config error that belongs to no file, every
        # per-file check then finds nothing, and files are accepted without
        # ever being validated. Re-create it before every compile.
        if not os.path.exists(os.path.join(self.root, TSCONFIG_NAME)):
            self._write_tsconfig()

        try:
            proc = subprocess.run(
                f"{self.tsc} --noEmit -p {TSCONFIG_NAME}",
                cwd=self.root, shell=True, capture_output=True, text=True,
                timeout=self.timeout,
            )
        except subprocess.TimeoutExpired as exc:
            stdout, stderr = _output_text(exc.stdout), _output_text(exc.stderr)
            return CompileResult(False, raw=stdout + stderr, stdout=stdout, stderr=stderr,
                                 execution_failure=f"Compiler timed out after {self.timeout}s",
                                 root=self.root)
        except OSError as exc:
            return CompileResult(False, execution_failure=f"Compiler execution failed: {exc}",
                                 root=self.root)
        stdout, stderr = proc.stdout or "", proc.stderr or ""
        out = stdout + stderr
        errors, config_errors = [], []
        for line in out.splitlines():
            line = line.strip()
            m = _TSC_LINE.match(line)
            if m:
                errors.append(TypeError_(
                    file=normalize_path(m.group("file").strip(), self.root), line=int(m.group("line")),
                    col=int(m.group("col")), code=m.group("code"),
                    message=m.group("msg").strip(),
                ))
            elif line.startswith("error TS"):
                # project-level problem: bad config, missing file, bad option
                config_errors.append(line)
        execution_failure = None
        if proc.returncode != 0 and not errors and not config_errors:
            execution_failure = f"Compiler exited with status {proc.returncode} without recognized diagnostics"
        return CompileResult(ok=proc.returncode == 0 and not errors and not config_errors,
                             errors=errors, config_errors=config_errors, raw=out,
                             execution_failure=execution_failure, returncode=proc.returncode,
                             stdout=stdout, stderr=stderr, root=self.root)

    # -- tier 2: behaviour -------------------------------------------------

    def test(self) -> TestResult:
        """Run the suite. NODE_OPTIONS carries the tsx loader so that a repo
        containing both .js and .ts files still resolves imports."""
        env = dict(os.environ)
        existing = env.get("NODE_OPTIONS", "")
        if "tsx" not in existing:
            env["NODE_OPTIONS"] = (existing + " --import tsx").strip()
        try:
            proc = subprocess.run(
                self.test_command, cwd=self.root, shell=True,
                capture_output=True, text=True, timeout=self.timeout, env=env,
            )
        except subprocess.TimeoutExpired as exc:
            out = "test command timed out\n" + _output_text(exc.stdout) + _output_text(exc.stderr)
            raw, truncated = _limited_output(out)
            return TestResult(ok=False, raw=raw, output_truncated=truncated)
        out = (proc.stdout or "") + (proc.stderr or "")
        raw, truncated = _limited_output(out)
        return TestResult(ok=proc.returncode == 0, raw=raw, output_truncated=truncated)
