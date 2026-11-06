"""Model defaults, card lengths, worker recycling, references and recognition vocabulary."""

import asyncio
import inspect

import pytest

import copilot.dispatcher as dispatcher_mod
import copilot.main as main_mod
from copilot.cards import card_words
from copilot.dispatcher import MAX_SEND_REQUEUES, Dispatcher
from copilot.llm.prompt import RULES, build_system_prompt
from copilot.llm.worker import ClaudeWorker, WorkerNotReady
from test_dispatcher import FakeWorker, Recorder, settle, setup
from test_worker import STOP, cli, delta, result, until  # noqa: F401  (cli is a fixture)


def capture_log(monkeypatch, module=dispatcher_mod) -> list[tuple[str, dict]]:
    rows: list[tuple[str, dict]] = []
    monkeypatch.setattr(module, "log_event", lambda kind, **kw: rows.append((kind, kw)))
    return rows


# step 1: model defaults

def test_parser_defaults_pin_explicit_model_ids():
    args = main_mod.build_parser().parse_args([])
    assert (args.model, args.state_model, args.layout_model) == (
        "claude-sonnet-5-5", "claude-haiku-5-5", "claude-sonnet-5-5")


def test_no_alias_is_left_as_a_default_a_real_run_hits():
    default = inspect.signature(ClaudeWorker).parameters["model"].default
    assert default == "claude-sonnet-5-5"
    args = main_mod.build_parser().parse_args(["--listen", "--workers", "3"])
    assert not {args.model, args.state_model, args.layout_model} & {"haiku", "sonnet", "opus"}


# step 2: accuracy rules and the word count

def test_accuracy_rules_are_in_the_built_system_prompt(tmp_path):
    prompt = build_system_prompt(None, None)
    block = prompt[prompt.index("Accuracy rules."):]
    assert block.startswith("Accuracy rules. These beat every other rule:\n")
    for line in (
            '- The other speaker is probing. "Will that scale?", "is that really the best?", a re-ask or a hint means your',
            '- A question offering options ("X or Y?") after the user said X usually points to Y. Decide from mechanism.',
            "- Don't open Say with agreement (Right, Yes, Agreed, Exactly, Correct, You're right). Open with the substance.",
            "- Claim an index helps only if you can name the range it seeks. A negation (not equal, not in) matches nearly every",
            "- Never invent numbers (ms, MB, thresholds). Never write a complexity you can't derive.",
            "- Don't retract what the other speaker just accepted unless it's wrong. When they restate your approach and ask",
            "- Every write filter keeps the tenant scope from the code.",
            "- State's seed, approach and open are a note-taker's guesses. When they disagree with the "
            "Conversation, the Conversation wins.",
            "- Cite a limit only when this case can reach it: work out the size first.",
            "- Say, Do, Key and code give one plan and agree on every operator and name. Decide first; "
            "never correct one line in another.",
            "- The first line is always the @@ header, unless the whole reply is SKIP.",
            "- Say is at most 20 words and the whole card under 60 words, not counting code. Count before you write."):
        assert line in block, line
    assert "at most 25 words" not in prompt                           # the Say limit is stated twice, keep them equal
    assert len(block.strip().splitlines()) == 20                      # the header, fourteen rules, five wrapped lines
    facts = tmp_path / "facts.md"
    facts.write_text("User fact.", encoding="utf-8")
    assert build_system_prompt(facts, None).index("Accuracy rules.") < build_system_prompt(facts, None).index("User fact.")
    assert RULES.rstrip().endswith("Count before you write.")


def test_card_words_skips_headers_and_fenced_code():
    raw = ("@@NEW Sliding window\n"
           "Say: I keep a count map.\n"
           "Key: O(n) time\n"
           "```python\n"
           "def f(a, b, c):\n"
           "    return a\n"
           "```\n"
           "@@CONT #3 Fix\n"
           "Do: decrement the count.\n")
    assert card_words(raw) == 6 + 3 + 4
    assert card_words("SKIP") == 1 and card_words("") == 0
    assert card_words("Say: open fence\n```js\nlots of code words here") == 3   # an unclosed fence runs to the end


def test_answer_row_carries_the_word_count(monkeypatch):
    rows = capture_log(monkeypatch)

    async def body():
        d, a, b, clock = setup()
        await d.ask("How would you shard it?")
        await settle()
        a.answer("@@NEW Sharding\nSay: Shard by tenant id.\n```sql\nSELECT 1;\n```\nKey: no cross-shard joins.")
        await settle()
    asyncio.run(body())
    (answer,) = [kw for kind, kw in rows if kind == "answer"]
    assert answer["words"] == 5 + 4


# step 6: a refused send goes back in the queue

class RefusingWorker(FakeWorker):
    def __init__(self, name, error):
        super().__init__(name)
        self.error = error

    async def send(self, text, images=(), priority=None):
        raise self.error


def test_only_worker_not_ready_is_requeued(monkeypatch):
    rows = capture_log(monkeypatch)

    async def body():
        a, b = RefusingWorker("A", RuntimeError("broken pipe")), FakeWorker("B")
        d = Dispatcher([a, b], Recorder())
        card = await d.ask("How would you shard it?")
        await settle()
        assert card.state == "error" and "broken pipe" in card.error and b.sent == []
    asyncio.run(body())
    failed = [kw for kind, kw in rows if kind == "ask_failed"]
    assert len(failed) == 1 and failed[0]["requeued"] is False and failed[0]["worker"] == "A"


def test_requeue_keeps_the_preferred_wait_for_a_healthy_worker(monkeypatch):
    rows = capture_log(monkeypatch)

    async def body():
        a, b = RefusingWorker("A", WorkerNotReady("worker A is not ready")), FakeWorker("B")
        d = Dispatcher([a, b], Recorder())
        card = await d.ask("How would you shard it?")
        await settle()
        assert card.worker == "B" and len(b.sent) == 1 and card.state == "answering"
        b.answer("@@NEW Sharding\nSay: by tenant.")
        await settle()
        assert card.state == "done" and not d.busy and d._reserved == set()
    asyncio.run(body())
    assert [kind for kind, _ in rows if kind in ("ask", "ask_failed")] == ["ask_failed", "ask"]


def _real_pair(tmp_path, cls=ClaudeWorker):
    return [cls(name, system_prompt="sys", workdir=tmp_path, claude_path="claude.exe") for name in "AB"]


def test_real_recycle_racing_an_ask_is_answered_by_the_other_worker(cli, tmp_path, monkeypatch):  # retro: was a counter
    rows = capture_log(monkeypatch)

    async def go():
        a, b = _real_pair(tmp_path)
        d = Dispatcher([a, b], Recorder())
        await asyncio.gather(a.start(), b.start())
        card = await d.ask("How would you shard this collection?")  # A looks free: the send is still to run
        assert card.worker == "A" and card.state == "answering"
        a.recycle_when_free()                                       # the recycle lands before that send
        assert not a.is_ready
        await until(lambda: card.worker == "B")
        for obj in (delta("@@NEW Sharding\nSay: Shard by tenant id."), STOP, result()):
            b._proc.emit(obj)
        await until(lambda: card.state == "done")
        assert card.sections[0].plain_text().strip() == "Say: Shard by tenant id."
        await until(lambda: a.is_ready and a.generation == 2)       # A came back from its recycle
        assert not d.busy and d._reserved == set()
        await asyncio.gather(a.stop(), b.stop())
    asyncio.run(asyncio.wait_for(go(), 10))
    failed = [kw for kind, kw in rows if kind == "ask_failed"]
    assert len(failed) == 1 and failed[0]["worker"] == "A" and failed[0]["requeued"] is True
    assert "not ready" in failed[0]["error"]
    assert [kw["worker"] for kind, kw in rows if kind == "ask"] == ["B"]
    assert len([1 for kind, _ in rows if kind == "answer"]) == 1


class RecycledBeforeSend(ClaudeWorker):
    """A real worker that is recycled between the dispatcher's pick and its send, every time."""

    async def send(self, text, images=(), priority=None):
        self.recycle_when_free()
        return await super().send(text, images, priority)


def test_every_worker_going_down_ends_in_the_error_after_three_requeues(cli, tmp_path, monkeypatch):
    rows = capture_log(monkeypatch)

    async def go():
        a, b = _real_pair(tmp_path, RecycledBeforeSend)
        d = Dispatcher([a, b], Recorder())
        await asyncio.gather(a.start(), b.start())
        card = await d.ask("How would you shard this collection?")
        await until(lambda: card.state == "error")
        assert "not ready" in card.error
        await until(lambda: not d.busy)
        await asyncio.gather(a.stop(), b.stop())
    asyncio.run(asyncio.wait_for(go(), 10))
    failed = [kw for kind, kw in rows if kind == "ask_failed"]
    assert [f["requeued"] for f in failed] == [True] * MAX_SEND_REQUEUES + [False]
    assert [f["attempt"] for f in failed] == [1, 2, 3, 4]
    assert not [1 for kind, _ in rows if kind in ("ask", "answer")]


# step 8: keyterms files

def test_keyterms_load_workdir_file_first_deduped_and_capped(tmp_path, monkeypatch):
    from copilot.stt.deepgram import MEETING_KEYTERMS
    monkeypatch.setattr(main_mod, "WORKDIR", tmp_path)
    monkeypatch.setattr(main_mod.time, "strftime", lambda fmt: "2026-11-06")
    assert main_mod._keyterms() == MEETING_KEYTERMS                  # no files: the general list as it was
    (tmp_path / "keyterms.txt").write_text("Alex Morgan\n\n  ExampleCo \nredis\n", encoding="utf-8")
    (tmp_path / "keyterms-2026-11-06-acme.txt").write_text("Acme\nexampleco\n", encoding="utf-8")
    terms = main_mod._keyterms()
    assert terms[:4] == ["Alex Morgan", "ExampleCo", "redis", "Acme"]  # his file, then today's, then the rest
    assert [t.lower() for t in terms].count("redis") == 1 and "Redis" not in terms
    (tmp_path / "keyterms.txt").write_text("\n".join(f"term{i}" for i in range(150)), encoding="utf-8")
    assert len(main_mod._keyterms()) == 100


def test_general_keyterms_have_the_new_meeting_words():
    from copilot.stt.deepgram import MEETING_KEYTERMS
    assert {"findOne", "bulkWrite", "$nin", "Claude", "Cursor"} <= set(MEETING_KEYTERMS)
    assert len({t.lower() for t in MEETING_KEYTERMS}) == len(MEETING_KEYTERMS)
