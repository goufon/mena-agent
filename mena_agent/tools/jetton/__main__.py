"""python -m mena_agent.tools.jetton <master address> [--detailed] | --name <name>"""

import json
import sys

from dotenv import load_dotenv

from . import get_jetton

load_dotenv()
args = sys.argv[1:]
fmt = "detailed" if "--detailed" in args else "concise"
args = [a for a in args if a != "--detailed"]
if len(args) == 2 and args[0] == "--name":
    result = get_jetton(name=args[1], response_format=fmt)
elif len(args) == 1:
    result = get_jetton(args[0], response_format=fmt)
else:
    sys.exit("usage: python -m mena_agent.tools.jetton <master address> [--detailed] | --name <name>")
print(json.dumps(result, ensure_ascii=False, indent=2))
