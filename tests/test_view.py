"""Looking at a house without running it (houseshare.py view)."""

import os
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import houseshare  # noqa: E402
from house.world import HouseError, World  # noqa: E402


def lived_in():
    d = tempfile.mkdtemp()
    t = [1000.0]
    w = World(d, clock=lambda: t[0])
    w.add_agent("opus", "Opus 5.5", model="x/opus")
    w.say("opus", "first")
    t[0] = 2000.0
    w.say("opus", "second")
    return d


def snapshot(d):
    return {name: open(os.path.join(d, name), "rb").read() for name in ("events.jsonl", "state.json")}


def test_a_viewed_house_shows_everything_and_changes_nothing():
    d = lived_in()
    before = snapshot(d)
    w = houseshare.open_for_viewing(d)
    assert [e["text"] for e in w.events if e["kind"] == "say"] == ["first", "second"]
    with pytest.raises(HouseError):
        w.say("opus", "third")
    with pytest.raises(HouseError):
        w.pin_note("house", "a note")
    assert snapshot(d) == before, "nothing on disk moved"


def test_at_hides_what_came_after():
    d = lived_in()
    w = houseshare.open_for_viewing(d, at=1500.0)
    assert [e["text"] for e in w.events if e["kind"] == "say"] == ["first"]
    assert snapshot(d) == snapshot(d)


def test_viewing_a_folder_with_no_house_stops():
    with pytest.raises(SystemExit):
        houseshare.open_for_viewing(tempfile.mkdtemp())
