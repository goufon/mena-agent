"""Regression on the frozen NFT dataset (plan 01 § 5, level 2).

The raw data (101 bundles, ~54 MB) lives in a GitHub release, not in git.
Expected answers (key facts per NFT, checked by the verify tool against
TonAPI and the network node on 2026-11-02) live in git next to the list.

Usage:
    python scripts/dataset_check.py            # download if needed, compare
    python scripts/dataset_check.py --update   # rewrite expected answers (after a reviewed change!)

Download needs `gh` logged in with access to the repo.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tarfile
from collections import Counter
from pathlib import Path

from mena_agent.registry import load
from mena_agent.tools.nft_history.analyze import analyze
from mena_agent.tools.nft_history.present import short_contract

ROOT = Path(__file__).resolve().parent.parent
# v2 = v1 history + contract_txs (code at deal time), 2026-11-02
# v3 = v2 + escrow_data (fee wallet, supervisor of current Mena escrows), 2026-11-03
TAG = "dataset-nft-history-v3"
ARCHIVE = "nft_history_v3.tgz"
SHA256 = "62babf73c8f2800d03e59e00df5a596247c4145d33ba99f114bf46ae7fd14091"
CACHE = ROOT / ".cache" / "datasets"
EXPECTED = ROOT / "datasets" / "nft_history_v3.expected.json"


def bundles_dir() -> Path:
    target = CACHE / "nft_history_v3"
    if target.exists():
        return target
    CACHE.mkdir(parents=True, exist_ok=True)
    archive = CACHE / ARCHIVE
    if not archive.exists():
        subprocess.run(["gh", "release", "download", TAG, "-p", ARCHIVE, "-D", str(CACHE)], check=True)
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    if digest != SHA256:  # a changed archive would silently change the "correct" answers
        sys.exit(f"sha256 mismatch: {digest} != {SHA256}")
    with tarfile.open(archive) as tar:
        tar.extractall(CACHE, filter="data")  # "data" filter: no absolute paths, no links outside
    return target


def facts(result: dict) -> dict:
    """The facts the dataset pins down; everything else may change freely."""
    if "transfers_count" not in result:
        return {"complete": result["complete"], "errors": result["errors"]}
    return {
        "complete": result["complete"],
        "invariant_violations": result["invariant_violations"],
        "owner": result["owner"]["address"],
        "burned": result["burned"],
        "transfers_count": result["transfers_count"],
        "owners_count": result["owners_count"],
        "sales": [(s["seller"], s["buyer"], s["marketplace"], [p["minimal_units"] for p in s["payment"]]) for s in result["sales"]],
        "owner_changes_via_contract": [(d["seller"], d["buyer"]) for d in result["owner_changes_via_contract"]],
        "swaps": len(result["swaps"]),
        "swaps_by_marketplace": dict(sorted(Counter(s["marketplace"] for s in result["swaps"]).items())),
        "taken_by_escrow_supervisor": len(result["taken_by_escrow_supervisor"]),
        "contracts": [short_contract(d)["contract"] for d in result["sales"] + result["swaps"]],
        "listings": result["listings"],
    }


def main() -> None:
    registry = load()
    got = {}
    for f in sorted(bundles_dir().glob("*.json")):
        bundle = json.loads(f.read_text(encoding="utf-8"))
        got[bundle["nft"]] = json.loads(json.dumps(facts(analyze(bundle, registry))))  # tuples -> lists
    if "--update" in sys.argv:
        EXPECTED.write_text(json.dumps(got, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
        print(f"expected answers written: {len(got)} NFT")
        return
    expected = json.loads(EXPECTED.read_text(encoding="utf-8"))
    bad = []
    for nft in sorted(set(expected) | set(got)):
        if expected.get(nft) != got.get(nft):
            diff = [k for k in set(expected.get(nft) or {}) | set(got.get(nft) or {})
                    if (expected.get(nft) or {}).get(k) != (got.get(nft) or {}).get(k)]
            bad.append(f"{nft}: {sorted(diff)}")
    print(f"NFT: {len(got)}; совпало с эталоном: {len(got) - len(bad)}; расходится: {len(bad)}")
    for line in bad:
        print("  " + line)
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
