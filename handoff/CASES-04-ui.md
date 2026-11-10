# CASES-04 — overlay behavior under streaming load

Run in order, one isolated case at a time; record in `results.md`. Driver B
(`copilot.main --stdin`; never pass `--no-mouse` to copilot.main — supervisor-only) unless stated. The overlay is invisible to `handoff\shot.ps1` (capture-excluded by design): read it with `handoff\window-text.ps1` and assert on `events.jsonl`.
Timing-sensitive steps say when to act — take a shot before and during. No
recruiting/assessment framing.

## CASE-04-01 — a dragged window is not yanked back while streaming

- Purpose: fit() during a drag must resize in place, not snap to the old slot.
- Setup: driver B (fresh).
- Steps:
  1. Type a question that streams for a while: `Explain how consistent hashing works,
     including virtual nodes and why they reduce load imbalance.`
  2. WHILE the answer streams (status line shows activity), drag the cards window to a
     clearly different position by pressing the left button on its title area, moving,
     releasing (use click.ps1 for press points if precise drag is impractical; a manual
     drag by the operator is also acceptable — note which was used).
  3. Take `shot.ps1` immediately after release, and again ~3 s later.
- Expect: in both shots the window stays where it was dropped (no snap-back while
  content keeps arriving); its size still adapts to content; after streaming ends it
  remains at the dropped position.
- Teardown: Ctrl+Alt+Q.

## CASE-04-02 — an empty follow-up never blanks the card

- Purpose: while a follow-up revision streams in, the previous answer must stay visible.
- Setup: driver B (fresh).
- Steps:
  1. Type: `Summarize how a write-ahead log provides durability.` Wait for the answer.
  2. Type a follow-up: `Now revise that for a distributed setting.` Watch the card
     continuously from the moment you press Enter; `shot.ps1` at ~1 s and ~3 s.
- Expect: at no point does the active card render empty — the first answer (or the new
  content) is visible throughout; when the revision lands, the card shows updated
  content marked as updated.
- Teardown: Ctrl+Alt+Q.

## CASE-04-03 — two streaming answers do not flap the active card

- Purpose: per-chunk activation churn must not alternate the visible card.
- Setup: driver B (fresh).
- Steps:
  1. Type two questions back to back (~1 s apart), both likely to stream:
     `Design a URL shortener service.` then `How would you shard its counter?`
  2. Watch the cards window while both stream; `shot.ps1` twice, ~2 s apart.
- Expect: the active card changes at most once per answer's first content (not per
  chunk); both cards complete; no flickering alternation in the shots.
- Teardown: Ctrl+Alt+Q.

## CASE-04-04 — code pane: tabs, paging, diff, live

- Purpose: fenced code lands in the pane and the navigation hotkeys work.
- Setup: driver B (fresh).
- Steps:
  1. Type: `Write a Python class for an LRU cache with O(1) get and put, then explain
     the trade-offs.` Wait for completion.
  2. `shot.ps1` — the code pane shows the class with line numbers and a tab labeled
     with the card.
  3. `send-combo.ps1 "ctrl+alt+k"` / `"ctrl+alt+j"` — the pane pages (status row shows
     pinned/live state).
  4. Type a follow-up: `Revise it to be thread-safe.` Wait.
  5. `send-combo.ps1 "ctrl+alt+d"` — a diff of before/after renders; `ctrl+alt+d` again
     returns to live code; `send-combo.ps1 "ctrl+alt+e"` jumps to the end.
- Expect: a tab per code block; `previous` diff against the pre-revision code (not older
  code); status line reflects pinned/live/diff state accurately; the card label does not
  say "streaming" after completion.
- Teardown: Ctrl+Alt+Q.

## CASE-04-05 — scroll follow respects the reader

- Purpose: scrolling up stops auto-follow; returning to the bottom resumes it.
- Setup: driver B (fresh).
- Steps:
  1. Type a question whose answer is long: `List and explain eight consistency models
     for distributed data, one paragraph each.` Wait for completion.
  2. Scroll the cards pane UP one page (mouse wheel over the cards window).
  3. Type a short follow-up and wait; `shot.ps1`.
  4. Scroll back to the very bottom; ask another short question; wait; `shot.ps1`.
- Expect: after step 3 the view did NOT auto-scroll (the new content did not yank the
  view); after step 4 it follows again (the newest content is visible without manual
  scrolling).
- Teardown: Ctrl+Alt+Q.
