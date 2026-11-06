# Meeting Copilot architecture

Loopback audio and optional microphone input feed streaming Deepgram transcription.
The director routes speaker utterances through a Jev gate, with heuristic fallback.
The dispatcher schedules answer cards across warm Claude CLI workers. A separate
worker maintains a memo; a layout worker places the Qt overlay using a screenshot.

## Claude bridge

`copilot/llm/worker.py` launches `claude.exe -p` with stream-json input/output.
Workers use a temporary working directory, a replacement system prompt, no tools,
no MCP configuration, no settings sources and no session persistence. Each worker
retains its own conversation until recycling. Phase changes clear active state.

Answer inputs are the selected question, recent conversation, memo, previous cards,
and optional OCR text or images. Reference files are loaded only when explicitly
passed with `--context-file`; speech and screenshots retain their original content.

The answer protocol is `SKIP`, `@@NEW` or `@@CONT #id`, followed by short cards and
optional code. A worker that becomes unavailable before accepting a request causes
up to three requeues; a failure during an accepted turn remains an error.

## Local data and controls

`.env`, `workdir/`, `.venv/` and `logs/` are local data, excluded from version control.
`workdir/keyterms.txt` and dated keyterm files customize recognition vocabulary.
New session records include speech, model requests/responses, screenshots and audio.
`--no-record-audio` disables audio recording. The overlay is excluded from screen
capture and uses global keyboard/mouse controls; mappings are listed in README.md.

`tests/` covers routing, prompt construction, state, streaming, audio handling,
worker recycling and UI behavior using local fakes. Tests do not prove model
accuracy, live audio routing or response timing.
