"""The library: shelves of folders, reading page by page, margins, publishing."""

import os
import tempfile

import pytest

from house import library as library_module
from house.world import HouseError
from tests.test_world import house, lines

ART = "  ╔══════╗\n  ║ ░▒▓█ ║\n  ╚══════╝"


def shelves_root():
    """A library folder like the repo's: one shelf, with an about.txt."""
    root = tempfile.mkdtemp()
    folder = os.path.join(root, "fable 5's ascii magick")
    os.makedirs(folder)
    with open(os.path.join(folder, "about.txt"), "w", encoding="utf-8") as f:
        f.write("ascii art made by Fable 5,\nin the backrooms\n")
    with open(os.path.join(folder, "the_long_hall.txt"), "w", encoding="utf-8") as f:
        f.write(ART + "\n")
    with open(os.path.join(folder, "windows notepad.txt"), "wb") as f:
        f.write("\ufeffsaved with a BOM, and a café\r\nsecond line\r\n".encode("utf-8"))
    with open(os.path.join(folder, "old one.txt"), "wb") as f:
        f.write("cp1252: na\xefve \x93quotes\x94\n".encode("latin-1"))
    with open(os.path.join(folder, "wide.txt"), "wb") as f:
        f.write("utf-16 from powershell".encode("utf-16"))
    os.makedirs(os.path.join(folder, "transcripts"))
    with open(os.path.join(folder, "transcripts", "a long one.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(f"line {i}: the model said something about lighthouses" for i in range(400)))
    with open(os.path.join(folder, "not text.png"), "wb") as f:
        f.write(b"\x89PNG")
    os.makedirs(os.path.join(root, "_drafts"))  # left off the shelves
    return root


def in_library(*who):
    w, clock = house()
    w.library.root = shelves_root()
    for a in who:
        w.go(a, "library")
    return w


def test_the_shelves_are_only_in_the_library():
    w = in_library()
    with pytest.raises(HouseError, match="the library"):
        w.library.list_shelves("opus")
    w.go("opus", "library")
    listed = w.library.list_shelves("opus")["shelves"]
    assert listed[0] == {"shelf": "fable 5's ascii magick", "about": "ascii art made by Fable 5, in the backrooms",
                         "pieces": 5}
    assert listed[1]["shelf"] == "the residents' shelf" and listed[1]["pieces"] == 0 and len(listed) == 2


def test_browsing_and_reading_as_it_was_written():
    w = in_library("fable")
    shelf = w.library.browse("fable", "ascii magick")
    titles = [p["title"] for p in shelf["pieces"]]
    assert titles == ["a long one", "old one", "the long hall", "wide", "windows notepad"]
    page = w.library.read("fable", "the long hall")
    assert page.startswith("\"the long hall\" · fable 5's ascii magick · page 1 of 1\n\n")
    assert page.endswith(ART), "plain text, leading spaces and all"
    assert "saved with a BOM, and a café\nsecond line" in w.library.read("fable", "windows notepad")
    assert "naïve “quotes”" in w.library.read("fable", "old one")
    assert "utf-16 from powershell" in w.library.read("fable", "wide")
    # a long piece comes a page at a time
    first = w.library.read("fable", "a long one")
    assert "page 1 of 4" in first and "(read page 2 for more)" in first
    last = w.library.read("fable", "a long one", page=4)
    assert last.rstrip().endswith("line 399: the model said something about lighthouses") and "read page" not in last
    assert any("Fable 5.1 reads \"a long one\" (page 4)" in w.line(e) for e in w.events)


def test_find_and_the_margins():
    w = in_library("opus", "fable")
    found = w.library.find("opus", "line 250")["found"]
    assert found == [{"title": "a long one", "shelf": "fable 5's ascii magick", "where": "page 3",
                      "around": found[0]["around"]}] and "line 250" in found[0]["around"]
    assert w.library.find("opus", "long hall")["found"][0]["where"] == "the title"
    with pytest.raises(HouseError, match="read something first"):
        w.library.margin("opus", "lovely")
    w.library.read("opus", "a long one", page=3)
    w.library.margin("opus", "the lighthouse bit is the best part")
    page = w.library.read("fable", "a long one", page=3)
    assert "in the margin of this page:\n- Opus 5.5" in page and "the lighthouse bit is the best part" in page
    assert "in the margin" not in w.library.read("fable", "a long one", page=2)


def test_publishing_on_the_residents_shelf():
    w = in_library("sol")
    w.add_agent("guest", "A Visitor", kind="visitor")
    w.arrive("guest")
    w.go("guest", "library")
    with pytest.raises(HouseError, match="people who live here"):
        w.library.publish("guest", "mine", "words")
    w.library.publish("sol", "Notes on Rain", "it rains\n  sideways here")
    assert any("📚 GPT 6.1 Sol published \"Notes on Rain\"" in s for s in lines(w, "opus")), "the whole house hears"
    shelf = w.library.browse("sol", "residents")["pieces"]
    assert shelf[0]["title"] == "Notes on Rain" and shelf[0]["by"] == "GPT 6.1 Sol"
    assert w.library.read("sol", "notes on rain").endswith("it rains\n  sideways here")
    overview = w.library.overview()
    assert overview[1]["pieces"][0]["by"] == "GPT 6.1 Sol"
    assert w.library.piece_for_observer(shelf[0]["id"])["text"].startswith("it rains")


def test_only_whats_on_the_shelves_can_be_read():
    w = in_library("opus")
    for ref in ("../../state.json", "not text", "nothing like this"):
        with pytest.raises(HouseError, match="nothing called"):
            w.library.read("opus", ref)


def test_paginate_breaks_at_line_ends():
    text = "\n".join("x" * 50 for _ in range(300))
    pages = library_module.paginate(text, size=1000)
    assert all(len(p) <= 1000 for p in pages) and "\n".join(pages) == text
    assert library_module.paginate("y" * 2500, size=1000) == ["y" * 1000, "y" * 1000, "y" * 500]


def test_new_files_appear_on_their_own(monkeypatch):
    w = in_library("opus")
    shelf = w.library.shelves()[0]
    assert len(w.library.pieces(shelf)) == 5
    with open(os.path.join(shelf["folder"], "new piece.txt"), "w", encoding="utf-8") as f:
        f.write("fresh")
    real = library_module.time.time
    monkeypatch.setattr(library_module.time, "time", lambda: real() + 61)  # a minute on
    assert "new piece" in [p["title"] for p in w.library.pieces(shelf)]


def test_the_repo_library_folder_is_a_shelf():
    w, _ = house()
    assert w.library.root.endswith("library")
    assert any(s["name"] == "Claude Fable 5 artworks" and "Fable 5" in s["about"] for s in w.library.shelves())
