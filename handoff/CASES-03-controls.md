# CASES-03 — controls: hotkeys, screenshot, placement, restart, supervisor

Run in order, one isolated case at a time; record in `results.md`. All hotkey presses go
through `handoff\send-combo.ps1`; observe the screen with `handoff\shot.ps1`. Driver B
(`copilot.main --stdin`; never pass `--no-mouse` to copilot.main — supervisor-only) unless stated. No recruiting/assessment framing.

## CASE-03-01 — dismiss and clear hotkeys

- Setup: driver B (fresh); type two questions ~5 s apart; let both answer.
- Steps: `send-combo.ps1 "ctrl+alt+x"`; `shot.ps1`; `send-combo.ps1 "ctrl+alt+c"`; `shot.ps1`.
- Expect: first shot shows the previous card after the newest is dismissed; second shot
  shows no cards; `phase_change` (`label="manual"`) in events.jsonl; no error rows.
- Teardown: `send-combo.ps1 "ctrl+alt+q"`; confirm the process exited.

## CASE-03-02 — click-through toggle

- Purpose: Ctrl+Alt+T lets the mouse through; toggling back restores click-through.
- Setup: driver B (fresh).
- Steps:
  1. `send-combo.ps1 "ctrl+alt+t"`.
  2. Drag test without real dragging: `click.ps1` on the cards window's status area, then
     `shot.ps1` (a click-through window ignores the click — nothing focuses/moves).
  3. `send-combo.ps1 "ctrl+alt+t"` again; click the same spot; `shot.ps1`.
- Expect: with click-through OFF the click lands (window may focus); with it ON the
  click passes to whatever is behind. If you cannot distinguish visually, PASS on the
  toggle not producing errors and both `shot.ps1` images saving.
- Teardown: Ctrl+Alt+Q.

## CASE-03-03 — screenshot hotkey answers what is on screen

- Setup: driver B (fresh). Open Notepad, type a short distinctive snippet (e.g.
  `def backoff(attempt): return min(2 ** attempt, 30)`), bring it to the front.
- Steps:
  1. `send-combo.ps1 "ctrl+alt+s"`.
  2. Wait ~15 s for the card.
- Expect: a card appears about the on-screen code; the session dir has a new `shot-N.png`
  containing the Notepad text and NOT the copilot overlay; a `place-N.png` exists; a
  `placement` row is in events.jsonl. (The card may ask a clarifying question — PASS on
  the artifacts + placement row.)
- Teardown: close Notepad; Ctrl+Alt+Q.

## CASE-03-04 — placement and the placement lock

- Purpose: Ctrl+Alt+P moves both windows; a second press during placement is skipped.
- Setup: driver B (fresh); wait until idle.
- Steps:
  1. `send-combo.ps1 "ctrl+alt+p"`; immediately `send-combo.ps1 "ctrl+alt+p"` again.
  2. Wait ~20 s; `shot.ps1`.
- Expect: exactly one `placement` row; a `placement_skipped` row for the second press;
  `place-N.png` saved; the windows moved to the declared region (visible in the shot).
- Teardown: Ctrl+Alt+Q.

## CASE-03-05 — worker restart hotkey is honest about in-flight cards

- Setup: driver B (fresh).
- Steps:
  1. Type a long question (`Design a distributed job queue with at-least-once delivery.`
     via stdin) and within ~2 s press `send-combo.ps1 "ctrl+alt+r"`.
  2. Wait ~10 s; type a short question (`What is O(log n)?`); wait.
- Expect: `worker_exit` rows for all four workers with `expected=true`; the first card ends
  in an error state (intentional); then `worker_ready` rows with bumped generations and the
  second question answered normally; no `task_error` rows. NOTE: the API restart path does
  not log `worker_restart` (that row is watchdog/recycle-only) — absence is correct here.
- Teardown: Ctrl+Alt+Q.

## CASE-03-06 — kill and restart under the supervisor

- Purpose: the kill switch TOGGLES (kill when running, start when dead); a double press
  debounces.
- Setup: `start.ps1 --no-mouse` (fresh).
- Steps:
  1. Wait for the windows; press `send-combo.ps1 "ctrl+alt+shift+k"` once; wait ~4 s;
     confirm zero `copilot.main` processes (killed, not restarted).
  2. Press the same combo once more; wait ~10 s; confirm the app is back (2 pythonw
     processes) and `shot.ps1` shows the desktop usable.
  3. Press the same combo twice within one second.
- Expect: step 1: `app_kill` row, app stays dead. Step 2: `app_start` (cause from the
  toggle), windows back. Step 3: `app_kill` then a `toggle_debounced` row and NO second
  toggle — the app stays in the state the first press left (verify: process count
  unchanged after the double press).
- Teardown: `send-combo.ps1 "ctrl+alt+shift+q"`; confirm supervisor exited
  (`logs\supervisor.log` last line mentions exit).

## CASE-03-07 — the close button ends the app AND the supervisor

- Setup: `start.ps1 --no-mouse` (fresh).
- Steps:
  1. `shot.ps1`; from the image compute the × button's coordinates (top-right of the
     cards window, ~14 px square in the status row); `click.ps1 -X <x> -Y <y>`.
  2. Wait ~3 s; check `logs\supervisor.log` and session events.
- Expect: an `app_exit` row with the close-button cause and exit code 77; the supervisor
  prints its exit line and stops (no supervisor process afterwards); a later kill-chord
  does nothing because no supervisor owns it.
- Teardown: none needed if the supervisor exited; otherwise Ctrl+Alt+Shift+Q.

## CASE-03-08 — mouse chords (ONLY without --no-mouse; optional)

- WARNING: while this case runs, Back, Forward and middle click are captured globally and
  lose their normal function in every app. Run it last in this file, then stop the
  supervisor immediately.
- Setup: `start.ps1 --listen --no-mic` (NO --no-mouse). Wait for windows.
- Steps:
  1. Press and release the mouse Back button → expect a screenshot card (same artifacts
     as CASE-03-03) — `mouse_action` row with `action=screenshot, sent=true`.
  2. Ask a question via stdin first, then press and release Forward → the card is
     dismissed (`mouse_action` with `action=dismiss`).
  3. Hold Back and scroll the wheel once → `mouse_action` with `action=code_page_up` or
     `code_page_down` (only if a code tab exists; otherwise SKIP this sub-step).
  4. Press Back and Forward within one second → the app is killed/restarted
     (`app_kill` with source `mouse Back+Forward`).
- Expect: each sub-step's `mouse_action` row with `sent=true`; nothing fires twice.
- Teardown: `send-combo.ps1 "ctrl+alt+shift+q"` IMMEDIATELY — side buttons return to
  normal only when the supervisor stops.
