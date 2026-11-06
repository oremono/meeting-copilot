"""Probe what the claude CLI does with back-to-back questions on one warm process.

Scenarios (each on a fresh, prewarmed process):
  after_stop  - send Q2 the moment Q1's message_stop arrives (before `result`)
  mid_stream  - send Q2 right after Q1's first text token
  interrupt   - send an interrupt control_request after Q1's first token, then Q2

Run: .venv\\Scripts\\python -u spikes\\overlap_probe.py [scenario ...]
"""

import json
import os
import queue
import subprocess
import sys
import threading
import time

from cli_probe import BASE_FLAGS, CLAUDE, SYSTEM, WORKDIR, user_msg


def prio_msg(text: str, priority: str) -> str:
    """User message with the per-message priority field ("now" | "next" | "later")."""
    return json.dumps({"type": "user", "priority": priority,
                       "message": {"role": "user", "content": [{"type": "text", "text": text}]}}) + "\n"

Q1 = "Explain how a hash map works internally, including collision handling and resizing."
Q2 = "What's the difference between TCP and UDP?"
TIMEOUT = 45


class Proc:
    def __init__(self) -> None:
        env = {**os.environ, "MAX_THINKING_TOKENS": "0"}
        self.p = subprocess.Popen(
            [CLAUDE, *BASE_FLAGS, "--model", "haiku", "--system-prompt", SYSTEM,
             "--input-format", "stream-json", "--output-format", "stream-json",
             "--verbose", "--include-partial-messages"],
            cwd=WORKDIR, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, encoding="utf-8", bufsize=1,
        )
        self.events: queue.Queue = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        for line in self.p.stdout:
            try:
                self.events.put((time.perf_counter(), json.loads(line)))
            except json.JSONDecodeError:
                self.events.put((time.perf_counter(), {"type": "nonjson", "raw": line[:200]}))
        self.events.put((time.perf_counter(), {"type": "eof"}))

    def write(self, obj_line: str) -> float:
        self.p.stdin.write(obj_line)
        self.p.stdin.flush()
        return time.perf_counter()

    def next(self, timeout: float = TIMEOUT):
        return self.events.get(timeout=timeout)

    def drain_until_result(self) -> None:
        while True:
            _, ev = self.next()
            if ev.get("type") in ("result", "eof"):
                return

    def close(self) -> None:
        try:
            self.p.stdin.close()
            self.p.wait(timeout=10)
        except Exception:
            self.p.kill()


def label(ev: dict) -> str:
    t = ev.get("type", "?")
    if t == "stream_event":
        e = ev["event"]
        return f"stream:{e.get('type')}"
    if t == "result":
        return (f"result(is_error={ev.get('is_error')}, subtype={ev.get('subtype')}, "
                f"terminal_reason={ev.get('terminal_reason')}, uuids={len(ev.get('user_message_uuids') or [])})")
    if t in ("control_response", "control_request"):
        return f"{t}:{json.dumps(ev)[:220]}"
    sub = ev.get("subtype")
    return f"{t}/{sub}" if sub else t


def run(scenario: str) -> None:
    print(f"\n===== {scenario} =====")
    proc = Proc()
    proc.write(user_msg([{"type": "text", "text": "Reply OK."}]))
    proc.drain_until_result()

    t0 = proc.write(user_msg([{"type": "text", "text": Q1}]))
    q2_sent = None
    results = 0
    want_results = 2
    messages: list[list[str]] = []
    first_tok: list[float | None] = []
    last_label = None
    deadline = time.perf_counter() + TIMEOUT
    while results < want_results and time.perf_counter() < deadline:
        try:
            ts, ev = proc.next(timeout=max(0.1, deadline - time.perf_counter()))
        except queue.Empty:
            break
        lab = label(ev)
        if ev.get("type") == "stream_event":
            e = ev["event"]
            if e.get("type") == "message_start":
                messages.append([])
                first_tok.append(None)
            if e.get("type") == "content_block_delta" and e.get("delta", {}).get("type") == "text_delta":
                if messages:
                    messages[-1].append(e["delta"]["text"])
                    if first_tok[-1] is None:
                        first_tok[-1] = ts - t0
                if scenario == "priority_now" and q2_sent is None:
                    q2_sent = proc.write(prio_msg(Q2, "now"))
                    print(f"  {q2_sent - t0:6.2f}s  >> sent Q2 priority=now")
                    continue
                if scenario in ("mid_stream", "interrupt") and q2_sent is None:
                    if scenario == "interrupt":
                        tw = proc.write(json.dumps({"type": "control_request", "request_id": "int-1",
                                                    "request": {"subtype": "interrupt"}}) + "\n")
                        print(f"  {tw - t0:6.2f}s  >> sent interrupt")
                    q2_sent = proc.write(user_msg([{"type": "text", "text": Q2}]))
                    print(f"  {q2_sent - t0:6.2f}s  >> sent Q2")
                continue  # don't print every delta
            if e.get("type") == "message_stop" and scenario == "stop_priority_now" and q2_sent is None:
                print(f"  {ts - t0:6.2f}s  {lab}")
                q2_sent = proc.write(prio_msg(Q2, "now"))
                print(f"  {q2_sent - t0:6.2f}s  >> sent Q2 priority=now")
                continue
            if e.get("type") == "message_stop" and scenario in ("after_stop", "stop_interrupt") and q2_sent is None:
                print(f"  {ts - t0:6.2f}s  {lab}")
                if scenario == "stop_interrupt":
                    tw = proc.write(json.dumps({"type": "control_request", "request_id": "int-1",
                                                "request": {"subtype": "interrupt"}}) + "\n")
                    print(f"  {tw - t0:6.2f}s  >> sent interrupt")
                q2_sent = proc.write(user_msg([{"type": "text", "text": Q2}]))
                print(f"  {q2_sent - t0:6.2f}s  >> sent Q2")
                continue
        if ev.get("type") == "result":
            results += 1
        if ev.get("type") == "eof":
            print("  process exited")
            break
        if lab != last_label or not lab.startswith("stream:"):
            print(f"  {ts - t0:6.2f}s  {lab}")
        last_label = lab
    for i, m in enumerate(messages):
        ft = first_tok[i]
        rel = f" ({ft - (q2_sent - t0):.2f}s after Q2 sent)" if i == len(messages) - 1 and q2_sent and ft else ""
        print(f"  message {i + 1} first token at {ft if ft is None else round(ft, 2)}s{rel}")
        text = "".join(m).strip().replace("\n", " ")
        print(f"  message {i + 1}: {text[:160]}{'...' if len(text) > 160 else ''}")
    print(f"  alive: {proc.p.poll() is None}")
    proc.close()


def run_parallel() -> None:
    print("\n===== parallel (two warm processes) =====")
    procs = [Proc(), Proc()]
    for pr in procs:
        pr.write(user_msg([{"type": "text", "text": "Reply OK."}]))
    for pr in procs:
        pr.drain_until_result()
    sent = [pr.write(user_msg([{"type": "text", "text": q}])) for pr, q in zip(procs, (Q1, Q2))]
    for i, pr in enumerate(procs):
        first = stop = None
        while True:
            ts, ev = pr.next()
            if ev.get("type") == "stream_event":
                e = ev["event"]
                if first is None and e.get("type") == "content_block_delta":
                    first = ts - sent[i]
                if e.get("type") == "message_stop":
                    stop = ts - sent[i]
            if ev.get("type") in ("result", "eof"):
                break
        print(f"  proc {i + 1}: first token {first:.2f}s, message_stop {stop:.2f}s")
    for pr in procs:
        pr.close()


if __name__ == "__main__":
    for s in sys.argv[1:] or ["after_stop", "mid_stream", "interrupt", "stop_interrupt", "parallel"]:
        run_parallel() if s == "parallel" else run(s)
