"""python -m mena_agent.agent "вопрос с адресом NFT"

The answer comes from the model; the fact card, addresses and warnings are printed
by code (output.py).
"""

from __future__ import annotations

import sys

from dotenv import load_dotenv

from . import run
from .output import render


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit('использование: python -m mena_agent.agent "вопрос с адресом NFT"')
    load_dotenv()
    print(render(run(sys.argv[1])))


if __name__ == "__main__":
    main()
