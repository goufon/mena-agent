"""Watch for new versions of published contract code (Getgems open contracts).

Downloads the published compiled code from github.com/getgems-io/nft-contracts
(latest commit), computes code hashes and compares them with our registry
(mena_agent/registry/contract_codes.json). Prints hashes we do not know yet:
candidates for a human to add (with the commit as the source).

The downloaded files are DATA: they are only read as text/bytes and hashed,
never executed. Needs `gh` (public repo, any account).

Usage: python scripts/contract_codes_check.py
"""

from __future__ import annotations

import base64
import json
import re
import subprocess
import sys

from pytoniq_core import Cell

from mena_agent.registry import load

REPO = "getgems-io/nft-contracts"
CODE_BOC = re.compile(r"(\w+CodeBoc\w*)\s*=\s*['\"`]([A-Za-z0-9+/=\s]+)['\"`]")


def gh(path: str) -> str:
    return subprocess.run(["gh", "api", path], check=True, capture_output=True, text=True).stdout


def published(commit: str) -> dict[str, str]:
    """code hash -> where in the repo it was published."""
    tree = json.loads(gh(f"repos/{REPO}/git/trees/{commit}?recursive=1"))["tree"]
    found = {}
    for item in tree:
        path = item["path"]
        if not (path.endswith(".source.ts") or path.endswith(".boc")):
            continue
        raw = base64.b64decode(json.loads(gh(f"repos/{REPO}/contents/{path}?ref={commit}"))["content"])
        if path.endswith(".boc"):
            try:
                cells = [("file", Cell.one_from_boc(raw))]
            except Exception:
                cells = [("file", Cell.one_from_boc(base64.b64decode(raw)))]
        else:
            cells = [
                (name, Cell.one_from_boc(base64.b64decode(re.sub(r"\s", "", b64))))
                for name, b64 in CODE_BOC.findall(raw.decode("utf-8", "replace"))
            ]
        for name, cell in cells:
            found[base64.b64encode(cell.hash).decode()] = f"{path} ({name})"
    return found


def main() -> None:
    commit = json.loads(gh(f"repos/{REPO}/commits?per_page=1"))[0]
    sha, date = commit["sha"], commit["commit"]["committer"]["date"]
    known = load().contract_codes
    codes = published(sha)
    new = {h: where for h, where in codes.items() if h not in known}
    print(f"{REPO} @ {sha[:12]} ({date}): опубликовано кодов {len(codes)}, новых для реестра {len(new)}")
    for h, where in sorted(new.items(), key=lambda x: x[1]):
        print(f"  НОВЫЙ {h}  {where}")
    sys.exit(1 if new else 0)


if __name__ == "__main__":
    main()
