"""Freeze the jetton tool's outputs for the agent eval (scripts/eval_jetton.py; spec 06, § 5).

The model is then graded on the same data every run; Toncenter and the exchange APIs are not
touched during the eval. Addresses come from recorded API answers (tests/fixtures/jetton), not typed.

    PYTHONPATH=$PWD python -I scripts/record_jetton_eval.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
OUT = ROOT / "datasets" / "jetton_eval"
FIX = ROOT / "tests" / "fixtures" / "jetton"


def fixture(name: str) -> dict:
    return json.loads((FIX / name).read_text(encoding="utf-8"))


def addresses() -> dict[str, str]:
    from mena_agent.chain.toncenter import raw
    masters = fixture("masters.json")["response"]
    honeypot = next(a["contract_address"] for a in fixture("stonfi_assets_sample.json")["response"]["asset_list"]
                    if "asset:honeypot" in (a.get("tags") or []))
    return {"usdt": raw(masters["usdt"]["jetton_masters"][0]["address"]),
            "stonks": raw(masters["a"]["jetton_masters"][0]["address"]),
            "fake_stonks": raw(masters["fake"]["jetton_masters"][0]["address"]),
            "topblast_traded": raw(fixture("curve_topblast_traded.json")["address"]),
            "honeypot_usdt": raw(honeypot)}


def main() -> None:
    load_dotenv(ROOT / ".env")
    from mena_agent.tools.jetton import get_jetton

    OUT.mkdir(parents=True, exist_ok=True)
    for name, address in addresses().items():
        result = get_jetton(address)
        (OUT / f"{name}.json").write_text(json.dumps({"address": address, "result": result}, ensure_ascii=False,
                                                     indent=1) + "\n", encoding="utf-8")
        print(name, address, "errors:", result.get("errors"), "signals:", [s["code"] for s in result.get("signals", [])])
    pepe = get_jetton(name="PEPE")
    (OUT / "name_pepe.json").write_text(json.dumps({"name": "PEPE", "result": pepe}, ensure_ascii=False, indent=1)
                                        + "\n", encoding="utf-8")
    print("PEPE candidates:", pepe.get("candidates_total"))


if __name__ == "__main__":
    main()
