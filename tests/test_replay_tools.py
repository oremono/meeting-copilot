"""The replay tools feed the accuracy score, so a wrong memo swap would silently change what gets graded."""

import asyncio
import json

import pytest

from scripts.replay_cards import last_prompts, memo_at, swap_state, turn
from scripts.replay_memo import load_window, resume_from

PROMPT = "State:\nseed: a bad guess\nopen: a guess\n\nConversation, last 1 turns:\nI: Right?\n\nQuestion: Right?"


def test_swap_state_replaces_only_the_state_block():
    out = swap_state(PROMPT, {"stage": "coding", "seed": "batch limits"})
    assert out.startswith("State:\nstage: coding\nseed: batch limits\n\nConversation, last 1 turns:")
    assert "a bad guess" not in out and out.endswith("Question: Right?")


def test_swap_state_keeps_a_prompt_when_there_is_no_memo_or_no_state_block():
    assert swap_state(PROMPT, None) == PROMPT
    assert swap_state("Question: hi", {"stage": "coding"}) == "Question: hi"


def test_memo_at_takes_the_newest_memo_that_had_landed():
    memos = [{"ts": "2026-11-06T17:30:00.000", "memo": {"seed": "a"}},
             {"ts": "2026-11-06T17:31:00.000", "memo": {"seed": "b"}}]
    assert memo_at(memos, "2026-11-06T17:29:59.000") is None
    assert memo_at(memos, "2026-11-06T17:30:30.000") == {"seed": "a"}
    assert memo_at(memos, "2026-11-06T17:31:00.000") == {"seed": "b"}


class _Stream:
    def __init__(self, lines):
        self._lines = [json.dumps(line).encode("utf-8") + b"\n" for line in lines]

    async def readline(self):
        return self._lines.pop(0) if self._lines else b""


class _Stdin:
    def write(self, data):
        pass

    async def drain(self):
        pass


class _Proc:
    def __init__(self, lines):
        self.stdin, self.stdout = _Stdin(), _Stream(lines)


def test_turn_stops_the_run_when_the_cli_has_lost_its_sign_in():
    failed = {"type": "result", "is_error": True, "total_cost_usd": 0,
              "result": "Failed to authenticate: OAuth session expired and could not be refreshed"}
    with pytest.raises(SystemExit, match="sign-in failed"):
        asyncio.run(turn(_Proc([failed]), "hello"))


def test_turn_keeps_other_errors_as_a_row():
    failed = {"type": "result", "is_error": True, "total_cost_usd": 0, "result": "overloaded"}
    assert asyncio.run(turn(_Proc([failed]), "hello"))["text"] == "ERROR: overloaded"


def _session(tmp_path, rows):
    (tmp_path / "events.jsonl").write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    return tmp_path


def test_last_prompts_swaps_the_memo_in_force_at_the_last_ask(tmp_path):
    session = _session(tmp_path, [
        {"kind": "ask", "card": 1, "ts": "2026-11-06T17:00:00.000", "prompt": "State:\nseed: first\n\nConversation:\nI: x"},
        {"kind": "ask", "card": 1, "ts": "2026-11-06T17:02:00.000", "prompt": PROMPT}])
    memos = [{"ts": "2026-11-06T17:01:00.000", "memo": {"seed": "rebuilt"}}]
    assert "seed: rebuilt" in last_prompts(session, [1], memos)[1]
    assert last_prompts(session, [1])[1] == PROMPT


def test_resume_skips_rows_up_to_the_last_memo_written():
    rows = [{"ts": "2026-11-06T17:30:00.000"}, {"ts": "2026-11-06T17:31:00.000"}, {"ts": "2026-11-06T17:32:00.000"}]
    assert resume_from(rows, [{"ts": "2026-11-06T17:31:00.000"}]) == rows[2:]
    assert resume_from(rows, []) == rows


def test_load_window_starts_from_earlier_facts_and_stops_at_until(tmp_path):
    session = _session(tmp_path, [
        {"kind": "state", "ts": "2026-11-06T17:24:59.000", "memo": {"facts": ["old fact"]}, "events": ["I: a"]},
        {"kind": "state", "ts": "2026-11-06T17:25:00.000", "memo": {"facts": ["newer"]}, "events": ["I: b"]},
        {"kind": "heard", "ts": "2026-11-06T17:26:00.000", "text": "ignored"},
        {"kind": "phase_change", "ts": "2026-11-06T17:27:00.000"},
        {"kind": "state", "ts": "2026-11-06T17:55:00.000", "memo": {"facts": []}, "events": ["I: c"]}])
    facts, rows = load_window(session, "17:25", "17:55")
    assert facts == ["old fact"]
    assert [r["kind"] for r in rows] == ["state", "phase_change"]
