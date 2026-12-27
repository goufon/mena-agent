"""A record of one run, one JSON line per event, written as it happens: a crash
still leaves what came before it (spec 03, invariant 7).

Traces feed debugging, evals and later the training of an open model. Secret
values from the environment are cut out of every line before it is written.
"""

from __future__ import annotations

import json
import time
import uuid
from pathlib import Path

from mena_agent.redact import SECRET_ENV, collect_secret_values, redact_secrets

DIR = Path(".cache/traces")


def _secrets() -> list[str]:
    return collect_secret_values()


class Trace:
    def __init__(self, directory: Path | str | None = DIR):
        self.run_id = f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}"
        self.path = None
        if directory is not None:
            Path(directory).mkdir(parents=True, exist_ok=True)
            self.path = Path(directory) / f"{self.run_id}.jsonl"
        self._secrets = _secrets()

    def write(self, event: str, **data) -> None:
        if self.path is None:
            return
        line = json.dumps({"t": round(time.time(), 3), "run": self.run_id, "event": event, **data},
                          ensure_ascii=False, default=str)
        line = redact_secrets(line, extra=self._secrets)
        with self.path.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
