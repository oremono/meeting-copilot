from copilot.cards import Section, TextBlock
from copilot.dispatcher import Dispatcher
from copilot.state_keeper import StateKeeper, memo_text, parse_memo
from copilot.transcript import Transcript
from copilot.ui.overlay import section_markdown


def test_parse_memo_takes_the_first_memo_object():
    reply = 'Here: {"stage": "coding", "problem": "two sum", "open": ["complexity?"], "extra": 1} trailing {}'
    memo = parse_memo(reply)
    assert memo["stage"] == "coding" and memo["problem"] == "two sum" and "extra" not in memo
    assert parse_memo("no json here") is None


def test_memo_text_skips_empty_fields():
    text = memo_text({"stage": "coding", "problem": "two sum", "constraints": [], "open": ["complexity?", ""],
                      "code": ""})
    assert text == "stage: coding\nproblem: two sum\nopen: complexity?"


def test_context_holds_state_conversation_and_screen_only_when_asked():
    transcript = Transcript()
    transcript.add("speaker", "How would you track the max frequency?")
    transcript.add("user", "I keep a count map.")

    class Snap:
        app, title, text = "chrome.exe", "Two Sum - LeetCode", "class Solution:"

    class Screen:
        snapshot = Snap()

    keeper = StateKeeper(worker=None, transcript=transcript, screen=Screen())
    keeper.memo = {"stage": "coding", "problem": "longest repeating replacement"}
    ctx = keeper.context()
    assert ctx.startswith("State:\nstage: coding") and "I: How would you track" in ctx and "You: I keep" in ctx
    assert "Screen text" not in ctx
    assert "Screen text (chrome.exe - Two Sum - LeetCode):\nclass Solution:" in keeper.context(with_screen=True)


def test_dispatcher_puts_context_before_the_question():
    class Listener:
        def card_added(self, c): pass
        def card_updated(self, c): pass
        def card_removed(self, c): pass

    d = Dispatcher([], Listener(), context=lambda with_screen: f"State:\nscreen={with_screen}")
    from copilot.dispatcher import Request
    from copilot.cards import Card
    req = Request(Card(question="q"), "What is the complexity?", [b"png"], 0.0)
    text = d._compose(req, inline_parent=False)
    assert text.startswith("State:\nscreen=True") and text.endswith("Question: What is the complexity?")


def test_next_move_lines_render_with_say_largest():
    md = section_markdown(Section("s", blocks=[TextBlock(
        "Say: We never decrease maxFreq.\nDo: shrink while len - maxFreq > k\n**Key:** O(n) time")]))
    assert "#### We never decrease maxFreq." in md
    assert "**Do** · shrink while len - maxFreq > k" in md and "**Key** · O(n) time" in md


def test_gate_routed_questions_tell_the_writer_not_to_skip():
    class Listener:
        def card_added(self, c): pass
        def card_updated(self, c): pass
        def card_removed(self, c): pass

    from copilot.cards import Card
    from copilot.dispatcher import Request
    d = Dispatcher([], Listener())
    routed = d._compose(Request(Card(question="q"), "Why a partition key?", [], 0.0, routed="new"), False)
    plain = d._compose(Request(Card(question="q"), "Okay, sounds good.", [], 0.0), False)
    assert "Gate: this is a question" in routed and routed.endswith("Question: Why a partition key?")
    assert "Gate:" not in plain


def test_meeting_sheet_is_a_separate_prompt_section(tmp_path):
    from copilot.llm.prompt import build_system_prompt
    facts, meeting = tmp_path / "facts.md", tmp_path / "meeting-2026-11-04-acme.md"
    facts.write_text("Seven years of React.", encoding="utf-8")
    meeting.write_text("Acme wants GCP and FastAPI.", encoding="utf-8")
    prompt = build_system_prompt(facts, meeting)
    assert "# User reference\n\nSeven years of React." in prompt
    assert "# Task reference\n\nAcme wants GCP and FastAPI." in prompt
    assert "This meeting" not in build_system_prompt(facts, None)


def test_context_sends_whole_recent_turns():
    keeper = StateKeeper(worker=None)
    keeper._kick = lambda force_screen=False: None          # no memo updates in this test
    for speaker, text in [("speaker", "So what is your approach?"), ("user", "I would use"),
                          ("user", "a sliding window."), ("speaker", "And when it shrinks?")]:
        keeper.heard(speaker, text)
    ctx = keeper.context()
    assert "last 3 turns" in ctx
    assert "You: I would use a sliding window." in ctx          # fragments merged into one turn
    for i in range(30):
        keeper.heard("speaker" if i % 2 else "user", f"line {i}")
    assert len(keeper.turns) == 10 and keeper.turns[-1][1] == "line 29"


def _stale_keeper(rephrased, first_question="Describe your approach.", new_line="Why not decrement it?"):
    keeper = StateKeeper(worker=None)
    keeper._kick = lambda force_screen=False: None
    keeper.heard("speaker", first_question)
    keeper.heard("user", "I keep a count map and a max variable.")
    keeper.memo = {"stage": "coding", "seed": "maxFreq", "rephrased": rephrased}
    keeper._memo_covers = keeper._heard_count                 # memo is current
    keeper.heard("speaker", new_line)                     # a new line the memo hasn't folded in
    assert keeper._memo_covers < keeper._heard_count
    return keeper


def test_stale_memo_keeps_a_true_rephrased():                 # D4: it used to hide the flag on 93 of 94 asks
    ctx = _stale_keeper(True).context()
    assert "rephrased: True" in ctx and "seed: maxFreq" in ctx


def test_stale_memo_with_false_rephrased_takes_the_word_match_hit():
    old, new = REASKS[0]
    ctx = _stale_keeper(False, first_question=old, new_line=new).context()
    assert "rephrased: True" in ctx and "seed: maxFreq" in ctx


def test_stale_memo_with_neither_shows_no_rephrased():
    ctx = _stale_keeper(False).context()
    assert "rephrased" not in ctx and "seed: maxFreq" in ctx  # the rest of the memo still goes


def test_wav_recorder_pads_silence_and_keeps_a_valid_header(tmp_path):
    import wave
    from copilot.session_log import RECORD_RATE, WavRecorder
    now = [0.0]
    rec = WavRecorder(tmp_path / "i.wav", RECORD_RATE, clock=lambda: now[0])
    chunk = b"\x01\x00" * (RECORD_RATE // 10)                 # 0.1 s
    now[0] = 0.1; rec.write(chunk)
    now[0] = 2.1; rec.write(chunk)                            # 1.9 s of silence was never delivered
    assert abs(rec.seconds - 2.1) < 0.02                      # file time follows wall time
    now[0] = 12.5; rec.write(chunk)                           # past PATCH_S: header rewritten mid-recording
    with wave.open(str(tmp_path / "i.wav")) as w:             # readable without close (a killed app)
        assert abs(w.getnframes() / w.getframerate() - 12.5) < 0.05
    rec.close()
    with wave.open(str(tmp_path / "i.wav")) as w:
        assert w.getframerate() == RECORD_RATE and w.getnchannels() == 1


def test_original_rate_copy_keeps_the_capture_rate(tmp_path):
    import wave
    from copilot.session_log import WavRecorder
    now = [0.0]
    rec = WavRecorder(tmp_path / "o.wav", 48_000, out_rate=48_000, clock=lambda: now[0])
    now[0] = 0.5
    rec.write(b"\x01\x00" * 24_000)                           # 0.5 s at 48 kHz, written as is
    rec.close()
    with wave.open(str(tmp_path / "o.wav")) as w:
        assert w.getframerate() == 48_000 and w.getnframes() == 24_000


def test_wav_recorder_pads_trailing_silence_on_close(tmp_path):
    import wave
    from copilot.session_log import WavRecorder
    now = [0.0]
    rec = WavRecorder(tmp_path / "t.wav", 16_000, clock=lambda: now[0])
    now[0] = 2.0                                               # nothing heard for 2 s, then stop
    rec.close()
    with wave.open(str(tmp_path / "t.wav")) as w:
        assert w.getnframes() == 32_000


# re-ask detection at compose time (pass2-verified V02)

REASKS = [
    ("How are you maintaining the maximum frequency when the window shrinks?",
     "No, I am asking, when the window shrinks, how is the max frequency maintained?"),
    ("How are you maintaining the maximum frequency when the window shrinks?",
     "Sorry, let me rephrase. When the window shrinks how do you keep max frequency correct?"),
    ("Why did you use a hash map here instead of an array?",
     "Matlab I am asking ki hash map kyun use kiya, array kyun nahi?"),
    ("Toh aap batao, maxFreq ko decrement kyun nahi kar rahe ho jab window shrink hoti hai?",
     "Matlab window shrink hone pe maxFreq decrement kyun nahi kiya?"),
    ("What is the time complexity?", "What would be the time complexity?"),
]
NOT_REASKS = [
    ("How are you maintaining the maximum frequency when the window shrinks?",
     "Okay, and what is the time complexity of maintaining the maximum frequency?"),
    ("Design a rate limiter for a public API. Assume Redis is available.", "What happens if Redis goes down?"),
    ("Can you walk me through your approach?", "Okay, can you now walk me through the code?"),
    ("What is the time complexity?", "And the space complexity?"),
    ("Why did you use a hash map here instead of an array?",
     "Toh aapne hash map use kiya, theek hai. Ab space complexity kya hogi?"),
    ("So we will do a coding problem: given a string, find the longest substring with at most k replacements "
     "using a sliding window, then we discuss time complexity.", "What is the time complexity of your sliding window?"),
    ("What is the time complexity of the brute force?", "And what is the time complexity of the optimised one?"),
    ("Tell me about a time you disagreed with your manager.", "Tell me about a time you had a conflict with a teammate."),
]


def test_lexical_reask_check():
    from copilot.state_keeper import reasks
    for old, new in REASKS:
        assert reasks([new], [old]), new
    for old, new in NOT_REASKS:
        assert not reasks([new], [old]), new


def _keeper_with(question, answer="I keep a count map and a max variable."):
    keeper = StateKeeper(worker=None)
    keeper._kick = lambda force_screen=False: None
    keeper.heard("speaker", question)
    keeper.heard("user", answer)
    keeper.memo = {"stage": "coding", "seed": "maxFreq", "rephrased": False}
    keeper._memo_covers = keeper._heard_count                 # memo current up to the answer
    return keeper


def test_stale_memo_flags_a_reask_without_waiting_for_the_memo():
    for old, new in REASKS:
        keeper = _keeper_with(old)
        keeper.heard("speaker", new)                      # memo is now stale: lexical check speaks
        assert "rephrased: True" in keeper.context(), new
    for old, new in NOT_REASKS:
        keeper = _keeper_with(old)
        keeper.heard("speaker", new)
        assert "rephrased" not in keeper.context(), new


def test_reask_split_over_finals_and_current_memo_wins():
    old, new = REASKS[1]
    keeper = _keeper_with(old)
    keeper.heard("speaker", "Sorry, let me rephrase.")
    keeper.heard("speaker", new.split(". ", 1)[1])        # the turn as a whole re-asks
    assert "rephrased: True" in keeper.context()
    keeper._memo_covers = keeper._heard_count                 # memo caught up and says it isn't a re-ask
    assert "rephrased" not in keeper.context()


def test_reask_shows_even_before_the_first_memo():
    keeper = StateKeeper(worker=None)
    keeper._kick = lambda force_screen=False: None
    keeper.heard("speaker", "What is the time complexity?")
    keeper.heard("user", "I use a hash map for counts.")
    keeper.heard("speaker", "What would be the time complexity?")
    assert keeper.context().startswith("State:\nrephrased: True")


# memo updates survive failures (pass2-verified V13)

class StateWorker:
    """Scripted state worker: each reply is memo text, an Exception (failed turn) or None (hangs)."""

    def __init__(self, *replies, ready=True):
        self.replies, self.ready = list(replies), ready
        self.sent, self.interrupts = [], 0
        self.is_free = True

    async def wait_ready(self, timeout):
        return self.ready

    async def send(self, text, priority=None):
        from copilot.llm.protocol import MessageStop, TextDelta, TurnResult
        from copilot.llm.worker import Turn
        self.sent.append(text)
        turn, reply = Turn(), self.replies.pop(0)
        if isinstance(reply, Exception):
            turn.put(TurnResult(False, "error", str(reply)))
        elif reply is not None:
            turn.put(TextDelta(reply))
            turn.put(MessageStop())
        return turn

    async def interrupt(self):
        self.interrupts += 1


MEMO = '{"stage": "coding", "problem": "longest repeating replacement"}'


def _run_keeper(monkeypatch, worker, *lines):
    import asyncio
    import copilot.state_keeper as sk
    monkeypatch.setattr(sk, "BATCH_DELAY", 0)
    monkeypatch.setattr(sk, "ASK_TIMEOUT", 0.05)
    keeper = StateKeeper(worker)

    async def body():
        for line in lines:
            keeper.heard("speaker", line)
        await keeper._task
    asyncio.run(body())
    return keeper


def test_failed_update_requeues_its_batch(monkeypatch):
    keeper = _run_keeper(monkeypatch, StateWorker(RuntimeError("rate limited"), MEMO), "How do you shrink it?")
    assert keeper.memo["stage"] == "coding" and keeper._memo_covers == 1
    assert "I: How do you shrink it?" in keeper.worker.sent[1]  # the retry still carried the line


def test_unparseable_and_hung_updates_requeue(monkeypatch):
    worker = StateWorker("sorry, no json", None, MEMO)
    keeper = _run_keeper(monkeypatch, worker, "Why not decrement maxFreq?")
    assert worker.interrupts == 1 and len(worker.sent) == 3   # hung turn timed out and was interrupted
    assert "Why not decrement maxFreq?" in worker.sent[2] and keeper._memo_covers == 1


def test_worker_not_ready_keeps_the_batch_and_claims_nothing(monkeypatch):
    keeper = _run_keeper(monkeypatch, StateWorker(ready=False), "What is the time complexity?")
    assert keeper._events == ["I: What is the time complexity?"] and keeper._memo_covers == 0


def test_requeue_is_bounded(monkeypatch):
    from copilot.state_keeper import MAX_RETRIES
    worker = StateWorker(*["junk"] * (MAX_RETRIES + 1))
    keeper = _run_keeper(monkeypatch, worker, "Line one.")
    assert len(worker.sent) == MAX_RETRIES + 1 and keeper._events == [] and keeper.memo == {}


def test_an_explicit_ask_again_counts_as_rephrased_without_overlap():
    from copilot.state_keeper import reasks
    earlier = ["How would you find the longest substring without repeating characters?"]
    for line in ("Can you explain again, how do you shrink the window when you see a repeated character?",
                 "Sorry, I didn't get that. Come again?", "Thoda phir se samjhao, how the left pointer moves."):
        assert reasks([line], earlier), line
    for line in ("And what is the time complexity of that approach?", "Can you explain how you'd test it?",
                 "Okay, explain your approach for the follow-up."):
        assert not reasks([line], earlier), line


# a new meeting phase (docs/plans/2026-11-05-retro-fixes.md, fix 1)

def test_reset_phase_drops_the_old_round_but_keeps_facts():
    transcript = Transcript()
    transcript.add("speaker", "How would you shard the orders table?")
    keeper = StateKeeper(worker=None, transcript=transcript)
    keeper._kick = lambda force_screen=False: None
    keeper.heard("speaker", "How would you shard the orders table?")
    keeper.heard("user", "By customer id.")
    keeper.memo = {"stage": "system_design", "seed": "hot shards", "problem": "shard orders",
                   "constraints": ["10M rows"], "approach": "hash by customer", "code": "x",
                   "user_said": "by customer id", "open": ["rebalancing?"],
                   "facts": ["10M orders", "Postgres"], "rephrased": True}
    keeper._screen_hash = "abc"
    dropped = keeper.reset_phase()
    transcript.clear()  # the Director clears the transcript window with it (the context falls back to it)
    ctx = keeper.context()
    assert dropped["turns"] == 2 and dropped["stage"] == "system_design"
    assert "Conversation" not in ctx and "I: How would you shard" not in ctx
    assert keeper.memo == {"stage": "other", "facts": ["10M orders", "Postgres"]}
    assert "facts: 10M orders; Postgres" in ctx and "problem" not in ctx and "approach" not in ctx
    assert keeper.turns == [] and keeper._events == [] and keeper._screen_hash == ""


def test_reset_phase_keeps_the_line_that_opened_it():
    keeper = StateKeeper(worker=None)
    keeper._kick = lambda force_screen=False: None
    keeper.heard("speaker", "Thanks. Now a debugging round.")
    keeper.heard("user", "Sure.")
    keeper.reset_phase(keep="Now let's debug a production issue.")
    assert keeper.turns == [["I", "Now let's debug a production issue."]]
    assert keeper._events == ["I: Now let's debug a production issue."]
    assert keeper._memo_covers < keeper._heard_count


def test_a_memo_update_that_started_in_the_old_phase_is_discarded(monkeypatch):
    import asyncio
    import copilot.state_keeper as sk
    monkeypatch.setattr(sk, "BATCH_DELAY", 0)

    class Slow(StateWorker):
        def __init__(self, *replies):
            super().__init__(*replies)
            self.release = asyncio.Event()
            self.started = asyncio.Event()

        async def send(self, text, priority=None):
            self.started.set()
            await self.release.wait()
            return await super().send(text, priority)

    async def body():
        worker = Slow(MEMO)
        keeper = StateKeeper(worker)
        keeper.heard("speaker", "How do you shrink the window?")
        await worker.started.wait()
        keeper.memo = {"stage": "coding", "facts": ["k = 3"]}
        keeper.reset_phase()                    # the meeting moved on while the update was running
        worker.release.set()
        await keeper._task
        assert keeper.memo == {"stage": "other", "facts": ["k = 3"]} and keeper.updates == 0
    asyncio.run(body())


def test_screen_event_says_it_is_ocr():
    class Snap:
        app, title, text = "chrome.exe", "CoderPad", "retum x"

    class Screen:
        snapshot = Snap()

    event = StateKeeper(worker=None, screen=Screen())._screen_event()
    assert event.startswith("Screen (OCR;")


def test_ocr_caveat_is_in_both_prompts():
    from copilot.llm.prompt import RULES
    from copilot.state_keeper import STATE_PROMPT
    for prompt in (STATE_PROMPT, RULES):
        assert "OCR" in prompt and "read error" in prompt
    assert "image wins" in RULES
