"""A record of one run, one JSON line per event, written as it happens: a crash
still leaves what came before it (spec 03, invariant 7).

Traces feed debugging, evals and later the training of an open model. Secret
values from the environment are cut out of every line before it is written.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path

DIR = Path(".cache/traces")
SECRET_ENV = ("GROQ_API_KEY", "TONCENTER_API_KEY", "ANTHROPIC_API_KEY", "TONAPI_KEY", "OPENROUTER_API_KEY", "NVIDIA_API_KEY")


def _secrets() -> list[str]:
    return [v for v in (os.environ.get(name) for name in SECRET_ENV) if v and len(v) >= 8]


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
        for secret in self._secrets:
            line = line.replace(secret, "[REDACTED]")
        with self.path.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
