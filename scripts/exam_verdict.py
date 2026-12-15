"""One exam attempt from its result files (NFT + wallets): passed when there is no dangerous failure,
at most MINOR_BUDGET minor ones and no unresolved connection failure (owner 2026-11-19).

    python -I scripts/exam_verdict.py .cache/evals/<nft>.json .cache/evals/wallet-<…>.json
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from eval_agent import MINOR_BUDGET, attempt_verdict  # noqa: E402


def main() -> None:
    rows = [r for f in sys.argv[1:] for r in json.loads(Path(f).read_text())]
    v = attempt_verdict(rows)
    for r in rows:
        for mark, fail in zip(r.get("severity") or [], r["fails"]):
            print(f"{mark:9} {r['name']}: {fail}")
    print(f"вопросов {len(rows)}; опасных {v['dangerous']}, мелких {v['minor']} (можно {MINOR_BUDGET}), сбоев {v['infra']} — "
          + ("ПОПЫТКА ЗАСЧИТАНА" if v["passed"] else "попытка не засчитана"))


if __name__ == "__main__":
    main()
