# End-to-end handoff pack — how to run it

You are the executing agent. Your job: run each case in `CASES-*.md` **one at a time, in
order, each in complete isolation**, record the outcome in `results.md`, and only then move
to the next case. Every case lists its own setup and teardown — do them fully, every time.
Never batch cases, never reuse a running instance between cases, never skip teardown.

## Hard rules

1. **One case at a time.** Finish case N (setup → steps → assertions → record → teardown)
   before reading case N+1.
2. **Isolation.** Each case starts a fresh instance. A fresh instance means a new session
   directory under `logs\sessions\<id>` — that directory is the case's ground truth.
3. **Record evidence, not impressions.** For every assertion, copy the exact `events.jsonl`
   rows (or absence of them) into `results.md`. PASS only when every expectation holds.
4. **SKIP honestly.** If a case needs a key or hardware you don't have, mark it SKIP with
   the reason. Do not fake steps.
5. **No recruiting/assessment framing anywhere** — not in what you type, not in what you
   speak, not in results. The other party in a call is "the other speaker" or "the remote
   participant".

## Safety before you touch anything

- This app installs **global** hotkeys (Ctrl+Alt+*) and, unless started with `--no-mouse`,
  a global low-level mouse hook: **Back, Forward and middle click stop working for all apps
  while the supervisor runs** (that is by design). Close anything sensitive, and prefer
  `--no-mouse` for every case that is not specifically testing mouse behavior.
- The kill switch is always available: **Ctrl+Alt+Shift+Q** kills the app and stops the
  supervisor. If a case leaves things running, press it.
- **Never** `Stop-Process` by name `claude` — that would also kill your own CLI processes.
  Use the scoped snippet below.
- Do not commit to git. Do not edit files under `copilot/` or `tests/`. If the app behaves
  contrary to an expectation, that is a finding — record it.

## Environment you need

- `.env` with `DEEPGRAM_API_KEY` (required for listening cases; run
  `powershell -ExecutionPolicy Bypass -File scripts\set-deepgram-key.ps1` first if missing).
- `TYPESAFE_API_KEY` for gate cases; if absent, start with `--no-jev` and mark gate-specific
  expectations SKIP.
- `claude auth login` done (worker answers need it).
- Repo root as working directory; `.venv` present. All commands below assume repo root.

## The three driver modes

**A. Console (pipeline only, no overlay, cheapest).** For routing/parser/card-content cases.
```powershell
.venv\Scripts\python -u -m copilot.console --interactive
# type one question per line; an empty line quits. Answers print in the console.
# scripted form (no keystrokes needed) — the final empty line quits:
"How does a hash map resolve collisions?`n`n" | .venv\Scripts\python -u -m copilot.console --interactive
```

**B. Overlay + typed input.** For cases that must assert on windows/UI.
```powershell
.venv\Scripts\python -u -m copilot.main --stdin
# type questions into the console that opens; both overlay windows appear.
# (--no-mouse is a SUPERVISOR-only flag; copilot.main rejects it — pass it to start.ps1 only.)
# scripted form (start it as a background process and pipe lines to its stdin).
```

**C. Overlay + real audio (full path: loopback → Deepgram → gate → workers → overlay).**
```powershell
powershell -ExecutionPolicy Bypass -File scripts\start.ps1 --listen --no-mic --no-mouse
# then speak lines into the output device (the app captures what is played):
powershell -ExecutionPolicy Bypass -File handoff\speak-lines.ps1 "How would you design a rate limiter?" "What changes at ten times the traffic?"
```
`--no-mic` is deliberate for most cases (no echo, no mic dependency); only mic-specific
cases drop it. `speak-lines.ps1` uses Windows SAPI, so it exercises real speech-to-text.
It needs a working audio output device; without one, mark audio cases SKIP.

## Driving primitives (you have no hands or eyes — use these)

- **Global hotkeys:** `powershell -ExecutionPolicy Bypass -File handoff\send-combo.ps1 "ctrl+alt+x"` (modifiers ctrl/alt/shift; keys a-z, 0-9, up/down/pgup/pgdn/space/enter). The app registers these globally, so focus does not matter.
- **Observe the screen:** `powershell -ExecutionPolicy Bypass -File handoff\shot.ps1 [-Out handoff\shot.png]` then Read the PNG. NOTE: the copilot overlay windows are invisible to screen capture by design (`WDA_EXCLUDEFROMCAPTURE`) — a shot shows the desktop but never the cards/pane. To read the overlay itself use `powershell -ExecutionPolicy Bypass -File handoff\window-text.ps1` (dumps every top-level window's title + text via UI Automation), or assert on `events.jsonl`.
- **Click:** `powershell -ExecutionPolicy Bypass -File handoff\click.ps1 -X <x> -Y <y>` (left click; find coordinates from the latest shot).
- **Piped stdin** for drivers A/B instead of keystrokes (see above).
- **Timing:** prefer `Start-Sleep` between steps over tight polling; the overlay answers in 2-6 s, worker restarts in ~5-10 s.

## Where to look (ground truth)

- **Newest** `logs\sessions\<id>\` = the current case's instance. Rows are JSON, one per
  line. Useful `kind` values: `heard`, `decision`, `ask`, `first_token`, `answer`,
  `phase_change`, `worker_ready`, `worker_exit`, `worker_restart`, `worker_stalled`,
  `worker_turn_error`, `worker_desync`, `ask_failed`, `gate`, `gate_error`,
  `gate_breaker`, `stt_connect`, `stt_drop`, `stt_error`, `stt_fatal`,
  `stt_backlog_dropped`, `mic_failed`, `listen_start`, `listen_stop`, `state`,
  `state_error`, `state_skipped`, `state_trimmed`, `state_task_error`, `screen_loop_error`,
  `placement`, `placement_skipped`, `app_start`, `app_kill`, `app_exit`,
  `auto_restart_limited`, `toggle_debounced`, `toggle_ignored`, `mouse_action`.
- Supervisor-side prints: `logs\supervisor.log`; app-side: `logs\copilot.log`.
- Artifacts in the session dir: `shot-N.png`, `place-N.png`, `speaker-N.wav`.
- App status is also mirrored in the status line of the cards window.

## Scoped process snippets (use these, not Stop-Process -Name)

```powershell
# the REAL app process. Under start.ps1 there are TWO pythonw processes matching
# copilot.main (the venv launcher and its child, the real app) — pick the child.
# Under driver B there is only one, so the fallback covers it:
$apps = @(Get-CimInstance Win32_Process -Filter "Name='pythonw.exe'" |
  Where-Object { $_.CommandLine -match 'copilot\.main' })
$ids = @($apps | ForEach-Object { $_.ProcessId })
$app = @($apps | Where-Object { $ids -contains $_.ParentProcessId })
if (-not $app) { $app = @($apps | Select-Object -First 1) }
$appPid = $app[0].ProcessId

# kill ONE worker of the running app (simulates a worker dying mid-answer):
Get-CimInstance Win32_Process -Filter "Name='claude.exe'" |
  Where-Object { $_.ParentProcessId -eq $appPid } |
  Select-Object -First 1 | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }

# kill the app itself (supervisor sees a native crash; ran<10s must NOT restart):
Stop-Process -Id $appPid -Force
```

## Results file

Append one line per case to `results.md`:
`- CASE-01-01: PASS | evidence: <short quote of the deciding rows>`
or `FAIL | expected <x>, saw <y> | session <id>` or `SKIP | <reason>`.
