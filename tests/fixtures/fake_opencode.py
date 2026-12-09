"""Stand-in for `opencode`: emits 3 JSON events, writes hello.txt, dumps argv/env."""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

argv = sys.argv[1:]
workdir = Path(argv[argv.index("--dir") + 1])
dump = Path(os.environ["HOME"]).parent / "dump.json"
prompt = argv[-1]
dump.write_text(json.dumps({"argv": argv, "env": dict(os.environ), "cwd": os.getcwd()}))
if "sleep:" in prompt:
    time.sleep(float(prompt.split("sleep:")[1].split()[0]))
if "bgchild" in prompt:  # background child that keeps stdout open after we exit
    child = subprocess.Popen(["sleep", "30"], stdout=sys.stdout)
    (dump.parent / "child.pid").write_text(str(child.pid))
(workdir / "hello.txt").write_text("hello\n")
events = [
    {"type": "step_start", "part": {"type": "step-start"}},
    {"type": "tool_use", "part": {"tool": "write", "state": {"input": {"path": "hello.txt"}}}},
    {"type": "text", "part": {"type": "text", "text": "Hello from fake"}},
    {"type": "step_finish", "part": {"type": "step-finish", "tokens": {"total": 14}}},
]
for e in events:
    print(json.dumps(e), flush=True)
print("not json", flush=True)
