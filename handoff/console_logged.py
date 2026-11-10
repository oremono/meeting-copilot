# driver A with a session record: copilot.console never calls session_log.start(), so its
# log_event calls are no-ops and no logs\sessions\<id>\events.jsonl appears. This wrapper starts
# a session, then runs the console module unchanged with the same arguments.
# Usage: .venv\Scripts\python -u handoff\console_logged.py --interactive
import runpy
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from copilot import session_log  # noqa: E402

s = session_log.start()
print(f"session {s.id}", flush=True)
sys.argv = ["copilot.console", *sys.argv[1:]]
runpy.run_module("copilot.console", run_name="__main__", alter_sys=True)
