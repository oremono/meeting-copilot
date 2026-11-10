from copilot.cards import AnswerParser, Code, CodeClose, CodeOpen, Header, Skip, Text
from copilot.followup import is_followup_fragment

ANSWER = """@@NEW Reverse a linked list
Iterate once, flipping each next pointer.
Time: O(n) | Space: O(1)
```python
# Step 1: walk the list
def reverse(head):
    prev = None
    return prev
```
@@NEW Second question
Short answer."""


def parse(text: str, chunk: int) -> list:
    p = AnswerParser()
    out = []
    for i in range(0, len(text), chunk):
        out += p.feed(text[i:i + chunk])
    return out + p.finish()


def collapse(segs: list) -> list:
    """Join adjacent Text/Code so chunking doesn't change the comparison."""
    out = []
    for s in segs:
        if out and type(s) is type(out[-1]) and isinstance(s, (Text, Code)):
            out[-1] = type(s)(out[-1].text + s.text)
        else:
            out.append(s)
    return out


def test_headers_text_and_code():
    segs = collapse(parse(ANSWER, len(ANSWER)))
    assert segs == [
        Header("NEW", "Reverse a linked list"),
        Text("Iterate once, flipping each next pointer.\nTime: O(n) | Space: O(1)\n"),
        CodeOpen("python"),
        Code("# Step 1: walk the list\ndef reverse(head):\n    prev = None\n    return prev\n"),
        CodeClose(),
        Header("NEW", "Second question"),
        Text("Short answer."),
    ]


def test_streaming_chunks_match_whole():
    whole = collapse(parse(ANSWER, len(ANSWER)))
    for size in (1, 2, 3, 7, 16):
        assert collapse(parse(ANSWER, size)) == whole


def test_partial_text_streams_before_newline():
    p = AnswerParser()
    assert p.feed("@@NEW Title\nHello wor") == [Header("NEW", "Title"), Text("Hello wor")]
    assert p.feed("ld\n") == [Text("ld\n")]


def test_skip_exact_and_chunked():
    for chunks in (["SKIP"], ["S", "KI", "P"], ["SKIP\n"], ["  skip  "]):
        p = AnswerParser()
        segs = [s for c in chunks for s in p.feed(c)] + p.finish()
        assert segs == [Skip()], chunks


def test_word_starting_like_skip_is_text():
    assert collapse(parse("So the answer is yes.", 1)) == [Text("So the answer is yes.")]


def test_cont_header_and_unclosed_fence():
    segs = collapse(parse("@@CONT Across servers\n```go\nx := 1", 4))
    assert segs == [Header("CONT", "Across servers"), CodeOpen("go"), Code("x := 1"), CodeClose()]


def test_followup_cues():
    for q in ("And how would it work across multiple servers?", "What about the database?",
              "How does that scale?", "Why?", "So what would you change?", "Could you do it in place instead?"):
        assert is_followup_fragment(q), q
    for q in ("How would you design a rate limiter?", "Tell me about a time you led a project.",
              "What's the difference between TCP and UDP?", "Walk me through your resume",
              "Can you hear me okay?", "Write a function that checks whether a string is a palindrome.",
              "Implement an LRU cache that supports get and put.", ""):
        assert not is_followup_fragment(q), q


def test_cont_header_with_ref():
    assert parse("@@CONT #12 In place\nx", 3)[0] == Header("CONT", "In place", 12)
    assert parse("@@NEW Title\n", 3)[0] == Header("NEW", "Title", None)


def test_card_summary_reads_the_newest_revision():
    from copilot.cards import Card, Section
    card = Card(question="Design a rate limiter")
    assert card.first_line() == "" and card.answer_text() == ""
    first = Section("Rate limiter")
    first.add_text("Say: token bucket per user.\nKey: refill rate.")
    card.sections.append(first)
    assert card.first_line() == "Say: token bucket per user."
    revision = Section("Bursts", followup=True)
    card.sections.append(revision)  # header seen, no text yet: the previous answer still describes it
    assert card.first_line() == "Say: token bucket per user."
    revision.add_text("- Say: bucket capacity absorbs bursts.\n")
    assert card.first_line() == "Say: bucket capacity absorbs bursts."
    assert card.answer_text() == "- Say: bucket capacity absorbs bursts.\n"


def test_code_only_revision_becomes_current():
    """A @@CONT answered with only code must not pair the new title with the previous revision's text."""
    from copilot.cards import Card, Section
    card = Card(question="Show me the code")
    first = Section("Rate limiter")
    first.add_text("Say: token bucket per user.\n")
    card.sections.append(first)
    revision = Section("Just the function", followup=True)
    revision.open_code("python")
    revision.add_code("def limit(req):\n    return True\n")
    revision.close_code()
    card.sections.append(revision)
    assert card.label == "Just the function"
    assert card.first_line() == "def limit(req):"
    assert card.answer_text() == "def limit(req):\n    return True\n"


def test_first_section_may_be_code_only():
    from copilot.cards import Card, Section
    card = Card(question="Write a palindrome check")
    only = Section("Palindrome check")
    only.open_code("python")
    only.add_code("def is_pal(s):\n    return s == s[::-1]\n")
    only.close_code()
    card.sections.append(only)
    assert card.first_line() == "def is_pal(s):"
    assert "return s == s[::-1]" in card.answer_text()
