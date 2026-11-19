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
import tempfile
from contextlib import contextmanager
from pathlib import Path
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field

# lib/parse.ts(12,5): error TS2345: Argument of type ...
_TSC_LINE = re.compile(
    r"^(?P<file>[^(\n]+)\((?P<line>\d+),(?P<col>\d+)\):\s+error\s+(?P<code>TS\d+):\s+(?P<msg>.*)$"
)

TSCONFIG_NAME = "tsconfig.codeshift.json"


def normalize_path(path: str, root: str | None = None) -> str:
    path = posixpath.normpath(path.replace("\\", "/"))
    if root and (posixpath.isabs(path) or path.startswith("../")):
        base = os.path.realpath(root)
        path = os.path.relpath(os.path.realpath(os.path.join(base, path)), base).replace(os.sep, "/")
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
    identified: bool = False
    pending: list[str] = field(default_factory=list)
    messages: list[str] = field(default_factory=list)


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
        self.type_exports = {}
        self.tsc = self._resolve_tsc()
        self._write_tsconfig()

    def _resolve_tsc(self) -> list[str]:
        """Find a TypeScript compiler, or fail with a useful message.

        Never fall back to a bare `npx tsc`: with no local typescript, npx
        tries to DOWNLOAD a package and blocks forever on a confirmation
        prompt that nothing can answer. It also resolves bare `tsc` to
        `tsc@2.0.4`, an unrelated package that is not TypeScript.
        """
        local = os.path.join(self.root, "node_modules", ".bin", "tsc")
        if os.path.exists(local):
            return [local]
        command = ["npx", "--no-install", "tsc"]
        probe = subprocess.run([*command, "--version"], cwd=self.root,
                               capture_output=True, text=True, timeout=60)
        if probe.returncode == 0 and "Version" in (probe.stdout or ""):
            return command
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
                "allowImportingTsExtensions": True,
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
            "exclude": ["node_modules", "test", "tests", "**/__tests__/**"],
        }
        with open(os.path.join(self.root, TSCONFIG_NAME), "w") as fh:
            json.dump(cfg, fh, indent=2)

    # -- tier 1: types -----------------------------------------------------

    def compiled_files(self) -> set[str] | None:
        try:
            proc = subprocess.run([*self.tsc, "--listFilesOnly", "-p", TSCONFIG_NAME],
                                  cwd=self.root, capture_output=True, text=True, timeout=self.timeout)
        except (OSError, subprocess.TimeoutExpired):
            return None
        if proc.returncode:
            return None
        return {normalize_path(line.strip(), self.root) for line in proc.stdout.splitlines()}

    def module_shape(self, file: str):
        path = Path(self.root, file)
        try:
            cmd = ["node", "--require", "tsx/cjs", str(Path(__file__).with_name("module-shape.cjs")), str(path)]
            proc = subprocess.run(cmd, cwd=self.root, capture_output=True, text=True, timeout=30,
                                  env={k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"})
            for line in reversed(proc.stdout.splitlines()):
                if proc.returncode == 0 and line.startswith("CODESHIFT_EXPORTS "):
                    return json.loads(line.split(" ", 1)[1])
        except (subprocess.TimeoutExpired, OSError, ValueError):
            pass
        return None

    @contextmanager
    def validation_project(self):
        # TypeScript skips JSDoc checks in unmigrated callers under checkJs=false.
        # Temporary TS consumers check those public types on the defining module.
        modules = {f: names for f, names in self.type_exports.items() if Path(self.root, f).is_file()}
        if not modules:
            yield TSCONFIG_NAME, {}, ""
            return
        with tempfile.TemporaryDirectory(prefix=".codeshift-types-", dir=self.root) as temp:
            probe = Path(temp, "exports.ts")
            lines = []
            owners = {}
            for file, names in modules.items():
                spec = os.path.relpath(Path(self.root, file), temp).replace(os.sep, "/")
                for name in names:
                    line = len(lines) + 1
                    lines.append(f'import type {{ {name} as Checked{line} }} from {json.dumps(spec)};')
                    owners[line] = file
            probe.write_text("\n".join(lines))
            config = Path(temp, "tsconfig.json")
            config.write_text(json.dumps({"extends": str(Path(self.root, TSCONFIG_NAME)), "files": [str(probe)]}))
            yield str(config), owners, normalize_path(str(probe), self.root)

    def compile(self) -> CompileResult:
        # A rollback runs `git clean`, which removes this untracked file. If it
        # vanishes, tsc reports a config error that belongs to no file, every
        # per-file check then finds nothing, and files are accepted without
        # ever being validated. Re-create it before every compile.
        if not os.path.exists(os.path.join(self.root, TSCONFIG_NAME)):
            self._write_tsconfig()

        try:
            with self.validation_project() as (project, owners, probe):
                proc = subprocess.run([*self.tsc, "--noEmit", "-p", project],
                                      cwd=self.root, capture_output=True, text=True, timeout=self.timeout)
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
                file = normalize_path(m.group("file").strip(), self.root)
                line_no = int(m.group("line"))
                if file == probe and line_no in owners:
                    file, line_no = owners[line_no], 1
                errors.append(TypeError_(
                    file=file, line=line_no,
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
        env = {k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"}
        env["CODESHIFT_CONFIGS"] = str(Path(__file__).resolve().parents[1] / "configs")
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
        result = TestResult(ok=proc.returncode == 0, raw=raw, output_truncated=truncated)
        if (proc.stdout or "").lstrip().startswith("<?xml"):
            try:
                report = ET.fromstring(proc.stdout)
            except ET.ParseError:
                return result
            if report.tag != "testsuites":
                return result
            def collect(suite, parents):
                for child in suite:
                    name = child.get("name", "")
                    if child.tag == "testsuite":
                        collect(child, [*parents, name])
                    elif child.tag == "testcase":
                        title = " > ".join([*parents, name])
                        if child.find("failure") is not None or child.find("error") is not None:
                            result.failed.append(title)
                            failure = next(e for e in child if e.tag in ("failure", "error"))
                            if len(result.messages) < 5:
                                result.messages.append((failure.get("message") or failure.text or title)[:1500])
                        elif child.find("skipped") is not None:
                            result.pending.append(title)
                        else:
                            result.passed.append(title)
            collect(report, [])
            result.identified = True
            return result
        try:
            report = json.loads(proc.stdout or "")
            if "testResults" in report:
                for suite in report["testResults"]:
                    if suite.get("message") and len(result.messages) < 5:
                        result.messages.append(suite["message"][:1500])
                    file = os.path.relpath(suite["name"], self.root)
                    for case in suite["assertionResults"]:
                        title = f'{file} > {case["fullName"]}'
                        if case["status"] == "failed":
                            result.failed.append(title)
                        elif case["status"] == "passed":
                            result.passed.append(title)
                        else:
                            result.pending.append(title)
                result.identified = True
                return result
            for key in ("passes", "failures", "pending"):
                if not isinstance(report[key], list):
                    return result
            passed, failed, pending = ([item["fullTitle"] for item in report[key]]
                                       for key in ("passes", "failures", "pending"))
        except (ValueError, TypeError, KeyError):
            return result
        result.messages = [str(i.get("err", {}).get("message", i["fullTitle"]))[:1500]
                           for i in report["failures"][:5]]
        result.passed, result.failed, result.pending = passed, failed, pending
        result.identified = True
        return result
