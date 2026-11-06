# Meeting Copilot

Windows overlay that transcribes speaker audio (WASAPI loopback), sends each
actionable question to a warm `claude -p` process, and streams a short answer into a
visible always-on-top window. It also answers from hotkey screenshots and includes
a scripted demonstration.

- Architecture: [docs/architecture.md](docs/architecture.md)
- Current work: [docs/status.md](docs/status.md)

## setup

```powershell
uv venv --python 3.12 .venv
uv pip install --python .venv -r pyproject.toml
claude auth login
.venv\Scripts\python -u spikes\cli_probe.py
```

Keys go in `.env` (copy `.env.example`); it is gitignored.

## run the bridge (milestone 2)

```powershell
.venv\Scripts\python -u -m copilot.console                # scripted mock meeting
.venv\Scripts\python -u -m copilot.console --interactive  # type questions; empty line quits
.venv\Scripts\python -m pytest -q
```

| Module | Role |
|---|---|
| `copilot/llm/worker.py` | warm `claude -p` stream-json process: prewarm, send, interrupt, restart |
| `copilot/llm/protocol.py` | stream-json message builders and event parsing |
| `copilot/llm/prompt.py` | answer rules and `@@NEW` / `@@CONT #id` protocol, plus an optional `--context-file` reference |
| `copilot/dispatcher.py` | combine, thread, queue and route questions across workers |
| `copilot/cards.py` | streaming answer parser and the card model |
| `copilot/followup.py` | cheap follow-up cue heuristic |

## run the overlay (milestone 3)

```powershell
.venv\Scripts\python -u -m copilot.main            # hotkeys only; Ctrl+Alt+S answers a screenshot
.venv\Scripts\python -u -m copilot.main --stdin    # also type questions in the console
.venv\Scripts\python -u -m copilot.main --demo     # play the scripted mock meeting
```

Both windows start click-through; Ctrl+Alt+T turns the mouse on so you can
drag them. They are tool windows, left out of screen capture: no taskbar
button, no Alt+Tab entry, absent from Teams/Meet shares.

To run without a console (so nothing on the taskbar or in the tray; it still
shows in Task Manager), start it under the kill-switch supervisor
(`copilot/supervisor.py`). Output goes to `logs\copilot.log` and
`logs\supervisor.log`.

```powershell
powershell -ExecutionPolicy Bypass -File scripts\start.ps1 --listen
```

| Hotkey | Action |
|---|---|
| Ctrl+Alt+Shift+K | kill the app and all its processes (~2 ms) / start it again with the same flags |
| Ctrl+Alt+Shift+Q | kill the app and stop the supervisor |

After a restart the windows are back in ~1.2 s and the Claude workers answer
after ~5 s (their warm-up turn).

The supervisor also maps the mouse's side buttons (`copilot/ui/mouse_map.py`,
a low-level mouse hook; `--no-mouse` turns it off). Back, Forward and wheel
click lose their default functions; left, right and plain scrolling don't.
Back and Forward fire on release, and only if nothing else happened while held.

| Mouse | Action |
|---|---|
| Back | screenshot and answer |
| Forward | dismiss the newest card |
| Wheel click | click-through on/off |
| Hold Back + scroll | page the code pane |
| Hold Forward + scroll | scroll the cards |
| Hold Back + wheel click | move the windows out of the way |
| Hold Forward + wheel click | listening on/off |
| Back + Forward together | kill / restart (works while the app is dead) |

| Hotkey | Action |
|---|---|
| Ctrl+Alt+S | screenshot the monitor under the cursor and answer it (also re-places the windows) |
| Ctrl+Alt+P | ask the layout model (Sonnet; `--layout-model`) where you won't need to read, type or click, and move both windows there; each placement is drawn to `logs\placement.png` |
| Ctrl+Alt+T | toggle click-through |
| Ctrl+Alt+X / Ctrl+Alt+C | dismiss the newest card / clear all |
| Ctrl+Alt+U / Ctrl+Alt+N | scroll cards up / down |
| Ctrl+Alt+Up/Down (or K/J) | page the code pane |
| Ctrl+Alt+PgUp/PgDn | previous / next function or `# Step` |
| Ctrl+Alt+[ / ] | previous / next code tab |
| Ctrl+Alt+= / - | code font size |
| Ctrl+Alt+D / E | diff vs full code / jump back to live end |
| Ctrl+Alt+Shift+C | copy the current code tab |
| Ctrl+Alt+R / Q | restart Claude workers / quit |
| Ctrl+Alt+L | start / stop listening to the call audio |

## session records

Every run writes `logs\sessions\<id>\` (gitignored): `events.jsonl` with every heard line, gate
call and verdict, decision, prompt, answer, latency and cost, worker and Deepgram events, hotkeys,
restarts with their cause and errors; every screenshot (`shot-N.png`) and placement drawing
(`place-N.png`); and `speaker-N.wav` / `user-N.wav` (16 kHz; `--no-record-audio` turns
them off). `spikes\replay_clips.py` replays clips of recorded or downloaded meetings through
Deepgram, the gate and a model judge.

## listen to a call (milestone 1)

```powershell
powershell -ExecutionPolicy Bypass -File scripts\set-deepgram-key.ps1   # key from clipboard into .env
.venv\Scripts\python -u -m copilot.main --listen                          # overlay, listening from the start
.venv\Scripts\python -u -m copilot.main --listen --device "Headphones"    # a specific output device
.venv\Scripts\python -u -m copilot.console --listen --speak               # self-test: SAPI speaks a mock meeting
```

Loopback captures everything the output device plays. Silence other audio,
or give the call app its own device and pass `--device`.

## Jev gate

With `TYPESAFE_API_KEY` in `.env`, every speaker final goes through
TypeSafe's Jev. It decides ignore, hold, new card, follow-up or combine, using
a context packet of the last 90 s of both speakers, the open cards, the
in-flight answer and the OCR'd screen. Your mic is captured as the user
stream (wear headphones).

| Flag | Effect |
|---|---|
| `--no-jev` | use the old heuristic gates |
| `--no-mic` | don't capture your own speech |
| `--mic "<name>"` | pick a microphone |
| `--round coding` | tell the gate which round this is |

Replay a recorded meeting through the gate and get a cost estimate:
```powershell
.venv\Scripts\python -u spikes\replay_meeting.py meeting.mp3 [meeting2.mp3::1] --report report.md
```
