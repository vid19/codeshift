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
import re
import subprocess
from dataclasses import dataclass, field

# lib/parse.ts(12,5): error TS2345: Argument of type ...
_TSC_LINE = re.compile(
    r"^(?P<file>[^(\n]+)\((?P<line>\d+),(?P<col>\d+)\):\s+error\s+(?P<code>TS\d+):\s+(?P<msg>.*)$"
)

TSCONFIG_NAME = "tsconfig.codeshift.json"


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

    def for_file(self, rel_path: str) -> list[TypeError_]:
        stem = os.path.splitext(rel_path)[0]
        return [e for e in self.errors if os.path.splitext(e.file)[0].endswith(stem)]


@dataclass
class TestResult:
    ok: bool
    passed: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    raw: str = ""


class Validator:
    def __init__(self, root: str, source_dirs: list[str], extra_files: list[str],
                 test_command: str, strict: bool = True, timeout: int = 900):
        self.root = root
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

        proc = subprocess.run(
            f"{self.tsc} --noEmit -p {TSCONFIG_NAME}",
            cwd=self.root, shell=True, capture_output=True, text=True,
            timeout=self.timeout,
        )
        out = (proc.stdout or "") + (proc.stderr or "")
        errors, config_errors = [], []
        for line in out.splitlines():
            line = line.strip()
            m = _TSC_LINE.match(line)
            if m:
                errors.append(TypeError_(
                    file=m.group("file").strip(), line=int(m.group("line")),
                    col=int(m.group("col")), code=m.group("code"),
                    message=m.group("msg").strip(),
                ))
            elif line.startswith("error TS"):
                # project-level problem: bad config, missing file, bad option
                config_errors.append(line)
        return CompileResult(ok=not errors and not config_errors,
                             errors=errors, config_errors=config_errors, raw=out)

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
        except subprocess.TimeoutExpired:
            return TestResult(ok=False, raw="test command timed out")
        out = (proc.stdout or "") + (proc.stderr or "")
        return TestResult(ok=proc.returncode == 0, raw=out[-20000:])
