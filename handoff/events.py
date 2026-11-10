# prints the newest (or a named) session's events.jsonl compactly: usage dropped, long text cut.
# Usage: .venv\Scripts\python handoff\events.py [session_id] [--full]
import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent / "logs" / "sessions"
args = [a for a in sys.argv[1:] if not a.startswith("--")]
full = "--full" in sys.argv
sdir = ROOT / args[0] if args else max(ROOT.iterdir(), key=lambda p: p.name)
print(f"session {sdir.name}")
kinds = Counter()
for line in (sdir / "events.jsonl").read_text(encoding="utf-8").splitlines():
    row = json.loads(line)
    kinds[row["kind"]] += 1
    row.pop("usage", None)
    if not full:
        for k, v in row.items():
            if isinstance(v, str) and len(v) > 400:
                row[k] = v[:400] + f"...(+{len(v) - 400})"
    print(json.dumps(row, ensure_ascii=False))
print("counts:", dict(kinds))
