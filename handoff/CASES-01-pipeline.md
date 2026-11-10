# CASES-01 — core pipeline (typed drivers)

Run in order. Each case is isolated: fresh instance, full teardown, record in
`results.md` before moving on. Driver A/B per case. No recruiting/assessment framing.

## CASE-01-01 — one question becomes one card

- Purpose: question → gate/heuristics → worker → streamed answer, end to end.
- Setup: driver A: `.venv\Scripts\python -u -m copilot.console --interactive`
- Steps:
  1. Type: `How does a hash map resolve collisions?` and press Enter.
  2. Wait for the answer to finish printing (the `busy` prompt returns).
- Expect: in the newest session's `events.jsonl`: one `ask`, one `first_token`, one
  `answer` with `skipped=false`; the printed answer has `Say:`/`Do:`/`Key:` lines and a
  word count under ~70.
- Teardown: send an empty line to quit; confirm no `python -m copilot.console` remains.

## CASE-01-02 — a follow-up threads onto its parent

- Purpose: follow-up routing keeps context on one card instead of spawning an orphan.
- Setup: driver A (fresh).
- Steps:
  1. Type: `Explain how consistent hashing places keys on nodes.` Enter; wait for the
     answer to finish.
  2. Type: `How does that handle a node being added?` Enter; wait.
- Expect: `decision`/`ask` rows show the second question routed as a follow-up
  (`routed="followup"` in the `ask` row or a `card_merged`/`CONT` section in the second
  `answer`'s text); the second answer explicitly builds on the first (mentions nodes/
  remapping, not a fresh textbook intro). Two `ask` rows total; the second card's
  question is not duplicated as a third card.
- Teardown: empty line to quit.

## CASE-01-03 — a clause added mid-question merges

- Purpose: merge/combine window folds an immediate addition into the same request.
- Setup: driver A (fresh).
- Steps:
  1. Type: `Design a rate limiter for a public API.` Enter.
  2. Within ~1 second, type the addition: `It must survive ten thousand requests per
     second per node.` Enter.
  3. Wait for the answer.
- Expect: exactly one `ask` row whose prompt contains BOTH sentences; one `answer`.
  No second card for the addition.
- Teardown: empty line to quit.

## CASE-01-04 — a plain statement is not turned into a card

- Purpose: the answer writer may SKIP non-questions; nothing may crash or error.
- Setup: driver A (fresh).
- Steps:
  1. Type: `The deployment went fine and nothing broke today.` Enter; wait.
- Expect: the `answer` row has `skipped=true` OR a card exists with content — either is
  acceptable; what must NOT appear: a card `state="error"`, an `ask_failed` row, or a
  traceback in the console.
- Teardown: empty line to quit.

## CASE-01-05 — dismiss and clear from the keyboard

- Purpose: dismiss removes the newest card; clear starts a fresh phase.
- Setup: driver B: `.venv\Scripts\python -u -m copilot.main --stdin` (`--no-mouse` is supervisor-only; never pass it to copilot.main)
- Steps:
  1. Type two questions, ~5 s apart, let both answer.
  2. Press Ctrl+Alt+X. 3. Press Ctrl+Alt+C.
- Expect: after step 2 the newest card disappears from the cards window (previous card
  shows); `events.jsonl` has no error rows. After step 3 all cards are gone and a
  `phase_change` row with `label="manual"` appears.
- Teardown: Ctrl+Alt+Q quits the app; confirm the process exited.

## CASE-01-06 — a worker dying mid-answer fails that card only

- Purpose: one dead worker must not wedge the dispatcher; the next question still works.
- Setup: driver B (fresh, `--stdin`; never `--no-mouse` — that flag is supervisor-only).
- Steps:
  1. Type a question that needs a longish answer: `Walk me through how you would design
     a distributed job queue with at-least-once delivery.` Enter.
  2. Within 2 seconds, kill ONE worker of the running app with the README's scoped
     snippet (kill one `claude.exe` child of the app pid).
  3. Wait ~10 s. 4. Type: `What is the time complexity of a binary heap's pop?` Enter;
     wait for the answer.
- Expect: a `worker_exit` row (unexpected), a `worker_restart` row; the first card ends
  `state="error"`; the second question gets a normal `ask`/`first_token`/`answer` after
  the restart; the status line returns to ready.
- Teardown: Ctrl+Alt+Q; confirm exit.
