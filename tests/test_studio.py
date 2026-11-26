"""The studio: a piece made whole, in one go, and the gallery wall."""

import json
import os

import pytest

from house.world import HouseError, World
from tests.test_world import house, lines


def in_studio(*who):
    w, clock = house()
    for a in who:
        w.go(a, "studio")
    return w, clock


def test_pieces_are_made_in_the_studio():
    w, _ = house()
    with pytest.raises(HouseError, match="the studio"):
        w.studio.make("opus", "tide tables", "~~~")
    w.go("opus", "studio")
    assert w.studio.make("opus", "tide tables", "~~~")["piece"] == 1


def test_a_piece_is_made_whole_and_hung():
    w, _ = in_studio("opus")
    art = "  ┌──────┐\n  │░▒▓█▓▒│\n  └──────┘"
    r = w.studio.make("opus", "Signal / Noise", f"```\n\n{art}\n\n```\n", note="first one")
    assert r["hung"] == "Signal / Noise" and r["size"] == "10×3" and "cropped" not in r
    assert any("hung \"Signal / Noise\" on the gallery wall" in s for s in lines(w, "sol"))  # everyone hears
    assert not any(w.addressed("sol", e) for e in w.check("sol") if e["kind"] == "hang")  # without being woken
    view = w.studio.view("opus", "signal")
    assert view.startswith("\"Signal / Noise\" · by Opus 5.5") and "first one" in view and view.endswith(art)
    [name] = os.listdir(os.path.join(w.dir, "studio", "gallery"))
    assert name == "001 Signal  Noise.txt"
    with open(os.path.join(w.dir, "studio", "gallery", name), encoding="utf-8") as f:
        assert f.read() == art + "\n"  # leading spaces kept: they're part of the piece
    assert w.studio.gallery("opus")["on_the_wall"][0]["note"] == "first one"


def test_huge_pieces_are_cropped_and_they_are_told():
    w, _ = in_studio("opus")
    r = w.studio.make("opus", "too much", "\n".join("█" * 300 for _ in range(450)))
    assert "50 rows past row 400" in r["cropped"] and "wider than 240" in r["cropped"]
    assert r["size"] == "240×400"
    with pytest.raises(HouseError, match="make what"):
        w.studio.make("opus", "nothing", "\n  \n")


def test_the_wall_survives_a_restart_and_old_canvases_move_onto_it():
    w, clock = in_studio("opus")
    w.studio.make("opus", "slow piece", "begun")
    # a hung canvas from the first version of the studio
    index = json.load(open(w.studio.index_path, encoding="utf-8"))
    index["canvases"] = {"7": {"id": 7, "title": "old", "by": ["sol"], "updated": 1, "hung": True,
                               "hung_at": 2, "hung_by": "sol", "note": ""},
                         "8": {"id": 8, "title": "unfinished", "by": ["sol"], "updated": 1, "hung": False}}
    index["seq"] = 8
    json.dump(index, open(w.studio.index_path, "w", encoding="utf-8"))
    again = World(w.dir, clock=clock)
    assert again.studio.text(again.studio.find("slow")) == "begun"
    assert sorted(p["title"] for p in again.studio.index["pieces"].values()) == ["old", "slow piece"]
    assert again.studio.make("opus", "next", "x")["piece"] == 9
