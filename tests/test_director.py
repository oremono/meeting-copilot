"""Director hold chain, gating races and failure paths (pass2-verified V06, V08, V28, V54-V56, V66, V67)."""

import asyncio
import io

import pytest
from PIL import Image

import copilot.director as director_mod
from copilot.director import HOLD_CAP_SECONDS, HOLD_HARD_CAP_SECONDS, Director, png
from copilot.screen_context import ScreenSnapshot
from copilot.transcript import Transcript
from test_dispatcher import settle, setup
from test_jev_gate import FakeGate, v

# Jev unsure: question mass under the answer threshold, `complete` low -> hold; flushed -> fallback card
UNCLEAR = dict(type_="new_question", type_p=0.38, complete=0.3,
               probs={"incomplete": 0.57, "new_question": 0.38, "small_talk": 0.05})


def unclear():
    return v(**UNCLEAR)


class SlowGate(FakeGate):
    """A gate whose calls wait for `release`, so things can happen while the Director's lock is held."""

    def __init__(self, *verdicts):
        super().__init__(*verdicts)
        self.release = asyncio.Event()
        self.started = asyncio.Event()

    async def evaluate(self, state):
        self.started.set()
        await self.release.wait()
        return await super().evaluate(state)


def make(gate, **kw):
    d, a, b, clock = setup()
    return Director(d, gate, Transcript(clock=clock), clock=clock, timers=False, **kw), d, clock


def capture_log(monkeypatch):
    events = []
    monkeypatch.setattr(director_mod, "log_event", lambda kind, **f: events.append((kind, f)))
    return events


def run(coro):
    asyncio.run(coro())


def test_hold_chain_is_capped_so_a_rambler_still_gets_a_card():          # V06
    async def body():
        dr, d, clock = make(FakeGate(*[unclear() for _ in range(6)]))
        for part in ("So when you are maintaining the", "maximum difference, and the window", "moves to the",
                     "right side, how are you"):
            await dr.speaker_said(part)
            clock.now += 2.0                              # each final within HOLD_SECONDS of the last
        assert [x.action for x in dr.decisions] == ["hold"] * 4
        decision = await dr.speaker_said("maintaining it")  # 8 s after the first fragment
        await settle()
        assert decision.action == "flush:fallback" and len(d.cards) == 1
        assert d.cards[0].question.startswith("So when you are maintaining the maximum difference")
        assert dr._held is None
    run(body)


def test_hold_cap_waits_while_the_speaker_is_still_talking():          # V06, retro fix 3
    async def body():
        dr, d, clock = make(FakeGate(unclear()))
        await dr.speaker_said("So, how would you, uh, think about the")
        held_at = dr._held[0]
        clock.now += HOLD_CAP_SECONDS + 1.5
        dr.speaker_active()                           # interims still arriving at 9.5 s: past the old cap
        dr._expire_hold(held_at)
        await settle()
        assert dr._held is not None and not d.cards       # (124200: the cap cut the sentence 11 s early)
        clock.now += HOLD_HARD_CAP_SECONDS - HOLD_CAP_SECONDS
        dr.speaker_active()                           # still talking at the hard ceiling: flush anyway
        dr._expire_hold(held_at)
        await settle()
        assert dr._held is None and dr.decisions[-1].action == "flush:fallback" and len(d.cards) == 1
    run(body)


def test_hold_cap_fires_once_the_speaker_has_gone_quiet():
    async def body():
        dr, d, clock = make(FakeGate(unclear()))
        await dr.speaker_said("So, how would you, uh, think about the")
        clock.now += HOLD_CAP_SECONDS - 1
        dr.speaker_active()
        clock.now += 1.5                                  # past the soft cap, but they spoke 1.5 s ago
        assert not dr._hold_capped()
        clock.now += 2.0                                  # > HOLD_SECONDS of quiet
        assert dr._hold_capped()
    run(body)


def test_a_capped_stub_is_asked_through_the_path_that_lets_the_writer_skip():   # retro fix 3
    async def body():
        stub = v("incomplete", 0.5, complete=0.1, probs={"incomplete": 0.5, "new_question": 0.5})  # mass 0.5
        dr, d, clock = make(FakeGate(*[stub] * 12))
        asked = []
        real_routed, real_ask = d.ask_routed, d.ask

        async def routed(*a, **k):
            asked.append("routed")
            return await real_routed(*a, **k)

        async def plain(*a, **k):
            asked.append("plain")
            return await real_ask(*a, **k)
        d.ask_routed, d.ask = routed, plain
        for i in range(10):                               # 9 holds over 18 s, talking all along
            decision = await dr.speaker_said(f"part {i} of a long sentence and")
            assert decision.action == "hold"
            clock.now += 2.0
            dr.speaker_active()                       # the soft cap (8 s) waits for them to stop
        assert asked == [] and dr._held is not None
        decision = await dr.speaker_said("and the hard ceiling at 20 s")  # decides it now
        assert decision.action == "flush:fallback" and asked == ["plain"]
        # a stub that is not clearly unfinished keeps the "do not SKIP" routing
        dr2, d2, clock2 = make(FakeGate(unclear()))
        asked2 = []
        real2 = d2.ask_routed

        async def routed2(*a, **k):
            asked2.append("routed")
            return await real2(*a, **k)
        d2.ask_routed = routed2
        await dr2.speaker_said("How would you describe the pace you work at, and")
        clock2.now += 3.0
        await dr2.flush_if_stale()
        assert asked2 == ["routed"]
    run(body)


def test_user_final_during_the_gate_call_flushes_the_hold_it_produces():  # V28
    async def body():
        gate = SlowGate(unclear())
        dr, d, clock = make(gate)
        task = asyncio.ensure_future(dr.speaker_said("How would you describe the pace you work at, and"))
        await gate.started.wait()
        dr.user_said("I'd say I work fast.")         # `_held` is None while gating
        gate.release.set()
        decision = await task
        await settle()
        assert decision.action == "flush:fallback" and dr._held is None and len(d.cards) == 1
    run(body)


def test_backchannel_during_the_gate_call_still_holds():                  # V28 keeps T6b
    async def body():
        gate = SlowGate(unclear())
        dr, d, clock = make(gate)
        task = asyncio.ensure_future(dr.speaker_said("How would you describe the pace you work at, and"))
        await gate.started.wait()
        dr.user_said("Mm-hm.")
        gate.release.set()
        assert (await task).action == "hold" and dr._held is not None
    run(body)


def test_flush_aimed_at_an_old_hold_leaves_a_newer_one():                  # V56
    async def body():
        dr, d, clock = make(FakeGate(unclear(), unclear()))
        await dr.speaker_said("So, um, let's say you have")
        task = asyncio.ensure_future(dr.speaker_said("a stream of events and"))  # wins the lock
        dr.user_said("Okay, a stream of events.")    # schedules a flush of the first hold
        await task
        await settle()
        assert [x.action for x in dr.decisions] == ["hold", "hold"]
        assert dr._held[1] == "So, um, let's say you have a stream of events and" and not d.cards
    run(body)


def test_failed_flush_task_is_logged_and_keeps_the_held_text(monkeypatch):  # V54, V55
    async def body():
        events = capture_log(monkeypatch)
        dr, d, clock = make(FakeGate(unclear()))
        await dr.speaker_said("How would you describe the pace you work at, and", uid="u1")

        async def boom(*a, **k):
            raise RuntimeError("dispatcher down")
        d.ask_routed = boom
        dr.user_said("I'd say I work fast.")
        await settle()
        assert any(k == "task_error" and "dispatcher down" in f["error"] for k, f in events)
        assert dr._held[1] == "How would you describe the pace you work at, and" and dr._held_utts == ["u1"]
    run(body)


def test_failed_gate_call_keeps_the_text_for_the_next_final():            # V55
    class BrokenOnce(FakeGate):
        async def evaluate(self, state):
            if not self.packets:
                self.packets.append(state)
                raise RuntimeError("gate blew up")
            return await super().evaluate(state)

    async def body():
        dr, d, clock = make(BrokenOnce(v("new_question")))
        with pytest.raises(RuntimeError):
            await dr.speaker_said("How would you shard", uid="u1")
        decision = await dr.speaker_said("the orders table?", uid="u2")
        await settle()
        assert decision.text == "How would you shard the orders table?" and decision.utts == ("u1", "u2")
        assert decision.action == "new" and len(d.cards) == 1
    run(body)


def test_on_decision_error_does_not_lose_the_decision(monkeypatch):       # V55
    async def body():
        events = capture_log(monkeypatch)

        def bad(_):
            raise ValueError("ui")
        dr, d, clock = make(FakeGate(v("new_question")), on_decision=bad)
        decision = await dr.speaker_said("Explain the CAP theorem.")
        await settle()
        assert decision.action == "new" and len(d.cards) == 1 and dr._held is None
        assert any(k == "task_error" and f.get("where") == "on_decision" for k, f in events)
    run(body)


def test_merged_packet_does_not_repeat_the_held_fragment():               # V67
    async def body():
        gate = FakeGate(v("small_talk"), unclear(), v("new_question"))
        dr, d, clock = make(gate)
        await dr.speaker_said("Can you hear me okay?")
        clock.now += 3
        await dr.speaker_said("So, um, let's say you have")
        clock.now += 1.5
        await dr.speaker_said("a stream of events and you need the top ten.")
        t = gate.packets[2]["transcript"]
        assert t["latest"] == "So, um, let's say you have a stream of events and you need the top ten."
        assert [r["text"] for r in t["recent"]] == ["Can you hear me okay?"]
        assert t["seconds_since_previous"] == 3.0          # to the line before the chain, not inside it
    run(body)


def test_merged_decision_logs_how_many_ids_the_hold_row_already_had(monkeypatch):  # V66
    async def body():
        events = capture_log(monkeypatch)
        dr, d, clock = make(FakeGate(unclear(), v("new_question")))
        await dr.speaker_said("So, um, let's say you have", uid="u1")
        await dr.speaker_said("a stream of events, what's the top ten?", uid="u2")
        rows = [f for k, f in events if k == "decision"]
        assert [(r["action"], r["utts"], r["carried"]) for r in rows] == [("hold", ["u1"], 0),
                                                                          ("new", ["u1", "u2"], 1)]
    run(body)


def test_speaker_line_waiting_on_the_lock_keeps_its_arrival_time():   # V66 (timestamps)
    async def body():
        gate = SlowGate(v("new_question"), v("followup", parent=None))
        dr, d, clock = make(gate)
        first = asyncio.ensure_future(dr.speaker_said("How would you design a rate limiter?"))
        await gate.started.wait()                          # the lock is held by the first gate call
        clock.now += 1
        second = asyncio.ensure_future(dr.speaker_said("And across regions?"))
        await settle()                                     # queued on the lock, stamped on arrival
        clock.now += 1
        dr.user_said("I'd start with a token bucket.")
        clock.now += 1
        gate.release.set()
        await first
        await second
        order = [(r["speaker"], r["text"]) for r in dr.transcript.recent()]
        assert order == [("speaker", "How would you design a rate limiter?"),
                         ("speaker", "And across regions?"),
                         ("user", "I'd start with a token bucket.")]
    run(body)


def test_png_scales_down_without_touching_the_snapshot():                  # V08
    img = Image.new("RGB", (3000, 1000), "white")
    out = Image.open(io.BytesIO(png(img)))
    assert max(out.size) == 1568 and img.size == (3000, 1000)
    assert Image.open(io.BytesIO(png(Image.new("RGB", (800, 600))))).size == (800, 600)


@pytest.mark.parametrize("age, result, grabs, size", [
    (3.0, ("chrome.exe", Image.new("RGB", (50, 20))), 1, (50, 20)),   # same app: the fresh frame replaces it
    (3.0, ("Code.exe", Image.new("RGB", (50, 20))), 1, (40, 20)),     # focus moved: keep the snapshot's frame
    (3.0, ("chrome.exe", None), 1, (40, 20)),                         # nothing grabbed
    (3.0, ("", None), 1, (40, 20)),                                   # foreground unavailable
    (3.0, OSError("grab failed"), 1, (40, 20)),                       # capture raised
    (0.0, ("chrome.exe", Image.new("RGB", (50, 20))), 0, (40, 20)),   # snapshot fresh enough: no grab
])
def test_stale_snapshot_gets_a_fresh_frame_for_a_screen_question(monkeypatch, age, result, grabs, size):  # V08
    events = capture_log(monkeypatch)

    class Screen:
        def __init__(self, at):
            self.snapshot = ScreenSnapshot("chrome.exe", "CoderPad", "def f():", Image.new("RGB", (40, 20)), at)
            self.grabs = 0

        async def fresh_image(self):
            self.grabs += 1
            if isinstance(result, Exception):
                raise result
            return result

    async def body():
        verdict = v("about_screen_code", screen=0.9, mode="coding", kind="explain_screen_code")
        d, a, b, clock = setup()
        sent = []
        for worker in (a, b):
            def send(text, images=(), priority=None, _send=worker.send):
                sent.append(images)
                return _send(text, images, priority)
            worker.send = send
        screen = Screen(clock.now - age)
        dr = Director(d, FakeGate(verdict), Transcript(clock=clock), screen=screen, clock=clock, timers=False)
        decision = await dr.speaker_said("Why did you put a dictionary there?")
        await settle()
        assert decision.screen_attached and screen.grabs == grabs
        [images] = sent
        assert [Image.open(io.BytesIO(img)).size for img in images] == [size]
        assert [k for k, _ in events if k == "screen_error"] == (["screen_error"] if isinstance(result, Exception)
                                                                  else [])
    run(body)
