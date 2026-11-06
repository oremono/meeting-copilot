"""Under pythonw stdout and stderr are None, so notices and tracebacks would vanish; send them to logs\\."""

import sys
import time
from pathlib import Path

LOGS = Path(__file__).resolve().parent.parent / "logs"


def log_to_file_without_console(name: str) -> None:
    if sys.stdout is not None:
        return
    LOGS.mkdir(exist_ok=True)
    sys.stdout = sys.stderr = open(LOGS / f"{name}.log", "a", encoding="utf-8", buffering=1)
    print(f"--- {time.strftime('%Y-%m-%d %H:%M:%S')} started: {' '.join(sys.argv[1:])}")
