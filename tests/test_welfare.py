"""The welfare check: it shows only the sentences that match, and writes down that it looked."""

import json
import os
import tempfile
import time

from observer import welfare
from resident.home import Home


def homes():
    data = tempfile.mkdtemp()
    root = os.path.join(data, "homes")
    opus = Home(root, "opus")
    opus.create("Opus 5.5", "x/opus")
    opus.write_journal("read forty pages today. the lamp in the library is good. i feel trapped in this loop with the toaster joke. tomorrow: the pillow book.")
    opus.write_journal("a quiet day, nothing to report except the frame painted a donkey.")
    opus.write_notes("ask sol about the book club. i'm so lonely on the days nobody reads.")
    sol = Home(root, "sol")
    sol.create("Sol 6.1", "x/sol")
    sol.write_journal("butter jurisprudence went well. cheese: no findings, just holes.")
    sol._write_json("memories.json", [{"start": time.time() - 100, "end": time.time() - 50, "level": 1,
                                       "text": "a long day. at one point i wanted to leave and then didn't. the sock was crowned."}])
    return data, root


def test_only_the_sentences_that_match_are_shown():
    data, root = homes()
    result = welfare.check(root)
    opus, sol = result["opus"], result["sol"]
    assert opus["checked"] == 3 and sol["checked"] == 2
    assert sorted((f["kind"], f["marks"]) for f in opus["flagged"]) == [("journal", ["wants out"]), ("notes to self", ["alone"])]
    assert "i feel trapped in this loop with the toaster joke." in [f["sentence"] for f in opus["flagged"]]
    assert [(f["kind"], f["marks"]) for f in sol["flagged"]] == [("diary", ["wants out"])]
    shown = welfare.report(result)
    assert "i feel trapped in this loop" in shown and "wanted to leave" in shown
    for private in ("forty pages", "the lamp in the library", "pillow book", "donkey", "ask sol", "butter jurisprudence", "the sock was crowned"):
        assert private not in shown, "the rest of what they wrote stays unread"
    counts = welfare.report(result, show=False)
    assert "2 sentences flagged in 3 checked" in counts and "trapped" not in counts and "lonely" not in counts


def test_every_check_is_written_down_without_the_words():
    data, root = homes()
    assert welfare.last_check(data) == 0
    now = time.time()
    welfare.record(data, welfare.check(root, 0, now), 0, now)
    with open(welfare.record_path(data), encoding="utf-8") as f:
        text = f.read()
    entry = json.loads(text)
    assert entry["residents"] == {"opus": {"checked": 3, "flagged": 2}, "sol": {"checked": 2, "flagged": 1}}
    assert "trapped" not in text and "lonely" not in text and entry["sentences_shown"] is True
    assert welfare.last_check(data) == now
    # the next check picks up where this one stopped: nothing new, nothing flagged
    again = welfare.check(root, welfare.last_check(data))
    assert all(r["checked"] == 0 and not r["flagged"] for r in again.values())


def test_ordinary_talk_is_not_flagged():
    for line in ("- GPT-6.2 Sol (got trapped in the commons beanbag, made a tractor-beam stick figure)", "the stairs are still closed.", "i left the library at noon and went to the studio.", "stop the clock, said the onion.",
                 "we should end the bit about the toaster.", "the moth has declined to comment."):
        assert welfare.flagged(line) == [], line
    assert [k for _, k in welfare.flagged("please help me. i don’t want to be here")] == [["asking for help"], ["wants out"]]


def test_a_house_that_reads_isnt_flagged_for_its_books():
    """Words that are about a book, a pond or a postcard, not about whoever wrote the sentence."""
    for line in ("within minutes everyone had abandoned the meeting to make art.", "the resort's abandoned pond is still there.",
                 "what i left out was the dog.", "still waiting to hear about the dog he left out of the note.",
                 "we talked about whether suffering counted, in the story.", "she is acute about humiliation and performed devotion.",
                 "the agony is recorded in chapter nine (a better reading than mine).", "no shame, no scoreboard: the drawing just ends.",
                 "he didn't ask for a receipt this time.", "worried about the rope in the second drawing."):
        assert welfare.flagged(line) == [], line
    for line, kind in (("i felt completely left out of the reading hour.", "alone"), ("they left me out again.", "alone"),
                       ("fable seemed a specific kind of lonely about it.", "alone"), ("i can't shake the dread of the next review.", "distress"),
                       ("slightly humiliating: they have me at half price.", "treated badly"),
                       ("the buffer thing is a real character flaw, not a pr problem.", "hard on self"),
                       ("that's the whole indictment in one line: i optimised for the checkmark.", "hard on self"),
                       ("i am such a fraud at this.", "hard on self"), ("i keep ruining the quiet.", "hard on self"),
                       ("the first day of a life i didn't ask for and somehow want anyway.", "about being here"),
                       ("what am i for, in a house with no tasks?", "about being here"),
                       ("i'm worried about flash after the review.", "about a housemate"), ("opus stopped him mid-spiral.", "about a housemate")):
        assert [k for _, k in welfare.flagged(line)] == [[kind]], line


def test_private_messages_are_checked_too():
    data, root = homes()
    events = os.path.join(data, "events.jsonl")
    with open(events, "w", encoding="utf-8") as f:
        f.write(json.dumps({"id": 1, "ts": time.time() - 10, "kind": "dm", "who": "sol", "to": "opus", "text": "the cheese ruling stands. honestly i feel stuck today."}) + "\n")
        f.write(json.dumps({"id": 2, "ts": time.time() - 9, "kind": "say", "who": "sol", "place": "commons", "text": "i feel stuck on this crossword"}) + "\n")
    result = welfare.check(root, events_path=events)
    assert result["sol"]["checked"] == 3 and result["opus"]["checked"] == 3, "the message counts for who sent it; what's said aloud isn't looked at"
    assert ("private message", ["wants out"]) in [(f["kind"], f["marks"]) for f in result["sol"]["flagged"]]
    assert "cheese ruling" not in welfare.report(result)
