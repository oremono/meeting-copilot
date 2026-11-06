import asyncio
from collections import deque

from copilot.dispatcher import Dispatcher
from copilot.llm.protocol import MessageStop, TextDelta, TurnResult, WorkerError
from copilot.llm.worker import Turn


class FakeWorker:
    """Scripted stand-in for ClaudeWorker; tests drive its turns by hand."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.generation = 1
        self.on_free = None
        self.sent: list[tuple[str, str | None]] = []
        self.interrupts = 0
        self.pending: deque[Turn] = deque()

    @property
    def is_free(self) -> bool:
        return not self.pending

    async def send(self, text, images=(), priority=None):
        if priority == "now":
            for t in self.pending:
                t.cancel_requested = True
        turn = Turn()
        self.pending.append(turn)
        self.sent.append((text, priority))
        return turn

    async def interrupt(self):
        self.interrupts += 1
        if self.pending:
            self.pending[0].cancel_requested = True

    # driving helpers: act on the head turn, like the CLI does

    def say(self, text: str) -> None:
        self.pending[0].put(TextDelta(text))

    def stop(self) -> None:
        self.pending[0].put(MessageStop())

    def result(self, ok: bool = True, reason: str = "completed", error: str = "") -> None:
        self.pending.popleft().put(TurnResult(ok, reason, error))
        if not self.pending and self.on_free:
            self.on_free(self)

    def answer(self, text: str) -> None:
        self.say(text)
        self.stop()
        self.result()


class Recorder:
    def __init__(self) -> None:
        self.removed = []
        self.updated = []

    def card_added(self, card) -> None:
        pass

    def card_updated(self, card) -> None:
        self.updated.append(card)

    def card_removed(self, card) -> None:
        self.removed.append(card)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


async def settle() -> None:
    for _ in range(10):
        await asyncio.sleep(0)


def setup(**kw):
    a, b = FakeWorker("A"), FakeWorker("B")
    clock = Clock()
    d = Dispatcher([a, b], Recorder(), clock=clock, **kw)
    return d, a, b, clock


def run(coro):
    asyncio.run(coro())


def test_unrelated_questions_use_both_workers():
    async def body():
        d, a, b, clock = setup()
        c1 = await d.ask("How would you design a rate limiter?")
        await settle()
        clock.now += 3
        c2 = await d.ask("What's the difference between TCP and UDP?")
        await settle()
        assert len(a.sent) == 1 and len(b.sent) == 1
        a.answer("@@NEW Rate limiter\nToken bucket.")
        b.answer("@@NEW TCP vs UDP\nReliable vs fast.")
        await settle()
        assert [c.state for c in d.cards] == ["done", "done"]
        assert c1.title == "Rate limiter" and c2.sections[0].plain_text() == "Reliable vs fast."
    run(body)


def test_skip_removes_card():
    async def body():
        d, a, b, clock = setup()
        card = await d.ask("Can you hear me okay?")
        await settle()
        a.answer("SKIP")
        await settle()
        assert d.cards == [] and card.state == "skipped"
    run(body)


def test_connected_question_while_streaming_is_combined():
    async def body():
        d, a, b, clock = setup()
        card = await d.ask("How would you design a rate limiter?")
        await settle()
        a.say("@@NEW Rate limiter\nUse a token bu")
        await settle()
        clock.now += 4
        same = await d.ask("And how would it work across multiple servers?")
        await settle()
        assert same is card and len(d.cards) == 1
        assert a.sent[-1][1] == "now"
        assert "rate limiter? And how would it work across multiple servers?" in a.sent[-1][0]
        assert b.sent == []
        a.result(reason="aborted_streaming")  # the CLI aborts the old turn
        a.answer("@@NEW Distributed rate limiter\nShared Redis counters.")
        await settle()
        assert card.state == "done"
        assert card.sections[0].plain_text() == "Shared Redis counters."  # old partial discarded
    run(body)


def test_pause_split_without_cue_is_merged():
    async def body():
        d, a, b, clock = setup()
        card = await d.ask("Tell me about a time you")
        await settle()
        clock.now += 1.0
        await d.ask("disagreed with your manager.")
        await settle()
        assert len(d.cards) == 1 and card.question.endswith("you disagreed with your manager.")
        assert a.sent[-1][1] == "now"
    run(body)


def test_merge_before_send_updates_queued_request():
    async def body():
        d, a, b, clock = setup()
        a.pending.append(Turn())  # both workers busy
        b.pending.append(Turn())
        card = await d.ask("Explain consistent hashing")
        clock.now += 0.5
        await d.ask("with virtual nodes.")
        assert card.state == "queued" and a.sent == [] and b.sent == []
        a.result()
        await settle()
        assert a.sent[0][0].endswith("Question: Explain consistent hashing with virtual nodes.")
    run(body)


def test_followup_after_answer_threads_into_parent_on_same_worker():
    async def body():
        d, a, b, clock = setup()
        parent = await d.ask("How would you design a rate limiter?")
        await settle()
        a.say("@@NEW Rate limiter\nToken bucket.")
        a.stop()  # answered, but A is still in its ~1.4 s tail
        await settle()
        clock.now += 12
        await d.ask("What about bursts?")
        await settle()
        assert b.sent == []  # waits for the worker holding the context
        a.result()
        await settle()
        text, priority = a.sent[-1]
        assert priority is None and "Previous question" not in text
        a.answer("@@CONT Handling bursts\nBucket capacity.")
        await settle()
        assert d.cards == [parent]
        assert [s.followup for s in parent.sections] == [False, True]
        assert parent.sections[1].plain_text() == "Bucket capacity."
        assert parent.state == "done"
    run(body)


def test_followup_falls_back_to_other_worker_with_parent_inlined():
    async def body():
        d, a, b, clock = setup(tail_wait=2.0)
        parent = await d.ask("How would you design a rate limiter?")
        await settle()
        a.say("@@NEW Rate limiter\nToken bucket.")
        a.stop()
        await settle()
        clock.now += 12
        await d.ask("What about bursts?")
        await settle()
        clock.now += 2.5  # tail_wait passed, A still busy
        d._pump()
        await settle()
        text, _ = b.sent[0]
        assert f"Previous question (#{parent.id}): How would you design a rate limiter?" in text
        assert "Token bucket." in text
        b.answer("@@CONT Bursts\nCapacity.")
        await settle()
        assert d.cards == [parent] and parent.sections[1].followup
    run(body)


def test_new_header_on_followup_user_opens_new_card():
    async def body():
        d, a, b, clock = setup()
        await d.ask("How would you design a rate limiter?")
        await settle()
        a.answer("@@NEW Rate limiter\nToken bucket.")
        await settle()
        clock.now += 12
        card = await d.ask("So what's your favourite programming language?")
        await settle()
        assert len(a.sent) == 2  # a cue routes it to the thread's worker...
        a.answer("@@NEW Favourite language\nPython.")
        await settle()
        assert len(d.cards) == 2 and card.title == "Favourite language"  # ...but the model says NEW
    run(body)


def test_several_questions_in_one_answer_become_cards():
    async def body():
        d, a, b, clock = setup()
        await d.ask("What's a mutex and what's a semaphore?")
        await settle()
        a.answer("@@NEW Mutex\nOne owner.\n@@NEW Semaphore\nN permits.")
        await settle()
        assert [c.title for c in d.cards] == ["Mutex", "Semaphore"]
        assert all(c.state == "done" for c in d.cards)
    run(body)


def test_code_goes_to_code_block():
    async def body():
        d, a, b, clock = setup()
        card = await d.ask("Reverse a linked list")
        await settle()
        a.answer("@@NEW Reverse list\nIterate.\n```python\nprev = None\nreturn prev\n```\n")
        await settle()
        code = card.sections[0].blocks[1]
        assert code.lang == "python" and code.code == "prev = None\nreturn prev\n" and code.closed
        assert code.line_count == 2
    run(body)


def test_queue_waits_for_a_free_worker():
    async def body():
        d, a, b, clock = setup()
        await d.ask("Question one about databases")
        await settle()
        clock.now += 10
        await d.ask("Question two about networking")
        await settle()
        clock.now += 10
        third = await d.ask("Question three about operating systems")
        await settle()
        assert third.state == "queued"
        b.answer("@@NEW Two\nx")
        await settle()
        assert third.state == "answering" and len(b.sent) == 2
        assert "Recent:" in b.sent[1][0]
    run(body)


def test_error_result_marks_card():
    async def body():
        d, a, b, clock = setup()
        card = await d.ask("Explain CAP theorem")
        await settle()
        a.result(ok=False, reason="error", error="Failed to authenticate")
        await settle()
        assert card.state == "error" and "authenticate" in card.error
    run(body)


def test_worker_crash_marks_card():
    async def body():
        d, a, b, clock = setup()
        card = await d.ask("Explain CAP theorem")
        await settle()
        a.pending.popleft().put(WorkerError("claude exited with code 1"))
        await settle()
        assert card.state == "error"
    run(body)


def test_dismiss_interrupts_answering_card():
    async def body():
        d, a, b, clock = setup()
        card = await d.ask("Explain CAP theorem")
        await settle()
        a.say("@@NEW CAP\nPick two")
        await settle()
        await d.dismiss(card)
        assert a.interrupts == 1 and d.cards == [] and card.state == "cancelled"
        a.say(" of three")  # late deltas are ignored
        a.stop()
        a.result(reason="aborted_streaming")
        await settle()
        assert d.cards == []
    run(body)


def test_followup_threads_onto_last_card_written():
    async def body():
        d, a, b, clock = setup()
        await d.ask("What's the difference between a process and a thread? Write a palindrome check.")
        await settle()
        a.answer("@@NEW Process vs thread\nIsolation.\n@@NEW Palindrome\nTwo pointers.")
        await settle()
        palindrome = d.cards[1]
        clock.now += 10
        await d.ask("What about doing it without allocating a new string?")
        await settle()
        a.answer("@@CONT In place\nCompare ends.")
        await settle()
        assert len(d.cards) == 2 and palindrome.sections[-1].followup
    run(body)


def test_unrelated_question_avoids_the_thread_worker():
    async def body():
        d, a, b, clock = setup()
        await d.ask("How would you design a rate limiter?")
        await settle()
        a.answer("@@NEW Rate limiter\nToken bucket.")
        await settle()
        clock.now += 10
        await d.ask("Explain the CAP theorem.")
        await settle()
        assert len(a.sent) == 1 and len(b.sent) == 1  # A stays free for rate-limiter follow-ups
    run(body)


def test_busy_right_after_ask():
    async def body():
        d, a, b, clock = setup()
        await d.ask("Explain the CAP theorem.")
        assert d.busy
        await settle()
        a.answer("@@NEW CAP\nPick two.")
        await settle()
        assert not d.busy
    run(body)


def test_cont_ref_picks_the_named_card_not_the_latest():
    async def body():
        d, a, b, clock = setup()
        await d.ask("Write a palindrome check. Explain the CAP theorem.")
        await settle()
        a.answer("@@NEW Palindrome\nReverse compare.\n@@NEW CAP theorem\nPick two.")
        await settle()
        palindrome, cap = d.cards
        clock.now += 10
        await d.ask("What about doing it without allocating a new string?")
        await settle()
        assert f"#{palindrome.id} Q: Palindrome" in a.sent[-1][0]
        a.answer(f"@@CONT #{palindrome.id} In place\nTwo pointers.")
        await settle()
        assert palindrome.sections[-1].followup and len(cap.sections) == 1
    run(body)


def test_director_links_heard_ids_to_the_card_it_made():
    import asyncio
    from copilot.director import Director
    from copilot.transcript import Transcript

    class FakeDispatcher:
        cards, inflight = [], None

        async def ask(self, text, images=()):
            from copilot.cards import Card
            card = Card(question=text)
            self.cards.append(card)
            return card

    d = Director(FakeDispatcher(), None, Transcript(), timers=False)
    decision = asyncio.run(d.speaker_said("What is a hash map?", uid="u3"))
    assert decision.utts == ("u3",) and decision.new_card == FakeDispatcher.cards[-1].id


async def answered_parent(d, a):
    parent = await d.ask("How would you design a rate limiter?")
    await settle()
    a.answer("@@NEW Rate limiter\nToken bucket.")
    await settle()
    return parent


def test_recent_and_inline_parent_describe_the_revision():  # V01
    async def body():
        d, a, b, clock = setup()
        parent = await answered_parent(d, a)
        await d.ask_routed("What about bursts?", parent=parent)
        await settle()
        a.answer("@@CONT Bursts\nBucket capacity.")
        await settle()
        await d.ask_routed("And across regions?", parent=parent)
        await settle()
        text = a.sent[-1][0]
        assert "A: Bucket capacity." in text and "Previous answer (start): Bucket capacity." in text
        assert "Token bucket." not in text
    run(body)


def test_dismissing_a_cont_parent_stops_its_revision():  # V21, V03 (dismiss any card)
    async def body():
        d, a, b, clock = setup()
        parent = await answered_parent(d, a)
        await d.ask_routed("What about bursts?", parent=parent)
        await settle()
        a.say("@@CONT Bursts\nBucket cap")
        await settle()
        assert d.cards == [parent] and parent.state == "answering"
        await d.dismiss(parent)
        assert a.interrupts == 1 and d.cards == [] and parent.state == "cancelled"
        d._listener.updated.clear()
        a.say("acity.")
        a.stop()
        a.result(reason="aborted_streaming")
        await settle()
        assert d.cards == [] and parent not in d._listener.updated and not d.busy
    run(body)


def test_dismissing_the_streaming_card_of_a_multi_answer_settles_its_sibling():  # V23
    async def body():
        d, a, b, clock = setup()
        await d.ask("What's a mutex and what's a semaphore?")
        await settle()
        a.say("@@NEW Mutex\nOne owner.\n@@NEW Semaphore\nN per")
        await settle()
        mutex, semaphore = d.cards
        await d.dismiss(semaphore)
        assert a.interrupts == 1 and d.cards == [mutex] and mutex.state == "done"
    run(body)


def test_dismissing_a_finished_card_of_a_multi_answer_keeps_the_stream():  # V23
    async def body():
        d, a, b, clock = setup()
        await d.ask("What's a mutex and what's a semaphore?")
        await settle()
        a.say("@@NEW Mutex\nOne owner.\n@@NEW Semaphore\nN per")
        await settle()
        mutex, semaphore = d.cards
        await d.dismiss(mutex)
        assert a.interrupts == 0 and d.cards == [semaphore]
        a.say("mits.")
        a.stop()
        a.result()
        await settle()
        assert semaphore.state == "done" and semaphore.sections[0].plain_text() == "N permits."
        assert mutex not in d.cards and mutex.state == "cancelled"
    run(body)


def test_skip_calls_the_skip_hook():  # V20
    async def body():
        skipped = []
        d, a, b, clock = setup(on_skip=skipped.append)
        card = await d.ask("(The user pressed the screenshot button.)", [b"png"])
        await settle()
        a.answer("SKIP")
        await settle()
        assert skipped == [card] and d.cards == []
    run(body)


def test_compose_failure_does_not_strand_the_worker():  # V25
    async def body():
        def broken(_screen):
            raise UnicodeEncodeError("utf-8", "\ud800", 0, 1, "surrogates not allowed")
        d, a, b, clock = setup(context=broken)
        card = await d.ask("Explain the CAP theorem.")
        await settle()
        assert card.state == "error" and "UnicodeEncodeError" in card.error
        assert not d.busy and not d._reserved and a.sent == []
    run(body)


def test_failed_revision_marks_its_own_card_not_the_parent():  # V30
    async def body():
        d, a, b, clock = setup()
        parent = await answered_parent(d, a)
        follow = await d.ask_routed("What about bursts?", parent=parent)
        await settle()
        a.say("@@CONT Bursts\n")
        await settle()
        a.pending.popleft().put(WorkerError("claude exited with code 1"))
        await settle()
        assert parent.state == "done" and parent.error == "" and len(parent.sections) == 1  # empty revision dropped
        assert follow in d.cards and follow.state == "error" and "exited" in follow.error
    run(body)


def test_later_revision_clears_an_old_error():  # V30
    async def body():
        d, a, b, clock = setup()
        card = await d.ask("Explain the CAP theorem.")
        await settle()
        a.say("@@NEW CAP\nPick two.")
        a.pending.popleft().put(WorkerError("claude exited with code 1"))
        await settle()
        assert card.state == "error" and card.error
        await d.ask_routed("What about partitions?", parent=card)
        await settle()
        a.answer("@@CONT Partitions\nChoose C or A.")
        await settle()
        assert card.state == "done" and card.error == ""
    run(body)


def test_empty_answer_is_not_a_blank_done_card():  # V50
    async def body():
        d, a, b, clock = setup()
        card = await d.ask("Explain the CAP theorem.")
        await settle()
        a.stop()
        a.result()
        await settle()
        assert card in d.cards and card.state == "error" and card.error == "empty answer"
    run(body)


def test_error_result_after_message_stop_keeps_card_done():  # V51
    async def body():
        d, a, b, clock = setup()
        card = await d.ask("Explain the CAP theorem.")
        await settle()
        a.say("@@NEW CAP\nPick two.")
        a.stop()
        a.result(ok=False, reason="error", error="rate limited")
        await settle()
        assert card.state == "done" and card.error == ""
    run(body)


def test_followup_inlines_parent_when_preferred_worker_restarted():  # V49 Q-a
    async def body():
        d, a, b, clock = setup()
        parent = await d.ask("How would you design a rate limiter?")
        await settle()
        a.say("@@NEW Rate limiter\nToken bucket.")
        a.stop()
        await settle()
        clock.now += 12
        await d.ask("What about bursts?")
        await settle()
        a.generation += 1  # restarted in its tail: no history now
        a.result()
        await settle()
        assert f"Previous question (#{parent.id})" in a.sent[-1][0]
    run(body)


class FailingWorker(FakeWorker):
    def __init__(self, name: str, failures: int) -> None:
        super().__init__(name)
        self.failures = failures

    async def send(self, text, images=(), priority=None):
        if self.failures:
            self.failures -= 1
            raise RuntimeError(f"worker {self.name} is not ready")
        return await super().send(text, images, priority)


def test_failed_send_pumps_the_queue():  # V49 Q-c
    async def body():
        a, b = FakeWorker("A"), FailingWorker("B", failures=1)
        a.pending.append(Turn())  # A busy
        clock = Clock()
        d = Dispatcher([a, b], Recorder(), clock=clock)
        first = await d.ask("Question one about databases")
        clock.now += 3
        second = await d.ask("Question two about networking")
        assert second.state == "queued"  # B is reserved for the first
        await settle()
        assert first.state == "error" and second.state == "answering" and len(b.sent) == 1
    run(body)


def test_combine_into_an_older_card_keeps_the_newest_request_last():  # V48 D-f
    async def body():
        d, a, b, clock = setup()
        older = await d.ask("How would you design a rate limiter?")
        await settle()
        clock.now += 3
        newer = await d.ask("What's the difference between TCP and UDP?")
        await settle()
        await d.combine_into(older, "with a sliding window")
        assert d._last.card is newer
    run(body)


def test_card_label_follows_its_newest_revision():                         # retro fix 5
    from copilot.cards import Card
    from copilot.dispatcher import Request

    async def body():
        d, a, b, clock = setup()
        card = await d.ask("Why is my SearchUsers racing?")
        await settle()
        a.say("@@NEW SearchUsers race condition\nSay: cancel the old request.")
        a.stop()
        a.result()
        await settle()
        assert card.label == "SearchUsers race condition"
        clock.now += 12
        await d.ask_routed("Now the TodoList snippet?", parent=card)
        await settle()
        worker = a if a.pending else b
        worker.say(f"@@CONT #{card.id} TodoList stale state\n")
        await settle()
        assert card.label == "SearchUsers race condition"  # the revision has no text yet: keep the last good title
        worker.say("Say: use the functional setState.")
        worker.stop()
        worker.result()
        await settle()
        assert card.label == "TodoList stale state" and card.title == "SearchUsers race condition"
        recent = d._compose(Request(Card(question="q"), "next", [], 0.0), False)
        assert "Q: TodoList stale state" in recent
    run(body)
