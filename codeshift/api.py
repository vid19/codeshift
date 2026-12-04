"""Local HTTP entry point for the CodeShift migration engine."""
from __future__ import annotations

import json
from contextlib import asynccontextmanager
from pathlib import Path
import re
import subprocess
import sys
from typing import Literal
from uuid import uuid4

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .analyzer import _collect

ROOT = Path(__file__).resolve().parents[1]
RUNS = ROOT / "runs" / "dashboard"
DIST = ROOT / "frontend" / "dist"
CONFIG_DIR = ROOT / "configs"
EVENTS = {"planner_complete", "task_started", "task_finished", "task_aborted",
          "migrate_start", "migrate_empty", "migrate_truncated", "file_accepted",
          "file_rejected", "model_request", "model_response", "model_error",
          "model_retry", "validate", "final_repair_start", "final_repair_end", "final_validation_start"}
FIELDS = {"event", "file", "stage", "attempt", "position", "status", "repairs",
          "calls", "error_type", "execution_order", "t", "iteration", "errors",
          "remaining_errors", "reason", "outcome"}
@asynccontextmanager
async def lifespan(app: FastAPI):
    load_dotenv(ROOT / ".env", override=False)
    yield


app = FastAPI(title="CodeShift", lifespan=lifespan)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1"])


class Checkout(BaseModel):
    config: str
    repo: str = ""


class Migration(Checkout):
    memory: Literal["M0", "M2"] = "M0"
    context: Literal["C0", "C1", "C2"] = "C0"
    repair: Literal["R0", "R1", "R2"] = "R1"
    repair_context: bool = False
    provider: Literal["anthropic", "fake"] = "anthropic"


def local_write(request: Request):
    host = request.url.hostname
    origin = request.headers.get("origin")
    if host not in {"localhost", "127.0.0.1", "::1"} or (
            origin and origin != f"{request.url.scheme}://{request.url.netloc}"):
        raise HTTPException(403, "Open the dashboard directly on localhost.")


def config_files():
    return {path.stem: path for path in CONFIG_DIR.glob("*.json")
            if path.is_file() and path.stem != "TEMPLATE"}


def config_file(name):
    path = config_files().get(name)
    if path is None:
        raise HTTPException(400, "Choose a repository config.")
    return path


def configured_path(config, override):
    cfg = json.loads(config_file(config).read_text())
    return cfg, (ROOT / Path(override.strip() or cfg["path"]).expanduser()).resolve()


def checkout(config, override):
    cfg, path = configured_path(config, override)
    if not path.is_dir():
        raise HTTPException(400, f"Checkout folder does not exist: {path}")
    if RUNS.is_relative_to(path) or path.is_relative_to(RUNS):
        raise HTTPException(400, "Choose a source checkout outside the dashboard's run directory.")
    files = _collect(str(path), cfg["source_dirs"], cfg.get("extra_files", []), cfg.get("exclude", []))
    missing = [name for name in ("typescript", "tsx", "@types/node")
               if not (path / "node_modules" / name / "package.json").is_file()]
    return cfg, path, files, missing


@app.get("/api/configs")
def configs():
    return {"configs": sorted(config_files())}


@app.get("/api/checkout")
def inspect_checkout(config: str, repo: str):
    _, path, files, missing = checkout(config, repo)
    return {"path": str(path), "files": len(files), "missing": missing}


@app.post("/api/checkout/browse")
def browse_checkout(body: Checkout, request: Request):
    local_write(request)
    if sys.platform != "darwin":
        raise HTTPException(400, "Enter the repository path directly. Browse requires macOS.")
    _, start = configured_path(body.config, body.repo)
    while not start.is_dir():
        start = start.parent
    script = """
ObjC.import('AppKit');
function run(argv) {
    const app = $.NSApplication.sharedApplication;
    app.setActivationPolicy($.NSApplicationActivationPolicyAccessory);
    const panel = $.NSOpenPanel.openPanel;
    panel.canChooseDirectories = true;
    panel.canChooseFiles = false;
    panel.allowsMultipleSelection = false;
    panel.directoryURL = $.NSURL.fileURLWithPath(argv[0]);
    panel.message = 'Choose the CodeShift repository folder';
    app.activateIgnoringOtherApps(true);
    return Number(panel.runModal) === 1 ? ObjC.unwrap(panel.URL.path) : '';
}
"""
    try:
        result = subprocess.run(["/usr/bin/osascript", "-l", "JavaScript", "-e", script, str(start)],
                                capture_output=True, text=True, timeout=300)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise HTTPException(400, "The folder picker could not complete. Enter the repository path directly.") from exc
    if result.returncode:
        raise HTTPException(400, "macOS could not open the folder picker. Enter the repository path directly.")
    return {"path": result.stdout.removesuffix("\n") or None}


def load_job(run_id):
    if not re.fullmatch(r"[0-9a-f]{32}", run_id):
        raise HTTPException(404, "Run not found.")
    directory = RUNS / run_id
    metadata = directory / "job.json"
    if not metadata.is_file():
        raise HTTPException(404, "Run not found.")
    job = json.loads(metadata.read_text())
    return job, directory, directory / job["tag"]


@app.get("/api/runs")
def runs():
    metadata = sorted(RUNS.glob("*/job.json"), key=lambda path: path.stat().st_mtime, reverse=True)
    return [json.loads(path.read_text()) for path in metadata]


@app.post("/api/runs", status_code=202)
def start_run(body: Migration, request: Request):
    local_write(request)
    if not body.repo.strip():
        raise HTTPException(400, "Choose the repository folder.")
    cfg, path, files, missing = checkout(body.config, body.repo)
    if missing:
        raise HTTPException(400, "Install in the target checkout: " + ", ".join(missing))
    if not files:
        raise HTTPException(400, "The selected config has no eligible JavaScript files in this checkout.")
    if not re.fullmatch(r"[\w.-]+", cfg["repo"]):
        raise HTTPException(400, "Use a simple repository name in the config.")
    run_id = uuid4().hex
    directory = RUNS / run_id
    directory.mkdir(parents=True)
    repair_context = body.repair_context and body.context in {"C1", "C2"}
    tag = f"{cfg['repo']}__{body.memory}-{body.context}-{body.repair}__{run_id}"
    if repair_context:
        tag += "__repair-context-on"
    job = {"id": run_id, "tag": tag, "repo": cfg["repo"], "files": files, "can_cancel": True}
    args = ["--config", str(config_file(body.config)), "--repo-path", str(path),
            "--memory", body.memory, "--context", body.context, "--repair", body.repair,
            "--provider", body.provider, "--repair-context", "on" if repair_context else "off",
            "--runs-dir", str(directory), "--seed-label", run_id]
    with (directory / "terminal.log").open("wb") as log:
        subprocess.Popen([sys.executable, "-u", "-m", "codeshift.worker", str(directory), *args],
                         cwd=ROOT, stdout=log, stderr=subprocess.STDOUT,
                         stdin=subprocess.DEVNULL, start_new_session=True)
    (directory / "job.tmp").write_text(json.dumps(job))
    (directory / "job.tmp").replace(directory / "job.json")
    return job


@app.post("/api/runs/{run_id}/cancel", status_code=202)
def cancel_run(run_id: str, request: Request):
    local_write(request)
    job, directory, _ = load_job(run_id)
    if not job.get("can_cancel") or (directory / "exit.json").exists():
        raise HTTPException(409, "This run is no longer cancellable.")
    (directory / "cancel.requested").touch()
    return {"cancel_requested": True}


@app.get("/api/runs/{run_id}/progress")
def progress(run_id: str, offset: int = 0):
    job, directory, output = load_job(run_id)
    status = directory / "exit.json"
    code = json.loads(status.read_text()) if status.exists() else None
    trace = output / "trace.jsonl"
    events = []
    offset = max(0, offset)
    if trace.is_file():
        with trace.open("rb") as stream:
            stream.seek(offset)
            data = stream.read()
        data = data[:data.rfind(b"\n") + 1]
        offset += len(data)
        for line in data.splitlines():
            event = json.loads(line)
            if event["event"] in EVENTS:
                events.append({key: value for key, value in event.items() if key in FIELDS})
    cancel_requested = (directory / "cancel.requested").exists()
    cancelled = code == 130 and cancel_requested
    result_ready = code is not None and not cancelled and (output / "result.json").is_file()
    failure = None
    if code and not cancelled and not result_ready:
        failure_file = directory / "failure.txt"
        failure = failure_file.read_text() if failure_file.is_file() else "Run stopped before evaluation."
    return {"job": job, "events": events, "offset": offset, "exit_code": code,
            "result_ready": result_ready, "failure": failure, "cancelled": cancelled,
            "cancel_requested": code is None and cancel_requested}


@app.get("/api/runs/{run_id}/result")
def result(run_id: str):
    _, directory, output = load_job(run_id)
    path = output / "result.json"
    status = directory / "exit.json"
    if (not status.is_file() or not path.is_file()
            or (status.read_text() == "130" and (directory / "cancel.requested").exists())):
        raise HTTPException(404, "Evaluation is unavailable for this run.")
    return FileResponse(path, media_type="application/json")


@app.get("/api/runs/{run_id}/trace")
def trace(run_id: str):
    _, _, output = load_job(run_id)
    path = output / "trace.jsonl"
    if not path.is_file():
        raise HTTPException(404, "Trace is unavailable for this run.")
    return FileResponse(path, media_type="application/x-ndjson", filename="trace.jsonl")


app.mount("/assets", StaticFiles(directory=DIST / "assets", check_dir=False), name="assets")


@app.get("/", include_in_schema=False)
def frontend():
    if not (DIST / "index.html").is_file():
        raise HTTPException(503, "Build the frontend with npm --prefix frontend run build.")
    return FileResponse(DIST / "index.html", headers={"Cache-Control": "no-cache"})
