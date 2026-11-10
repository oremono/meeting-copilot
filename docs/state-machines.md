# Implicit state machines — inventory & branch-risk analysis

A 14-agent read-only sweep of `copilot/` found **14 implicit state machines**. For each:
enumerated states (with the field that encodes them), the transition table, and a
branch-by-branch judgment of what can go wrong — HANDLED / PARTIAL / UNHANDLED with
`file:line` evidence and severity (Critical = crash/hang/lost question, High = wrong
behavior under realistic conditions, Medium = edge case, Low = theoretical).

No code was changed. This document is analysis only.

## System map

```mermaid
flowchart LR
    subgraph App["App process — one event loop (qasync)"]
        CAP["Loopback / Mic capture<br/>(capture.py)"] --> STT["Deepgram STT<br/>reconnect + turn assembler"]
        STT --> QG["QuestionGate<br/>(prefilter mode only)"]
        QG --> DIR["Director<br/>hold chain + Jev gate + phase"]
        SCR["ScreenWatcher<br/>OCR refresh loop"] --> DIR
        DIR --> DISP["Dispatcher<br/>request routing + card parser"]
        MEMO["StateKeeper<br/>memo loop"] -. context .-> DISP
        SCR -. context .-> DISP
        DISP --> W1["ClaudeWorker ×4<br/>process lifecycle"]
        W1 --> DISP
        DISP --> UI["Cards window<br/>recency + follow"]
        DISP --> CP["Code pane<br/>tabs / diff / follow"]
    end
    subgraph Sup["Supervisor process (separate)"]
        MH["Mouse hook<br/>chord machine"] --> EV["event queue"]
        HK["HotkeyThread<br/>register/dispatch/quit"] --> EV
        EV --> JOB["AppJob<br/>Job Object lifecycle"]
        EV -. synthetic hotkeys .-> HK2["App HotkeyThread"]
    end
    HK2 -. call_soon_threadsafe .-> DIR
    JOB -->|spawn suspended / TerminateJobObject| App
```

Three planes, three different concurrency disciplines:
- **App**: single event loop — races are await-point interleavings and timer callbacks, not data races.
- **Supervisor**: single thread + queue; races are cross-*process* (hotkey ownership, job liveness).
- **Win32 hooks**: callback thread → unbounded queue → SendInput → other process — no coalescing anywhere.

---

## 1. ClaudeWorker process lifecycle — `copilot/llm/worker.py`

States: `STOPPED` (`_stopping`), `STARTING` (`_ready=False` + `_restart_task`), `WARMING`
(`_warming`), `READY`/`BUSY` (`_ready` + `_pending`), `DRAIN-TO-RESTART` (`_restart_due`),
`RESTARTING`, `DEAD-ERROR` (`last_error`) + per-turn positional demux over `_pending`.

```mermaid
stateDiagram-v2
    [*] --> Stopped
    Stopped --> Starting : start() clears _stopping
    Starting --> Warming : spawn ok
    Starting --> DeadError : fail, retries 3× backoff 5/10 s
    Warming --> Ready : "Reply OK" result ≤ 120 s
    Warming --> DeadError : error / timeout
    Ready --> Busy : send()
    Busy --> Ready : last TurnResult
    Busy --> Drain : recycle_when_free() / max_turns
    Busy --> Restarting : stall 45 s — fails ALL pending
    Ready --> Restarting : idle recycle / unplanned exit
    Drain --> Restarting : pending drained
    Restarting --> Starting : kill planned + gather reader
    DeadError --> Starting : start() retry
    any --> Stopped : stop()
```

The most race-proofed machine in the codebase: `_life_lock`, `_planned_exits`,
generation counters, `shield`ed restart joins, stall watchdog that ticks even on quiet
stdout, bounded warm-up/start retries, exception-proof `_notify_free`. Tests pin V15/V22/
V24/V26/V47/V53/V69.

| Branch | Judgment | Sev |
|---|---|---|
| Restart during start / stop during spawn | HANDLED — `_stopping` re-checked after await; racing restart joined via `shield` (worker.py:130-139, 277-278, 329-332) | Low residual: `start()` clears `_stopping` unconditionally |
| Stop vs `_restart_task` race | HANDLED — 10 s wait then cancel; retry-loop sleep fits inside | Low/theoretical |
| Stall while warming | HANDLED — idle check guarded by `not _warming` | — |
| Pending turns failed on restart | HANDLED by design but **lossy**: in-flight cards die with `WorkerError`, only `WorkerNotReady` requeues (dispatcher.py:268) — an intentional Ctrl+Alt+R kills live answers | Medium (by design) |
| **Positional result matching (no ids)** | **PARTIAL — weakest point.** Every event goes to `_pending[0]`; a dropped/extra `result` silently misroutes turn 2's deltas into turn 1 until the 45 s stall fails everything. Comment says "resynced"; there is no resync (worker.py:411-418) | High, accepted tradeoff |
| **interrupt() targets `_pending[-1]`** | **PARTIAL** — correct only under the "older turns were priority-now aborted" invariant, which isn't enforced; stacked plain sends leave the running turn at `[0]` unmarked (worker.py:207-214) | Medium |
| **Unguarded stdin writes** | **PARTIAL** — `_write_turn` (worker.py:356) and `interrupt` (worker.py:213) write `self._proc.stdin` unguarded; a dead transport raises instead of `WorkerNotReady`, so the dispatcher *fails the card instead of requeueing*. `_drain` is guarded, these aren't | Medium |
| recycle(timeout) generation wait | HANDLED — `generation` captured before, bails on stopping/deadline | Low |
| Planned vs unplanned exits | HANDLED — `_planned_exits` keeps the log honest; reader-cancel leak theoretical (nobody cancels the reader) | Low |
| `was_ready` restart condition, retry bounds, max_turns off-by-one, `_on_free` exceptions | HANDLED (worker.py:396-434; tests V24, V69) | — |

**Fixes worth doing:** wrap both stdin writes like `_drain`; mark `_pending[0]` (running)
*and* `[-1]` in interrupt; add a cheap desync detector (result with zero preceding events
for that turn → fail fast instead of 45 s); make user-initiated restarts emit
`WorkerNotReady`-style failures so the dispatcher requeues live cards.

## 2. Dispatcher request/card routing — `copilot/dispatcher.py`

Machines: **Request** lifecycle (queue/live/flags), **Card.state**
(queued/answering/done/error/skipped/cancelled/merged), **worker availability**
(`_reserved`, `_thread_worker`, `preferred`+`wait_until`), fed by the **AnswerParser**.

```mermaid
stateDiagram-v2
    [*] --> Queued
    Queued --> Live : _pump picks free worker
    Queued --> Cancelled : dismiss
    Queued --> Merged : ask() within merge 1.5 s / combine 8 s + cue
    Live --> Answered : MessageStop / ok TurnResult
    Live --> Failed : bad TurnResult / WorkerError / exception
    Live --> Requeued : WorkerNotReady, &lt; 3 refusals
    Requeued --> Queued : appendleft, FIFO kept
    Live --> Cancelled : dismiss of anchor card
    Merged --> Live : resend same worker priority=now
    Merged --> Queued : its worker went down
```

Routing is **synchronous** (no `await` inside `ask`/`_combine`/`_pump`) — the strongest
possible race defense, and the reason double `_pump` entry points and the reserved set work.

| Branch | Judgment | Sev |
|---|---|---|
| **Listener exception in `_start`** | **PARTIAL, the worst gap found.** `card_updated` fires after `_live.add` but *before* `create_task` (dispatcher.py:249-256): a raising UI callback leaves the request in `_live` with no `_run` task — card stuck "answering", `busy` wedged forever. Elsewhere an unguarded `card_updated` in `_apply` turns every stream into an error card and loses the `answer` log row. Only `on_skip` is wrapped (dispatcher.py:385-388) | High |
| **Dismiss in the pick→send window** | **UNHANDLED** — `dismiss` sets `cancelled` and calls `interrupt()` before any turn is pending (no-op, worker.py:207-209); `_run` never re-checks `req.cancelled` before `send` (dispatcher.py:260-265). The dismissed question is still written to the CLI: tokens spent, question permanently in that worker's conversation history | High |
| Merge guard omits `skipped` | **UNHANDLED** — follow-up branch checks `not last.skipped`, merge branch doesn't (dispatcher.py:121 vs 126): a question within 1.5 s of a SKIP re-adds the just-removed card | Medium |
| Requeue bounds | HANDLED — `< 3`, off-by-one correct, `preferred` cleared on failed worker, `appendleft` keeps FIFO (test_runtime_reliability.py:178) | Low residual: `_combine` rebuilds the Request, resetting `send_failures` to 0 |
| Combine while worker down / double `_pump` / priority-now interleaving / cancel mid-stream | HANDLED — by scheduling order, `_reserved`, and the `req.cancelled` guard at dispatcher.py:355 (residual: a cancelled turn that never ends holds `busy` until the worker's 45 s stall) | Low |
| Gate overrides in `_open_section` | HANDLED, asymmetric by design — `routed="new"` forces *every* CONT to NEW even with a valid `ref` (dispatcher.py:415-416) | Low |
| Empty-revision asymmetry | PARTIAL — `_fail` prunes empty `@@CONT` sections, `_complete` doesn't: an empty titled revision persists on the parent; `_reset_output` erases the parent's earlier error without replacing it (dispatcher.py:421, 461-465, 476-483) | Medium-Low |
| Dismiss semantics (three-way split) / inflight / generation checks | HANDLED (test_dismissing_*; generation checked at ask *and* pick time) | — |

## 3. Streaming answer parser — `copilot/cards.py`

Five-state incremental parser: `_buf` / `_committed` / `_in_code` / `_started` / `skipped`,
plus the **Card revision selector** (`_current` picks the newest section with text).

| Branch | Judgment | Sev |
|---|---|---|
| Partial-line hold logic (prefix match against `SKIP`/`@@`/fence) | HANDLED — holds only until newline or divergence; chunk-boundary equivalence tested at sizes 1-16 | Low |
| Fence mismatch | HANDLED — extra close impossible; `finish()` closes unclosed fences and is idempotent | Low |
| `@@` inside code, header regex strictness, SKIP only pre-start, blank leading lines | HANDLED (tests) | Low |
| **Tail loss if `finish()` never runs** | **PARTIAL** — `parser.finish()` is only called on `MessageStop` (dispatcher.py:360-362); a `TurnResult`-without-stop path calls `_complete` and discards the buffered partial line and open fence | High (needs protocol violation) |
| **Code-only revision staleness** | **UNHANDLED** — `_current()` judges emptiness on `TextBlock`s only (cards.py:214-215): a `@@CONT` answered with only code makes `first_line()`/`answer_text()` fall back to the *previous* revision's text while `label` shows the new title — Recent/context rows show a mixed card | High, realistic ("show me the code") |
| CRLF retention in emitted Text/Code | UNHANDLED, cosmetic | Low |

## 4. Director hold/decide/act pipeline — `copilot/director.py`

The hold chain: `Idle → Gating (lock held, _held cleared) → Held | Acting | PhaseChange`,
with a `call_later` timer chain and `_held_first`-anchored caps (soft 8 s when quiet, hard 20 s).

```mermaid
stateDiagram-v2
    [*] --> Idle
    Idle --> Gating : speaker final under lock
    Gating --> Held : decide() = hold
    Gating --> Acting : decide() = act
    Gating --> Phase : phase_p ≥ threshold
    Held --> Gating : next final merges held text
    Held --> Acting : _expire_hold (stale / capped) or user turn &gt; 2 words
    Phase --> Acting : cards/memo/transcript/recycle cleared
    Acting --> Idle
    Acting --> Held : exception restore (unless newer hold)
```

| Branch | Judgment | Sev |
|---|---|---|
| Timer vs flush identity | HANDLED — `_held[0] != held_at` + `_flush_this` re-validates under lock (director.py:155-156, 317-323; tests) | Low |
| **Flush failure doesn't re-arm the timer** | **PARTIAL** — `_flush` restores the hold and re-raises, but the fired timer is gone: in a quiet meeting the restored fragment now waits forever (next final or nothing) (director.py:163-183) | Medium |
| User turn during gate call | HANDLED — `_user_turns` snapshot compare forces `allow_hold=False` (director.py:278, 295); 2-word backchannel boundary accepted | Medium, mitigated |
| Exception in `_act` after `_new_phase` | PARTIAL — restore tags pre-phase text to the new phase; exception *inside* `_new_phase` leaves half-switched state with a restored hold | Medium |
| **qa-phase leak when gate is down** | **PARTIAL** — `verdict=None → "fallback"`, bypassing the qa mute: cards appear during the user's-questions phase whenever Jev is broken (director.py:190-196) | Medium |
| Caps vs speaker talking (soft only when quiet, hard regardless) | HANDLED — re-check every 1.25 s, `_held_first`-anchored (tests 54-98) | — |
| Screen snapshot/fresh-image race | HANDLED — snapshot replaced atomically, `png` copies, fresh grab bounded by `wait_for(1.0)`; cost: Director lock held ≤1 s blocks STT handling | Low (latency) |
| Packet held-fragment exclusion, carried/utts accounting, BaseException | HANDLED | Low |

## 5. Decision cascade + circuit breaker + prefilter gate — `jev_gate.py`, `gate.py`, `followup.py`

`decide()` is a pure branch cascade (fallback → hold → ignore → backchannel → fallback-band →
combine → followup → new); `JevGate` breaker is `closed ⇄ open(30 s)` on 3 consecutive failures;
`QuestionGate` holds <3-word no-`?` fragments (prefilter mode only).

| Branch | Judgment | Sev |
|---|---|---|
| Hold disjunct ordering (incomplete@0.6 beats confirming) | HANDLED — flush re-decides with `allow_hold=False` | — |
| `confirming ≥ 0.75` drops a drifting real question | PARTIAL — tuned from replays, but no near-miss logging to detect threshold drift (run variance ±0.07 documented at jev_gate.py:99-102) | Medium |
| Backchannel band | HANDLED — cue-less imperatives like "Count the retries." can slip through, needs mass 0.35-0.8 first | Low |
| `continues_inflight` with no inflight | PARTIAL — falls to `new` for a sentence extending the just-finished answer; dispatcher merge window mitigates | Medium |
| Malformed Jev reply | HANDLED — any `KeyError`/`ValueError` → `gate_error` → heuristics; but one bad key voids all 8 answers | Low |
| Breaker | HANDLED — injected clock, tested; gaps: skipped calls invisible in log; memory-only (process restart resets it) | Low |
| **QuestionGate drops short real questions** | **UNHANDLED by design** — "Go on.", "Why though" held then dropped if speaker pauses; silent question loss (dormant in default Jev mode, live with `--no-jev`) | High in prefilter mode |
| `is_followup_fragment` false positives (bare "why"/"so") | PARTIAL — fallback mode only; Jev shadows it except in the fallback band, where both machines decide the same line | Medium |

## 6. Deepgram STT — `copilot/stt/deepgram.py`

Three machines: **TurnAssembler** (`_parts`/`_interim`/`shown`), **session**
(`stopped` flag + sender task), **reconnect supervisor** (`backoff`/`attempt`).

| Branch | Judgment | Sev |
|---|---|---|
| Double-close (speech_final then UtteranceEnd), empty final, flush with empty parts, interim kept on drop | HANDLED (tests test_stt.py:32, 65-69, 83-88) | — |
| **In-stream `{"type":"Error"}` ignored** | **UNHANDLED** — quota/revoked-key mid-session is not an `InvalidStatus`, so the fatal check never sees it; server closes → retry forever with a UI error every ≤15 s (deepgram.py:65-66, 128-134) | High |
| **`on_error` called unguarded** | **UNHANDLED** — `run()` calls it directly at deepgram.py:131/140, outside `_emit`'s protection; a UI callback bug kills the stream task permanently: silent deafness with no reconnect | High |
| Sender dies while receiver hangs | PARTIAL — surfaced only after the recv loop ends; bounded by ping_interval=20 (~20 s dead time) | Medium-High |
| Reconnect backlog cut mid-word / turn duplication across reconnect | PARTIAL — deliberate keep-1 s tail; leading partial word and word-doubling unaddressed downstream | Medium |
| Backoff growth/reset, clean-close escalation, unbounded attempt counter | HANDLED (Low) | — |

## 7. Listening pipeline + captures — `listening.py`, `capture.py`

`ListenController`: OFF → STARTING → ACTIVE → STOPPING → OFF (+ MIC-FAILED-PARTIAL);
capture: NEW ⇄ RUNNING ⇄ DEAD → STOPPED.

| Branch | Judgment | Sev |
|---|---|---|
| Start idempotency, half-start cleanup, stop timeout leak | HANDLED (bounded leak; tasks cancelled at next await; tested) | Low |
| **Pump death = silent deafness** | **PARTIAL, top gap** — any exception outside the recorder try (e.g. `np.frombuffer` on a malformed chunk) kills the pump → STT starves while the UI says "listening". `_watch` can't distinguish a quiet call from a dead pump (capture still updates `last_chunk_at`); no auto-restart, `active` stays True | High |
| `rec.close()` unguarded in `stop()` | UNHANDLED — full disk aborts `stop()`: recorders leak, state half-cleared (listening.py:116-117); dead recorders are dropped from the pump's local list but not from `_recorders`, so stop() re-closes the known-bad one | Medium |
| `_tap` partial failure leaks an open WAV | UNHANDLED — first recorder created but never appended if the second `_record()` raises (listening.py:131-134) | Medium |
| Stale `_last_loud` across restart | UNHANDLED — first final after toggle logs garbage end-of-speech latency (listening.py:219) | Medium (telemetry) |
| Output-device switch mid-session (Bluetooth, default change) | UNHANDLED — PortAudio aborts stream → watch warns once, never re-resolves; user must restart listening | Medium |
| Mic failure | HANDLED by design — speaker-only with notice; transient failures never retried | Medium |
| `_final` consumer exception | HANDLED by containment — but the uid is burned with no card (traceability broken, question lost, only `stt_callback_error` in log) | Medium |

## 8. Mouse chord machine — `copilot/ui/mouse_map.py`

`held` / `used` / `_down_at` with lost-button-up recovery and a 1 s TOGETHER_S kill chord.

| Branch | Judgment | Sev |
|---|---|---|
| Lost-up recovery, TOGETHER_S guard, used-set semantics, up-without-down | HANDLED and genuinely well-tested (test_mouse_map.py:87-116) — a hard state machine done right | — |
| **Wheel storm** | **PARTIAL** — every smooth-scroll delta enqueues one synthetic hotkey burst; no coalescing in the hook, queue, or `send()`: dozens of page/cards actions per flick (mouse_map.py:96-103, supervisor loop) | High (usability) |
| Dead zone after lost Back-up | PARTIAL — a later Forward tap is silently swallowed until Back is pressed again; documented intent but a real UX trap | Medium |
| Hook death | UNHANDLED — if Windows drops the hook (slow callback once, or `GetMessageW` −1 at mouse_map.py:176), the mouse silently dies forever; no watchdog, `failed` stays empty, exception swallowed by ctypes under pythonw | Medium |
| `LLMHF_LOWER_IL_INJECTED` not filtered, unbounded events queue, hook exceptions invisible | PARTIAL/Low | Low |

## 9. Supervisor + hotkeys — `supervisor.py`, `hotkeys.py`, `exit_codes.py`

`AppJob`: DEAD ⇄ STARTING ⇄ RUNNING, SELF-ENDED, KILLED; loop: event pump + 1 s debounce + 1 s poll.

| Branch | Judgment | Sev |
|---|---|---|
| Job lifecycle (suspended spawn, assign, resume, failure paths) | HANDLED — no handle leaks on start failure | — |
| **`SetInformationJobObject` failure only prints** | **PARTIAL, contract-voiding** — `_KILL_ON_JOB_CLOSE` silently lost: supervisor dies → app + claude.exe workers outlive it, the exact thing the job exists to prevent (supervisor.py:120-125) | High |
| **Post-start mouse-action drop window** | **PARTIAL** — app registers its hotkeys seconds after `NtResumeProcess`; until then `taken()` is False and Back/Forward/etc. are silently dropped (supervisor.py:255-258) | High (usability) |
| **Unbounded auto-restart** | PARTIAL — any crash ≥ 10 s after start restarts forever (no counter/backoff); "no restart loop" comment only prevents fast loops (supervisor.py:164-176) | Medium |
| Close-button resurrection race | PARTIAL — a K press in the ≤1 s poll window after a close-click restarts the app, contradicting the close-button guarantee (supervisor.py:240-268) | Medium |
| Combo fallback mismatch | PARTIAL — supervisor probes only `ACTIONS[name]`; if the app fell back to its alternate combo, `taken()` mis-reports and keys can land in an IDE (supervisor.py:255) | Medium |
| Toggle debounce, kill-then-start, single-threaded pump, session full-disk | HANDLED | Low |
| HotkeyThread registration retry, `send()` shift-lifting, `taken()` probe id | HANDLED (tests pin the shift-lift and combo-disjointness invariants) | Low residual: GetAsyncKeyState probe vs injection non-atomic |

## 10. StateKeeper memo loop — `copilot/state_keeper.py`

Idle → Gathering (0.8 s batch) → Waiting (`wait_ready`) → Ask (20 s timeout) → Covered,
with Retry-pending (`_failures`, MAX_RETRIES=2, MAX_QUEUED=40) and a `_phase` generation.

| Branch | Judgment | Sev |
|---|---|---|
| Batch swap / `_kick` single-flight / retry bounds / phase discard | HANDLED and well tested (single-loop atomicity does the work) | — |
| **`wait_ready(30)` False → requeue → `return`** | **PARTIAL, liveness gap** — the *only* restart is "the next heard line": a quiet meeting (or a phase-change recycle whose warm-up exceeds 30 s, warmup limit is 120 s) leaves the memo frozen indefinitely (state_keeper.py:234-237) | Medium |
| Timeout + interrupt while turn may have completed | PARTIAL — cancelled Turn's result leaks; interrupt-with-nothing-running against claude unverified | Low-Medium |
| `MAX_QUEUED` trim | PARTIAL — trims from the front (the just-retried oldest batch first), silently, and `_memo_covers` then claims coverage the memo doesn't have (state_keeper.py:275-277) | Medium |
| `force_screen` overwritten by a failed batch's hash restore | PARTIAL — memo-only impact (the card still gets live screen text) | Low-Medium |
| Exceptions in `_run` outside the ask try | UNHANDLED — done callback retrieves but never logs; failure invisible, self-heals on next heard | Low-Medium |
| `priority="now"` abort safety | HANDLED by wiring only — the state worker is dedicated; nothing in StateKeeper would prevent a shared-worker footgun | Low |

## 11. ScreenWatcher + screenshot — `screen_context.py`, `screenshot.py`

Lifecycle task + refresh loop (hash-gated OCR) + ad-hoc `fresh_image` + monitor grab.

| Branch | Judgment | Sev |
|---|---|---|
| Double-start/stop, blank-frame hash reset, exception swallow in `_loop`, PIL copy-before-thumbnail | HANDLED | — |
| **`fresh_image` vs snapshot app mismatch** | **PARTIAL** — between director reading `snapshot.at` and the fresh grab, the foreground app can change: a card can carry Chrome's OCR text with Excel's image; nothing correlates the two (screen_context.py:246-255, director.py:334-346) | High (wrong screenshot) |
| **No-monitors IndexError** | **UNHANDLED** — headless RDP: `monitors[0]` raises inside the screenshot path; the press's question is lost (screenshot.py:19-21; only `_spawn` logging catches it) | High (that press) |
| Silent `_loop` degradation | PARTIAL — a dead mss/OCR path leaves stale snapshots with zero signal (screen_context.py:261-262) | Medium |
| Title-change forces full OCR of an unchanged image | UNHANDLED cost (IDE titles change constantly) | Medium |
| OCR slower than interval | PARTIAL — serialized so no overlap, but drift is unbounded and unthrottled | Medium |
| 64×36 hash collisions, PID-reuse of `ignore_pid` | HANDLED/undocumented | Low |

## 12. Overlay UI — `overlay.py`, `panel.py`, `code_pane.py`

Three machines: **Panel** (click-through/drag/`slot`), **CardsWindow** (`_recency` active-card
+ `follow` scroll), **CodePane/CodeView** (tab lifecycle, `collapsed`/`hold_focus`,
per-view `follow`/`showing_diff`).

| Branch | Judgment | Sev |
|---|---|---|
| Two streaming cards (no activation flapping), unknown-id updates, phantom recency, fail-closed capture exclusion | HANDLED and tested (test_ui.py:126, 206-235, 319-337) | — |
| **Drag vs `fit()` race** | **UNHANDLED** — every streamed flush and STT partial calls `fit()`, which snaps the window back to `slot` *mid-drag*; on release the yanked-back position becomes the slot (panel.py:71-78, 135-146). Tests cover fit-after-release, not fit-during-drag | High (usability) |
| **Compact blank-out on empty newest section** | **UNHANDLED** — `@@CONT` renders `sections[-1:]`; an empty revision hides the previous good answer until content streams (seconds; forever on a stall) (overlay.py:101) | High (usability) |
| `follow` dead zone at `maximum == 0` | PARTIAL — `maximum > 0` guard blocks re-evaluation; new content pins the view at top after mass-dismiss until a manual scroll (overlay.py:246-249) | Medium |
| Diff-then-stream | HANDLED by design (view re-renders on exit) — residue: user reads a silently staling diff; follow-scroll suppressed while diffing | Medium |
| `previous` baseline skew | PARTIAL — a follow-up whose immediate predecessor had no code diffs against an older block (code_pane.py:239-250) | Medium |
| Card "streaming" label after error/cancel | PARTIAL — pane papers over the open fence (`view.closed=True`) but the card label still reads "code → pane · N lines, streaming" from `block.closed` | Medium |
| Orphan `indexOf==-1`, `unseen_tabs` clamp, `hold_focus` stickiness, font clamp | HANDLED | Low |

## 13. App wiring — `main.py`, `console.py`

App lifecycle, 19-action hotkey dispatch (thread → `call_soon_threadsafe`), listen toggle,
screenshot path, restart, placement, demo/stdin/interactive loops.

| Branch | Judgment | Sev |
|---|---|---|
| Hotkey repeat (MOD_NOREPEAT), busy-handler isolation, shutdown ordering, registration retry, listener coalescing with per-card containment | HANDLED | — |
| **Console Ctrl+C orphans warm claude.exe** | **UNHANDLED** — `KeyboardInterrupt` propagates past worker `gather(stop())` in console paths (outside the supervisor job); same for `gather(*asks)` without `return_exceptions=True` skipping listener/screen/gate cleanup | High (process leak) |
| **`--demo` without `--snapshot` never exits** | **UNHANDLED** — `_quit` never set; also `while dispatcher.busy` spins have no timeout, so a wedged worker hangs the demo/scripted replay forever (main.py:492-502, 152, 202) | High (scripted use) |
| `await toggle_listen()` at startup unguarded | PARTIAL — missing `DEEPGRAM_API_KEY` takes the whole app down instead of showing an error card (main.py:221) | Medium |
| `listening` flag vs `listener.active` drift | PARTIAL — a crashed pipeline task flips `active` False while the flag stays True: status says "● listening" on a dead pipeline until the next toggle (main.py:176, 308-335) | Medium |
| Screenshot merge-window collision | PARTIAL — a screenshot pressed within 1.5 s of a spoken question is merged into that card's text; the skip-notice prefix check never matches; screen context silently lost | Medium |
| Screenshot concurrency | PARTIAL — no lock on `_grab_hidden`; two presses interleave hide/show and the overlay can appear in the second shot | Medium |
| Restart mid-answer → live cards error | PARTIAL — honest but user-hostile; no requeue for planned kills (see machine 1) | Medium |
| Queued hotkey at loop close, cancelled `_tasks` never awaited | PARTIAL — daemon threads die with tracebacks in the log | Low |

## 14. Supporting machines — `transcript.py`, `session_log.py`, `protocol.py`, `layout.py`

| Machine / branch | Judgment | Sev |
|---|---|---|
| Transcript rolling window (insertion sort, equal-`at` stable, trim, clear-keep) | HANDLED; residual: `clear` resurrects keep-utterances already trimmed (unreachable from callers), mixes identity vs equality semantics | Low |
| **Session id second-resolution collision** | PARTIAL — two launches in one second share the dir: interleaved `events.jsonl`, artifact counters restart → `shot-1.png` overwritten (session_log.py:30-37) | Medium |
| WavRecorder gap-fill off-by-one (`>` not `>=`) | PARTIAL — sub-0.3 s gaps never filled; file drifts from the events timeline; negative `missing` after a stall leaves the file permanently ahead | Medium |
| `WavRecorder.close()` raising (full disk) | PARTIAL — idempotent but unguarded at the caller chain (see machine 7) | Medium |
| `log_event` catches only `OSError`; `json.dumps(default=str)` silently stringifies | PARTIAL | Low |
| Protocol parse: malformed lines → `None` (ignored), coercion `ValueError` → line dropped → turn hangs until 45 s stall; `"abort"` reason check case-sensitive | HANDLED / PARTIAL | Medium |
| Layout `propose`: no deadline — a trickling stream holds `_placing` for minutes, every further press skipped; `MessageStop` break swallows the `TurnResult`; post-move artifact logging outside the try | PARTIAL | Medium |

---

## Consolidated top risks (cross-machine ranking)

| # | Risk | Machines | Sev |
|---|---|---|---|
| 1 | **Silent-deafness triad** — audio-pump death, hook death, and unguarded `on_error` each kill input handling while the app looks alive; none auto-recover, none are health-checked | 6, 7, 8 | High ×3 |
| 2 | **Positional turn demux** — one dropped/extra `result` poisons every stacked turn for up to 45 s; no id matching, no fast desync detector | 1 | High |
| 3 | **Dispatcher listener ordering** — one raising UI callback between `_live.add` and `create_task` wedges the request machine forever (`busy` stuck) | 2 | High |
| 4 | **Unguarded producer-side writes** — worker `_write_turn`/`interrupt` and deepgram `on_error` let consumer/transport errors escape as card failures or dead streams instead of requeues | 1, 6 | High |
| 5 | **Cross-process hotkey contract** — post-start drop window, fallback-combo mismatch, close-button resurrection race; no handshake between app registration and supervisor sending | 8, 9 | High |
| 6 | **Dismiss→send leak** — dismissed questions still reach the CLI (cost + permanent conversation pollution) | 2 | High |
| 7 | **Deepgram in-stream `Error` ignored** — quota/revocation retries forever with misleading UI errors | 6 | High |
| 8 | **Recovery-by-next-event** — StateKeeper `wait_ready`, director flush-failure timer, QuestionGate expiry all assume more speech; quiet meetings freeze state | 4, 5, 10 | Medium |
| 9 | **UI compositional edges** — drag/fit yank, compact blank-out on empty revision, stale "streaming" label, skewed diff baseline | 12 | High (usability) |
| 10 | **Process hygiene** — console Ctrl+C orphans claude.exe, `--demo` can hang forever, supervisor crash-restart is unbounded | 9, 13 | High |

## Systemic patterns in the gaps

1. **Asymmetric exception containment.** The codebase's own rule — "a consumer bug must not
   look like a network drop / kill the producer" — is applied unevenly: `_emit` wraps
   `on_final`/`on_partial` but not `on_error`; the dispatcher wraps `on_skip` but not
   `card_added/updated/removed`; listening wraps `capture.stop` but not `rec.close`;
   `JevGate.warm` catches only `httpx.HTTPError`. Each agent independently found the same
   class of hole in a different place.
2. **Silent degradation.** Hook death, pump death, screen-loop failure, breaker-open
   windows, memo freezes, and STT fatal exits all log-and-continue with no user-visible
   signal — the app keeps "working" while quietly deaf or blind. No machine publishes a
   heartbeat/health notion; only the audio `_watch` approximates one.
3. **Recovery-by-next-event.** Several liveness paths (state keeper not-ready, director
   flush failure, QuestionGate expiry) rely on the next utterance to restart them. Fine in
   a lively meeting; broken in a quiet one. Time-based re-arming is the recurring missing
   half.
4. **Cross-process contract drift.** Supervisor↔app hotkey ownership has three gaps and
   zero tests spanning the two processes; it is the least-covered and hardest-to-test seam.
5. **Compositional UI blind spots.** Each UI machine is well-tested in isolation, but the
   dispatcher↔overlay contract has untested corners (empty revisions, mid-drag fit,
   code-only revisions) that only appear under streaming load.

## Overall verdict

The **core answer pipeline** (worker → dispatcher → director → gate) is exceptionally well
reasoned: ~60% of all analyzed branches are fully handled with tests pinning the trap
cases, and most of the remainder are conscious, documented tradeoffs (positional demux,
restart-kills-in-flight, confirming threshold). The **outer layers** — audio health,
process supervision, UI composition, and the supervisor boundary — hold nearly all of the
genuinely unhandled branches, and they cluster in one shape: *failures that take the app
down silently* (deafness, blindness, orphaned processes) rather than loudly.

Highest-value fixes, in order: wrap `on_error` and the two stdin writes; guard the
dispatcher listener calls and move `create_task` before the first `card_updated`; re-arm
timers on the three recovery-by-next-event paths; add a health bit for pump/hook liveness;
bound the supervisor restart loop and treat `SetInformationJobObject` failure as fatal.
