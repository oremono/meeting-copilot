# Foresight & presentation-readiness — product direction

How meeting-copilot evolves from a *reactive* answer tool into an *anticipatory*
presentation copilot: better foresight before questions land, and deeper preparation
for technical probing on video calls.

## 1. Thesis: spend the latency budget ahead of the question

Today the pipeline is: question spoken → Jev gate → worker → streamed card (~2–4 s).
Every substrate that makes this fast — warm recycled workers, the typed gate verdict
(`kind`, `multi`, `phase`, `confirming`), the rolling memo (`stage`, `seed`, `open`,
`facts`, `rephrased`), the screen watcher, the 90-second transcript window — exists
*before* the question too. Foresight is the decision to spend that idle budget
**predicting** what's coming and pre-computing answers, instead of only reacting.

Deep technical interviews are unusually predictable: a coding answer invites
complexity, edge-case, and test probes; a system-design choice invites the chain
bottleneck → scaling → consistency → tradeoff; a behavioral story invites metric and
conflict follow-ups. The interviewer is running a decision tree; the copilot can run
it in parallel.

## 2. The foresight engine

### 2.1 Next-question forecasting

After each memo update (already batched, Haiku-class, ~$7 per 45-min meeting), run a
cheap **probe forecast**: given `stage` + `open` + recent answered cards + screen
context, emit the top-3 anticipated probes, each with a 1–2-line pre-computed response
and a signature (topic keywords + expected question shape). Cache as *warmed answers*.

When a real question lands, the gate verdict + a lexical/similarity match against the
cache decides: **hit** → hydrate the card from the pre-computed answer (< 0.5 s to
first text, no Sonnet turn) and attach the already-loaded probe tree; **miss** →
today's path, unchanged. Forecasting must never block or alter the reactive path.

The payoff is double: latency drops from ~3 s to under half a second, and cost can go
*down* (a hit skips a Sonnet turn, ~$0.016 at the measured $0.29/18-turn rate) while
the user "just happens" to have the answer ready.

### 2.2 Probe trees for deep questioning

Per detected `seed`, maintain a small **attack tree**: claim → why/why-not →
complexity & edge cases → failure modes → tradeoffs → "what breaks at 10×". Depth
2–3, one-line rebuttals at the leaves, generated:
- **pre-meeting**, from JD / role / company / resume (prep mode, §3.1), and
- **in-meeting**, dynamically after each accepted card (the 3 most likely digs on
  that answer).

The overlay gains a *Likely next digs* strip under the active card — one line per
probe, expandable — so when the interviewer says "okay, but what happens when…", the
user has already read the third-order answer.

### 2.3 Weakness surfacing ("red team" pass)

After each card completes, one cheap pass: *"what does this answer NOT address that a
skeptical senior would poke?"* Append a single `Watch:` line to the card (an extension
of the existing Say/Do/Key card grammar). Batched with the memo update to control
cost. This is the smallest slice and the most immediately valuable in deep rounds.

## 3. Presentation mode for video calls

### 3.1 Pre-meeting preparation

A new `prep` flow takes JD text, role, resume, company, meeting type and produces:
- the **question attack graph** with compact model answers, seeded into the memo at
  meeting start (warm start instead of today's cold `{"stage": "other"}`), and
- an auto-generated **keyterms file** for the meeting.

The keyterms mechanism is an under-used asset: Deepgram keyterm prompting already
fixes accented/near-homophone recognition. Pre-meeting prep should write the meeting's
actual vocabulary (product names, internal services, the candidate's project terms)
into `workdir/keyterms-<date>.txt` — better transcription of exactly the words the
meeting will hinge on, before anyone speaks.

### 3.2 In-call support

- **Pacing:** the transcript already tracks both speakers. Add talk-ratio and
  monologue detection (nudge when the user's uninterrupted turn exceeds ~90 s in a
  conversational round), and stage dwell time ("clarify for 8 minutes — confirm the
  constraints out loud").
- **Screen-share awareness:** the watcher knows the foreground app and title. Detect
  presentation surfaces (slides, deck tabs) → the overlay mutes deep-answer cards
  during the user's own presentation and shows only pace/timing cues; when the share
  ends (or Q&A phrases arrive), flip into full Q&A-defense mode automatically.
- **Whisper lines:** the card grammar already enforces short `Say:` lines (< 25
  words, tuned in RULES). A whisper mode biases cards toward speakable one-liners the
  user can say verbatim on camera rather than read silently.

### 3.3 Q&A defense

When the gate detects a challenge (correction, "are you sure", "but that won't…"),
escalate: pull the matching probe-tree node and show a **depth ramp** — short answer →
technical detail → fallback alternative — in a distinct accent color ("defensive"
card). Track **pressure events** per `seed`: repeated digs on the same topic surface a
"the interviewer is probing X hard; consolidate your position" cue.

## 4. Component impact (all incremental — no new architecture)

| Component | Change |
|---|---|
| `state_keeper.py` | memo schema gains `forecast` + `probe_tree` (versioned; `parse_memo` stays tolerant); forecast runs after updates, batched, flag-gated (`--no-forecast`) |
| `director.py` | on `new/combine/followup` decisions, try the forecast cache before dispatching; pressure detection bumps a per-seed counter |
| `dispatcher.py` | accept pre-warmed card content: hydrate `Card.sections` without a worker turn (`worker=None`); reactive path untouched |
| `overlay.py` | "Likely next digs" strip (≤3 lines), `Watch:` line, defensive-card accent, pace status row |
| `jev_gate.py` | no schema change — `kind`/`phase`/`confirming` suffice; challenge detection composes existing signals |
| session log / replays | log forecasts with signatures; offline grading of predicted-vs-asked accuracy (same replay methodology as `docs/status.md`), which tunes thresholds with evidence |

## 5. Build order — each step independently shippable and measurable

1. **Watch-outs pass** on accepted cards (smallest; one batched call).
2. **Forecast strip v1** — predict-only, no pre-warm; grade hit rate on the existing
   replay corpus.
3. **Pre-warm cache + dispatcher hydration** — measure first-token latency and hit
   rate live.
4. **Pre-meeting prep** — attack graph seeding + keyterms generation; measure STT term
   accuracy and card-acceptance rate.
5. **Presentation mode** — pace cues, share detection, whisper bias.
6. **Pressure tracking + defensive cards.**

## 6. Design guardrails

- **Noise budget:** the overlay's core principle is "only the active card competes for
  a two-second glance". Forecasts inherit it: max three one-line probes, auto-muted
  while the user is presenting or monologuing.
- **Never slower:** cache miss, forecast failure, or prep absence must degrade to
  exactly today's behavior.
- **Privacy:** prep inputs (resume, JD) stay local files; only meeting audio and text
  leave the machine — already true of the Deepgram/Jev/Anthropic calls.
- **Measurability:** every step ships with an offline metric from the replay tools
  before it ships to the live overlay; "feels more prepared" becomes a number.
