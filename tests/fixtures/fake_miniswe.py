"""Stand-in for `python -m autominds.hands.miniswe_runner`: records argv/env, writes traj."""
import json
import os
import sys
from pathlib import Path

args = sys.argv[1:]
assert args[:2] == ["-m", "autominds.hands.miniswe_runner"]
Path(os.environ["FAKE_MINISWE_DUMP"]).write_text(
    json.dumps({"argv": args, "env": dict(os.environ)}))
Path(args[3]).write_text(json.dumps({"messages": [
    {"role": "system", "content": "s"}, {"role": "assistant", "content": "done"}]}))
