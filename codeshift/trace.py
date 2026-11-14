"""Trace Logger.

Append-only JSONL, one record per event. Every trajectory metric in the report
is computed from this file, so log generously: anything not written here is
lost, and re-running an experiment to recover a missing field is expensive.
"""
from __future__ import annotations

import json
import os
import time


class Trace:
    def __init__(self, path: str):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.path = path
        self._fh = open(path, "a", encoding="utf-8")
        self.t0 = time.time()

    def log(self, event: str, **fields) -> None:
        record = {"t": round(time.time() - self.t0, 3), "event": event, **fields}
        self._fh.write(json.dumps(record, default=str) + "\n")
        self._fh.flush()

    def close(self) -> None:
        self._fh.close()
