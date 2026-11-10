# runs a driver and writes stdin lines on a schedule, so timed cases need no keystrokes.
# Usage: .venv\Scripts\python -u handoff\feed.py --at 6 "line one" --at 21 "line two" --at 36 @empty -- <cmd...>
# Each --at is seconds after the child starts; "@empty" sends an empty line (quits drivers A/B;
# PS 5.1 drops "" arguments to native exes).
# --stdin-open keeps stdin open after the last line (drivers that quit on EOF).
import subprocess
import sys
import threading
import time


def main() -> int:
    argv = sys.argv[1:]
    sep = argv.index("--")
    opts, cmd = argv[:sep], argv[sep + 1:]
    plan: list[tuple[float, str]] = []
    keep_open = False
    i = 0
    while i < len(opts):
        if opts[i] == "--at":
            plan.append((float(opts[i + 1]), "" if opts[i + 2] == "@empty" else opts[i + 2]))
            i += 3
        elif opts[i] == "--stdin-open":
            keep_open = True
            i += 1
        else:
            raise SystemExit(f"unknown option {opts[i]}")
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, text=True, encoding="utf-8")
    t0 = time.monotonic()

    def writer() -> None:
        for at, line in sorted(plan, key=lambda p: p[0]):
            time.sleep(max(0.0, at - (time.monotonic() - t0)))
            print(f"[feed {time.monotonic() - t0:6.2f}s] >> {line!r}", flush=True)
            try:
                proc.stdin.write(line + "\n")
                proc.stdin.flush()
            except OSError:
                return
        if not keep_open:
            proc.stdin.close()

    threading.Thread(target=writer, daemon=True).start()
    return proc.wait()


if __name__ == "__main__":
    sys.exit(main())
