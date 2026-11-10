# CASES-02 — failure and recovery (live, destructive on purpose)

Run in order, one isolated case at a time; record in `results.md`. These cases
deliberately break things — use the scoped snippets in README.md, never
`Stop-Process -Name claude`. Each case names its driver; audio cases use driver C.

## CASE-02-01 — gate outage degrades to heuristics, never loses a line

- Purpose: with the semantic gate down, the breaker opens and the heuristics answer;
  the user's-questions mute and the pipeline keep working.
- Setup: in the shell, `$env:TYPESAFE_API_KEY = "sk-invalid-on-purpose"` then driver C:
  `powershell -ExecutionPolicy Bypass -File scripts\start.ps1 --listen --no-mic --no-mouse`
  (start.ps1 inherits the shell's environment).
- Steps:
  1. Wait ~8 s for startup. 2. Speak one clear question via speak-lines.ps1:
     `What is the difference between a process and a thread?`
  3. Wait for the card. 4. Ctrl+Alt+Shift+Q to stop.
- Expect: ≥3 `gate_error` rows, then a `gate_breaker` (state=open) row; a `decision`
  with action `fallback` (or `flush:fallback`); the question still gets a normal
  `ask`/`first_token`/`answer` and a usable card. No `task_error` storm.
- Teardown: Ctrl+Alt+Shift+Q; unset the env override (`Remove-Item Env:TYPESAFE_API_KEY`).

## CASE-02-02 — worker dies mid-answer; card errors; pipeline recovers

- Purpose: worker crash mid-stream is contained to that card.
- Setup: driver C (fresh, valid keys): `start.ps1 --listen --no-mic --no-mouse`.
- Steps:
  1. Speak: `Explain how a write-ahead log makes a database durable.` and within ~3 s
     kill ONE `claude.exe` child of the app (README snippet).
  2. Wait ~15 s. 3. Speak: `Give me the Big O of lookup in a balanced tree.` Wait.
- Expect: `worker_exit` (expected=false) + `worker_restart`; the first card shows an
  error state; the second question is answered normally after the worker is warm again;
  a `worker_ready` row for the new generation exists.
- Teardown: Ctrl+Alt+Shift+Q.

## CASE-02-03 — app crash restarts it; the restart loop is bounded

- Purpose: supervisor auto-restart after a native crash, and its cap.
- Setup: `start.ps1 --no-mouse` (no listening needed).
- Steps:
  1. Wait at least 12 s after the windows appear.
  2. Kill the app pythonw process (README snippet). Wait ~5 s — windows return.
  3. Repeat the kill after ≥12 s more, twice more (third and fourth crash).
  4. Press Ctrl+Alt+Shift+K once.
- Expect: after kills 1–3 an `app_exit` row with `crashed=true, restart=true` and a new
  `app_start` (cause `auto-restart after crash`); after the limit an
  `auto_restart_limited` row and the app STAYS dead; the manual K press starts it again
  (new `app_start`, cause from the keyboard toggle).
- Teardown: Ctrl+Alt+Shift+Q.

## CASE-02-04 — a refused speech-to-text key is fatal, not a spin

- Purpose: bad Deepgram key must stop that stream with one clear notice, app stays up.
- Setup: `$env:DEEPGRAM_API_KEY = "bad-key"` then
  `start.ps1 --listen --no-mic --no-mouse`.
- Steps:
  1. Wait ~10 s. 2. Ctrl+Alt+Shift+Q.
- Expect: exactly one `stt_fatal` row (speaker), no repeating `stt_drop` rows, no
  growing reconnect cadence; the app process stays alive until you stop it.
- Teardown: Ctrl+Alt+Shift+Q; `Remove-Item Env:DEEPGRAM_API_KEY`.

## CASE-02-05 — the meeting memo updates and reaches cards

- Purpose: the state keeper folds heard lines into a memo and context reaches prompts.
- Setup: driver C with `--no-jev` (heuristics path, so every final is answered):
  `start.ps1 --listen --no-mic --no-mouse --no-jev`.
- Steps:
  1. Speak two lines ~6 s apart: `We are building a photo backup service.`
     `How should we store the original files versus the thumbnails?`
  2. Wait ~10 s after the second answer. 3. Ctrl+Alt+Shift+Q.
- Expect: ≥2 `state` rows whose memo has a non-empty `stage`/`problem`; the second
  `ask` row's prompt contains the memo text (`State:` block) mentioning the backup
  service; no `state_task_error` or unlogged silent failure (a `state_error` row with a
  retry is acceptable; a permanent freeze without any row after step 2 is a FAIL).
- Teardown: Ctrl+Alt+Shift+Q.

## CASE-02-06 — screen pipeline degrades loudly, not silently

- Setup note: SKIP this case unless the machine is genuinely headless/RDP-disconnected
  or you can disable the display briefly — do not break your own session to run it.
- Steps (only if applicable): start driver C; if grabs fail (remote session cut,
  display lost), watch `events.jsonl`.
- Expect: after ~12 s of failed refreshes a `screen_loop_error` row appears (once per
  streak), the app keeps running, and listening/cards are unaffected.
- Teardown: Ctrl+Alt+Shift+Q.
