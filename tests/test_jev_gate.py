import asyncio

import pytest
from PIL import Image

from copilot.director import Director
from copilot.jev_gate import Verdict, decide, parse, questions
from copilot.screen_context import ScreenSnapshot
from copilot.transcript import Transcript
from test_dispatcher import settle, setup


def v(type_="new_question", type_p=0.95, complete=0.95, parent=None, parent_p=0.9, screen=0.1,
      mode="call", kind="concept", probs=None, phase="none", phase_p=0.0) -> Verdict:
    return Verdict(type_, type_p, complete, parent, parent_p, screen, mode, kind, 0.05, 1200, 0.3,
                   tuple((probs or {type_: type_p}).items()), phase, phase_p)


# decide(): verdict -> action

def test_decide_maps_verdicts_to_actions():
    assert decide(None, None) == ("fallback", None)
    assert decide(v("incomplete"), None) == ("hold", None)
    assert decide(v(type_p=0.5, complete=0.2), None) == ("hold", None)
    assert decide(v(complete=0.2), None) == ("new", None)  # a clear question cut a word early: answer it
    assert decide(v("small_talk"), None) == ("ignore", None)
    assert decide(v("instruction", parent=2), None) == ("ignore", None)
    assert decide(v(type_p=0.45), None) == ("fallback", None)
    # question mass: no single label is sure, but together they say "a question"
    assert decide(v("followup", 0.45, probs={"followup": 0.45, "new_question": 0.3, "small_talk": 0.25}),
                  None) == ("new", None)
    assert decide(v("small_talk", 0.52, probs={"small_talk": 0.52, "instruction": 0.3, "followup": 0.18}),
                  None) == ("ignore", None)
    assert decide(v("continues_inflight"), 3) == ("combine", 3)
    assert decide(v("followup", parent=3), 3) == ("combine", 3)        # its parent is still streaming
    assert decide(v("followup", parent=1), 3) == ("followup", 1)
    assert decide(v("about_screen_code", parent=2), None) == ("followup", 2)
    assert decide(v("followup", parent=1, parent_p=0.4), None) == ("new", None)
    assert decide(v("new_question"), 3) == ("new", None)


def test_parse_and_questions():
    data = {"answers": {
        "type": {"type": "choice", "choice": "followup", "probabilities": {"followup": 0.91}},
        "complete": {"type": "noul", "noul": 0.88},
        "parent": {"type": "choice", "choice": "card_7", "probabilities": {"card_7": 1.0, "none": 0.0}},
        "needs_screen": {"type": "noul", "noul": 0.09},
        "screen_mode": {"type": "choice", "choice": "call", "probabilities": {"call": 1.0}},
        "kind": {"type": "choice", "choice": "system_design", "probabilities": {"system_design": 1.0}},
        "multi": {"type": "noul", "noul": 0.08}},
        "usage": {"input_tokens": 1284, "output_tokens": 60}}
    verdict = parse(data, 0.31)
    assert (verdict.type, verdict.parent, verdict.input_tokens, verdict.mode) == ("followup", 7, 1284, "call")
    assert (verdict.phase, verdict.phase_p) == ("none", 0.0)  # a reply without the phase answer
    q = questions([{"id": 7, "title": "Rate limiter", "question": "Design a rate limiter"}])
    assert set(q["parent"]["criteria"]) == {"none", "card_7"}
    assert len(q) == 9 and set(q["phase_change"]["criteria"]) == {"none", "new_round", "qa"}
    assert set(q["confirming"]["criteria"]) == {"true", "false"}
    data["answers"]["phase_change"] = {"type": "choice", "choice": "qa", "probabilities": {
        "none": 0.1, "new_round": 0.05, "qa": 0.85}}
    verdict = parse(data, 0.31)
    assert verdict.phase == "qa" and verdict.phase_p == pytest.approx(0.9)


def test_backchannels_do_not_make_cards_in_the_fallback_band():              # retro fix 4
    band = dict(type_p=0.5)  # question mass 0.5: between no_question and question
    for text in ("Okay.", "Yes.", "Yeah, right.", "Got it", "Mm-hmm."):
        assert decide(v(**band), None, text=text) == ("ignore", None), text
    # a question mark, a cue word, more than three words, or a confident verdict still count
    assert decide(v(**band), None, text="Okay?") == ("fallback", None)
    assert decide(v(**band), None, text="Why Redis") == ("fallback", None)
    assert decide(v(**band), None, text="Okay, so what is it") == ("fallback", None)
    assert decide(v(type_p=0.85), None, text="Okay.") == ("new", None)
    assert decide(v(**band), None) == ("fallback", None)                      # no text: unchanged
    assert decide(v("incomplete", 0.9, probs={"incomplete": 0.9, "new_question": 0.1}), None,
                  text="Tell me about") == ("hold", None)                       # a stub still holds


def test_transcript_window_and_relative_times():
    now = [100.0]
    t = Transcript(window_seconds=90, clock=lambda: now[0])
    t.add("speaker", "old")
    now[0] = 150.0
    first = t.add("user", "I'd use Redis.")
    now[0] = 195.0
    latest = t.add("speaker", "What if Redis goes down?")
    assert [r["text"] for r in t.recent(exclude=latest)] == ["I'd use Redis."]  # "old" fell out of 90 s
    assert t.recent()[0]["t"] == -45.0
    assert t.seconds_since_last("speaker", latest) is None
    assert first.speaker == "user"


# Director with a scripted gate

class FakeGate:
    def __init__(self, *verdicts):
        self.verdicts = list(verdicts)
        self.packets = []

    async def evaluate(self, state):
        self.packets.append(state)
        return self.verdicts.pop(0)


class FakeScreen:
    def __init__(self):
        self.snapshot = ScreenSnapshot("chrome.exe", "Palindrome - CoderPad", "def is_palindrome(s):",
                                       Image.new("RGB", (40, 20), "white"), 0.0)


def director(*verdicts, screen=None, **kw):
    d, a, b, clock = setup()
    gate = FakeGate(*verdicts)
    return Director(d, gate, Transcript(clock=clock), screen=screen, clock=clock, **kw), d, a, b, clock, gate


def run(coro):
    asyncio.run(coro())


def test_ignore_and_hold_then_join():
    async def body():
        dr, d, a, b, clock, gate = director(v("small_talk"), v("incomplete"), v("new_question"))
        await dr.speaker_said("Can you hear me okay?")
        await dr.speaker_said("So, um, let's say you have")
        clock.now += 1.5
        await dr.speaker_said("a stream of events and you need the top ten.")
        await settle()
        assert len(d.cards) == 1
        assert d.cards[0].question == "So, um, let's say you have a stream of events and you need the top ten."
        assert [x.action for x in dr.decisions] == ["ignore", "hold", "new"]
        assert gate.packets[2]["transcript"]["latest"].startswith("So, um")
    run(body)


def test_held_fragment_flushes_when_user_speaks():
    async def body():
        unclear = v("new_question", 0.38, complete=0.3,
                    probs={"incomplete": 0.57, "new_question": 0.38, "small_talk": 0.05})
        dr, d, a, b, clock, gate = director(unclear, v("incomplete", 0.9, probs={"incomplete": 0.9,
                                                                                  "small_talk": 0.1}))
        await dr.speaker_said("How would you describe the pace you work at, and")
        await dr.user_spoke("I'd say I work fast.")  # speaker's turn is over: don't sit on it
        await settle()
        assert [x.action for x in dr.decisions] == ["hold", "flush:fallback"] and len(d.cards) == 1
        await dr.speaker_said("So, um")
        clock.now += 5
        await dr.flush_held()                        # a filler nobody finished is dropped
        assert dr.decisions[-1].action == "flush:ignore" and len(d.cards) == 1
    run(body)


def test_followup_is_threaded_with_parent_inline_even_if_model_says_new():
    async def body():
        dr, d, a, b, clock, gate = director(v("new_question"), v("followup", parent=None))
        await dr.speaker_said("How would you design a rate limiter?")
        await settle()
        a.answer("@@NEW Rate limiter\nToken bucket in Redis.")
        await settle()
        parent = d.cards[0]
        gate.verdicts[0] = v("followup", parent=parent.id)
        dr.user_said("I'd keep the buckets in Redis.")
        clock.now += 20
        await dr.speaker_said("What happens if Redis goes down?")
        await settle()
        packet = gate.packets[1]
        assert packet["cards"][0]["id"] == parent.id and packet["inflight"] is None
        assert any(r["speaker"] == "user" for r in packet["transcript"]["recent"])
        worker = b if b.sent else a
        assert f"Previous question (#{parent.id})" in worker.sent[-1][0]
        worker.answer("@@NEW Redis outage\nFail open with a local fallback.")  # model disagrees; gate wins
        await settle()
        assert d.cards == [parent] and parent.sections[-1].followup
    run(body)


def test_continuation_while_streaming_combines():
    async def body():
        dr, d, a, b, clock, gate = director(v("new_question"), v("continues_inflight"))
        await dr.speaker_said("How would you design a rate limiter?")
        await settle()
        a.say("@@NEW Rate limiter\nToken")
        await settle()
        clock.now += 2
        await dr.speaker_said("And across multiple servers?")
        await settle()
        assert len(d.cards) == 1 and a.sent[-1][1] == "now"
        assert gate.packets[1]["inflight"]["card_id"] == d.cards[0].id
    run(body)


def test_screen_attached_when_needed():
    async def body():
        dr, d, a, b, clock, gate = director(v("about_screen_code", screen=0.88, mode="coding",
                                              kind="explain_screen_code"), screen=FakeScreen())
        await dr.speaker_said("Why did you put a dictionary there?")
        await settle()
        assert dr.decisions[0].screen_attached
        assert gate.packets[0]["screen"]["title"] == "Palindrome - CoderPad"
    run(body)


def test_routed_new_overrides_model_cont():
    async def body():
        dr, d, a, b, clock, gate = director(v("new_question"), v("new_question"))
        await dr.speaker_said("How would you design a rate limiter?")
        await settle()
        a.answer("@@NEW Rate limiter\nToken bucket.")
        await settle()
        clock.now += 30
        await dr.speaker_said("Tell me about a time you disagreed with your manager.")
        await settle()
        worker = b if b.sent else a
        worker.answer(f"@@CONT #{d.cards[0].id} Disagreement\nA story.")
        await settle()
        assert len(d.cards) == 2 and d.cards[1].title == "Disagreement"
    run(body)


def test_gate_failure_falls_back_to_heuristics():
    async def body():
        dr, d, a, b, clock, gate = director(None)
        await dr.speaker_said("Explain the CAP theorem.")
        await settle()
        assert dr.decisions[0].action == "fallback" and len(d.cards) == 1
    run(body)


def phase_director(*verdicts, round_=None):
    """A Director with a real StateKeeper (no worker) and a recycle counter, past one answered question."""
    from copilot.state_keeper import StateKeeper
    recycled = []
    dr, d, a, b, clock, gate = director(*verdicts, recycle=lambda: recycled.append(1),
                                        meeting={"round": round_} if round_ else None)
    keeper = StateKeeper(worker=None, transcript=dr.transcript)
    keeper._kick = lambda force_screen=False: None
    dr.state = keeper
    return dr, d, a, b, clock, gate, keeper, recycled


def test_phase_change_resets_context_before_the_line_is_acted_on():        # retro fix 1
    async def body():
        dr, d, a, b, clock, gate, keeper, recycled = phase_director(
            v("new_question"), v("followup", parent=1, phase="new_round", phase_p=0.9), v("new_question"))
        await dr.speaker_said("How would you design an e-commerce cart?")
        keeper.heard("speaker", "How would you design an e-commerce cart?")
        await settle()
        a.answer("@@NEW Cart design\nSay: Redis for the cart.")
        await settle()
        keeper.memo = {"stage": "system_design", "problem": "cart", "facts": ["Node.js"]}
        old_card = d.cards[0]
        gate.verdicts[0] = v("followup", parent=old_card.id, phase="new_round", phase_p=0.9)
        clock.now += 40
        line = "Okay, new round: here is a production issue, users cannot upload an Excel file."
        keeper.heard("speaker", line)
        await dr.speaker_said(line)
        await settle()
        # the old card is gone and the line became a fresh card, not a follow-up merged into the old one
        assert old_card not in d.cards and [c.question for c in d.cards] == [line]
        assert dr.meeting["round"] == "new_round" and recycled == [1]
        assert keeper.memo["stage"] == "other" and keeper.memo["facts"] == ["Node.js"]
        assert "cart" not in keeper.context() and keeper.turns == [["I", line]]
        assert [r["text"] for r in dr.transcript.recent()] == [line]
        # the next gate packet carries no old cards and the new round label
        await dr.speaker_said("What have you checked so far?")
        packet = gate.packets[-1]
        assert [c["id"] for c in packet["cards"]] != [old_card.id] and packet["meeting"]["round"] == "new_round"
        assert [r["text"] for r in packet["transcript"]["recent"]] == [line]
    run(body)


def test_phase_change_below_threshold_or_too_soon_changes_nothing():
    async def body():
        dr, d, a, b, clock, gate, keeper, recycled = phase_director(
            v("new_question", phase="new_round", phase_p=0.45), v("new_question", phase="new_round", phase_p=0.9),
            v("new_question", phase="new_round", phase_p=0.95))
        await dr.speaker_said("Why did you choose Redis for the cart?")
        await settle()
        assert dr.meeting == {} and len(d.cards) == 1 and recycled == []     # 0.45 < 0.5
        clock.now += 40
        await dr.speaker_said("Now let's move to the next round.")
        await settle()
        assert dr.meeting["round"] == "new_round" and recycled == [1]
        clock.now += 10
        await dr.speaker_said("In this round we do debugging.")            # the same announcement continuing
        await settle()
        assert recycled == [1]
    run(body)


def test_first_line_of_the_meeting_does_not_restart_the_workers():
    async def body():
        dr, d, a, b, clock, gate, keeper, recycled = phase_director(
            v("instruction", phase="new_round", phase_p=0.9))
        await dr.speaker_said("Hi, let's start with a coding round.")
        assert dr.meeting["round"] == "new_round" and recycled == []         # nothing old to forget
    run(body)


def test_qa_phase_ignores_everything_but_a_clear_question():              # retro fix 1, closing storm
    async def body():
        dr, d, a, b, clock, gate, keeper, recycled = phase_director(
            v("small_talk", phase="qa", phase_p=0.9), v("new_question", 0.85), v("new_question", 0.95))
        await dr.speaker_said("Do you have any questions for us?")
        assert dr.meeting["round"] == "qa"
        await dr.speaker_said("Great, thanks for asking that.")             # mass 0.85 < 0.9
        await settle()
        assert d.cards == [] and dr.decisions[-1].action == "ignore"
        await dr.speaker_said("How big is the team you would join?")        # mass 0.95
        await settle()
        assert len(d.cards) == 1 and dr.decisions[-1].action == "new"
    run(body)


def test_qa_needs_a_sure_verdict_and_is_entered_once():
    async def body():
        dr, d, a, b, clock, gate, keeper, recycled = phase_director(
            v("followup", phase="qa", phase_p=0.47), v("small_talk", phase="qa", phase_p=0.97),
            v("small_talk", phase="qa", phase_p=0.99))
        await dr.speaker_said("You mean in the code review point of sight?")  # 0.47: not the Q&A yet
        await settle()
        assert dr.meeting.get("round") != "qa"
        clock.now += 40
        await dr.speaker_said("So do you have any questions?")
        await settle()
        assert dr.meeting["round"] == "qa"
        changes = len(recycled)
        clock.now += 240
        await dr.speaker_said("Thank you so much for your time. Bye.")       # already in Q&A: no second reset
        await settle()
        assert len(recycled) == changes
    run(body)


def test_manual_clear_is_a_phase_change_that_restores_the_round_flag():
    async def body():
        dr, d, a, b, clock, gate, keeper, recycled = phase_director(
            v("new_question"), v("new_question"), round_="coding")
        await dr.speaker_said("Reverse a linked list.")
        await settle()
        keeper.memo = {"stage": "coding", "problem": "reverse", "facts": ["Python"]}
        dr.meeting["round"] = "qa"
        dropped = await dr.new_phase("manual", "clear key")
        assert d.cards == [] and dropped["cards"] == 1 and dr.meeting["round"] == "coding"
        assert dr.transcript.recent() == [] and keeper.memo == {"stage": "other", "facts": ["Python"]}
        assert "Conversation" not in keeper.context() and recycled == [1]
        await dr.speaker_said("Now reverse it in groups of k.")
        await settle()
        assert gate.packets[-1]["cards"] == [] and len(d.cards) == 1
    run(body)


def test_breaker_skips_jev_after_repeated_failures():                      # pass2-verified V31
    import httpx
    from copilot.jev_gate import BREAKER_COOLDOWN, BREAKER_FAILURES, JevGate

    class Client:
        def __init__(self):
            self.posts = 0
            self.ok = False

        async def post(self, url, json=None, timeout=None):
            self.posts += 1
            if not self.ok:
                raise httpx.ConnectError("down")
            data = {"answers": {
                "type": {"choice": "new_question", "probabilities": {"new_question": 0.9}},
                "complete": {"noul": 0.9}, "parent": {"choice": "none", "probabilities": {"none": 1.0}},
                "needs_screen": {"noul": 0.1}, "screen_mode": {"choice": "call"},
                "kind": {"choice": "concept"}, "multi": {"noul": 0.0}}}
            return httpx.Response(200, json=data, request=httpx.Request("POST", url))

        async def aclose(self):
            pass

    async def body():
        now = [0.0]
        gate = JevGate("test", clock=lambda: now[0])
        await gate._client.aclose()
        gate._client = client = Client()
        for _ in range(BREAKER_FAILURES):
            assert await gate.evaluate({"cards": []}) is None
        assert client.posts == BREAKER_FAILURES
        assert await gate.evaluate({"cards": []}) is None and client.posts == BREAKER_FAILURES  # skipped
        now[0] += BREAKER_COOLDOWN + 1
        client.ok = True
        assert (await gate.evaluate({"cards": []})).type == "new_question"   # retried after the cool-down
        assert gate._in_a_row == 0 and client.posts == BREAKER_FAILURES + 1
    run(body)
