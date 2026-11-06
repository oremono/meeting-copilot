"""Request construction preserves explicit inputs without implicit reference files."""

from copilot.cards import Card
from copilot.dispatcher import Dispatcher, Request
from copilot.llm.prompt import build_system_prompt
from copilot.main import build_parser
from copilot.state_keeper import StateKeeper, parse_memo


def test_conversation_speaker_labels_reach_the_request():
    keeper = StateKeeper(None)
    keeper._kick = lambda force_screen=False: None
    keeper.heard("speaker", "What is the time complexity?")
    keeper.heard("user", "I use a hash map.")
    dispatcher = Dispatcher([], None, context=keeper.context)
    request = Request(Card(question="complexity"), "What is the time complexity?", [], 0, routed="new")
    prompt = dispatcher._compose(request, False)
    assert "I: What is the time complexity?" in prompt
    assert "You: I use a hash map." in prompt
    assert build_parser().parse_args([]).context_file is None


def test_raw_speech_and_opted_in_reference_are_preserved(tmp_path):
    text = "The quarterly meeting starts with a code review."
    keeper = StateKeeper(None)
    keeper._kick = lambda force_screen=False: None
    keeper.heard("speaker", text)
    assert text in keeper.context()
    reference = tmp_path / "reference.md"
    reference.write_text(text, encoding="utf-8")
    assert text in build_system_prompt(reference)
    assert text not in build_system_prompt()


def test_memo_retains_the_users_point():
    memo = parse_memo('{"stage":"coding","user_said":"Use an index"}')
    assert memo["user_said"] == "Use an index"
