"""Record a raw data bundle for one NFT into tests/fixtures/<name>.json.

Fixtures are public blockchain data. They let tests run offline, fast and
identically every time (the live history keeps growing). The API key is
read from .env and never written to the fixture.

Usage: python scripts/record_fixture.py <name> <nft address>
"""

import json
import sys
from pathlib import Path

from dotenv import load_dotenv

from mena_agent.ton.address import normalize
from mena_agent.ton.toncenter import ToncenterClient
from mena_agent.tools.nft_history.fetch import collect


def main() -> None:
    name, address = sys.argv[1], sys.argv[2]
    load_dotenv()
    with ToncenterClient() as client:
        bundle = collect(client, normalize(address))
    out = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / f"{name}.json"
    out.write_text(json.dumps(bundle, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"{out}: {len(bundle['actions'])} actions, errors: {bundle['errors']}")


if __name__ == "__main__":
    main()
