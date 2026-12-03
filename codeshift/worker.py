"""Run one HTTP-submitted migration in an isolated process."""
from pathlib import Path
import os
import signal
import subprocess
import sys
import traceback


def execute(directory, args):
    try:
        from run import main as migrate

        return migrate(args)
    except SystemExit as exc:
        if isinstance(exc.code, str):
            print(exc.code, file=sys.stderr)
            if exc.code == "ANTHROPIC_API_KEY is not set.":
                (directory / "failure.txt").write_text(
                    "ANTHROPIC_API_KEY is missing. Add it to the repository's .env "
                    "and restart the backend, or select Fake (offline)."
                )
        return exc.code if isinstance(exc.code, int) else 1
    except Exception as exc:
        traceback.print_exc()
        (directory / "failure.txt").write_text(f"Migration stopped with {type(exc).__name__}.")
        return 1


def main(directory, args):
    code = 1
    try:
        if (directory / "cancel.requested").exists():
            code = 130
            return code
        child = subprocess.Popen([sys.executable, "-u", "-m", "codeshift.worker",
                                  "--execute", str(directory), *args], start_new_session=True)
        while True:
            try:
                code = child.wait(timeout=0.2)
                return code
            except subprocess.TimeoutExpired:
                if not (directory / "cancel.requested").exists():
                    continue
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                return_code = child.wait()
                code = return_code
                return code
            child.wait()
            code = 130
            return code
    finally:
        temporary = directory / "exit.tmp"
        temporary.write_text(str(code))
        temporary.replace(directory / "exit.json")


if __name__ == "__main__":
    if sys.argv[1] == "--execute":
        sys.exit(execute(Path(sys.argv[2]), sys.argv[3:]))
    sys.exit(main(Path(sys.argv[1]), sys.argv[2:]))
