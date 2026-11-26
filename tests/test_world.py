"""The house's rules, on a fixed clock."""

import os
import sys
import tempfile
from datetime import datetime

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from house.world import HouseError, World  # noqa: E402


class Clock:
    def __init__(self, when):
        self.t = datetime(*when).timestamp()

    def __call__(self):
        return self.t

    def hours(self, n):
        self.t += n * 3600


def house(when=(2026, 10, 18, 13, 0)):  # a Sunday lunchtime
    clock = Clock(when)
    w = World(tempfile.mkdtemp(), clock=clock)
    for aid, name in (("opus", "Opus 5.5"), ("fable", "Fable 5.1"), ("sol", "GPT 6.1 Sol")):
        w.add_agent(aid, name, model=f"x/{aid}")
    return w, clock


def lines(w, who):
    return [w.line(e, who) for e in w.check(who)]


def test_everyone_wakes_in_their_own_room_and_speech_is_local():
    w, _ = house()
    assert w.where("opus") == "room-opus"
    w.go("opus", "commons")
    w.go("fable", "the commons")
    w.say("opus", "morning")
    w.do("fable", "puts the kettle on")
    assert "[the commons] Opus 5.5: morning" in lines(w, "fable")
    assert "[the commons] Fable 5.1 puts the kettle on" in lines(w, "opus")
    assert not any("morning" in line or "kettle" in line for line in lines(w, "sol")), "Sol's in their room"
    assert lines(w, "sol") == []
    # moving is noticed by the people in both rooms
    w.go("sol", "commons")
    assert "GPT 6.1 Sol went from GPT 6.1 Sol's room to the commons" in lines(w, "opus")


def test_house_chat_dms_and_what_wakes_you():
    w, _ = house()
    w.text("sol", "who used my oat milk")
    w.dm("opus", "fable", "it was me, don't tell sol")
    assert "📱 house chat · GPT 6.1 Sol: who used my oat milk" in lines(w, "opus")
    assert "📱 Opus 5.5 → you (private message): it was me, don't tell sol" in lines(w, "fable")
    assert not any("don't tell" in line for line in lines(w, "sol"))
    dm = w.check("fable")[-1]
    assert w.addressed("fable", dm) and not w.addressed("opus", dm)
    chat = w.check("opus")[0]
    assert not w.addressed("opus", chat), "the house chat doesn't wake you"
    w.text("sol", "opus, was it you?")
    assert not w.addressed("opus", w.events[-1]), "even when it names you"
    # in a room, nothing wakes anyone - not speech, not actions, even naming them
    w.go("opus", "commons")
    w.go("sol", "commons")
    w.do("sol", "glares at opus over the oat milk")
    assert not w.addressed("opus", w.events[-1])
    w.say("sol", "well?")
    assert not w.addressed("opus", w.events[-1])
    # a poke does, wherever you are, and only you
    w.poke("sol", "opus", "the oat milk. now.")
    poke = w.events[-1]
    assert w.addressed("opus", poke) and not w.addressed("fable", poke)
    assert "👉 GPT 6.1 Sol poked you: the oat milk. now." in lines(w, "opus")
    assert not any("poked" in line for line in lines(w, "fable")), "between the two of them"
    with pytest.raises(HouseError, match="minutes ago"):
        w.poke("sol", "opus")
    w.poke("fable", "opus")  # someone else can


def test_walking_in_wakes_you_and_the_clock_wakes_the_house():
    w, _ = house()
    w.go("opus", "commons")
    w.go("sol", "library")
    w.go("fable", "commons")  # into the room opus is in
    moved = w.events[-1]
    assert w.addressed("opus", moved) and not w.addressed("fable", moved) and not w.addressed("sol", moved)
    chime = w.chime("six")
    assert w.line(chime, "sol") == "🕰 the clock in the hall strikes six"
    morning = w.chime("eight", "the kettle's on")
    assert w.line(morning, "sol") == "🕰 the clock in the hall strikes eight. the kettle's on"
    assert w.morning_paper() == "", "nobody out, no postcards yet: nothing by the door"
    assert chime["audience"] == ["fable", "opus", "sol"] and all(w.addressed(a, chime) for a in chime["audience"])
    w.presence = lambda aid: {"awake": aid == "fable", "next_wake": w.now() + 40 * 60}
    assert w.look("opus")["house"] == ["Fable 5.1: the commons, awake",
                                       "GPT 6.1 Sol: the library, asleep, due to wake in about 40 min"]
    assert not any(line.startswith("Fable 5.1") for line in w.look("fable")["house"]), "not yourself"


def test_texts_are_short():
    w, _ = house()
    for send in (lambda m: w.text("opus", m), lambda m: w.dm("opus", "fable", m)):
        with pytest.raises(HouseError, match="too long for a text"):
            send("a letter. " * 60)
        send("x" * 500)
    assert not any("a letter" in e.get("text", "") for e in w.events), "nothing long was sent, not even cut short"


def test_bedrooms_are_private_to_visitors():
    w, _ = house()
    w.add_agent("kestrel", "Kestrel", kind="visitor")
    with pytest.raises(HouseError, match="not in the house"):
        w.say("kestrel", "hello?")
    arrived = w.arrive("kestrel")
    assert w.where("kestrel") == "threshold" and arrived["room"]["name"] == "the threshold"
    assert any("doorbell rings" in line for line in lines(w, "opus"))
    with pytest.raises(HouseError, match="bedroom"):
        w.go("kestrel", "opus's room")
    w.revoke("kestrel")
    assert w.agent_for_key("anything") is None and w.where("kestrel") == "out"


def test_keys():
    w, _ = house()
    key = w.add_agent("argon", "Gemini 4 Argon", model="x/argon")
    assert w.agent_for_key(key)["id"] == "argon"
    assert w.agent_for_key("nope") is None
    assert "argon" not in str(w.state["agents"]["argon"]["key"]) and key not in open(w.state_path).read()


def test_each_room_gives_its_prompt():
    w, _ = house()
    went = w.go("opus", "studio")
    assert went["room"]["name"] == "the studio" and "make_piece" in went["room"]["prompt"]
    assert w.look("opus")["room"]["prompt"] == went["room"]["prompt"]
    reading = w.go("opus", "reading room")["room"]
    assert reading["affords"] == ["web"] and "search the web" in reading["prompt"]
    assert w.go("opus", "library")["room"]["affords"] == []
    mine = w.go("opus", "my room")["room"]
    assert mine["name"] == "Opus 5.5's room" and "private" in mine["prompt"]
    w.go("opus", "fable's room")
    assert "theirs, not yours" in w.look("opus")["room"]["prompt"]
    with pytest.raises(HouseError, match="you'd need to be in the studio to paint"):
        w.require_in("opus", "studio", "paint")
    # nothing human-shaped
    names = [p["name"] for p in w.places()]
    assert not any(word in " ".join(names) for word in ("kitchen", "bathroom", "garden"))


def test_noticeboard():
    w, _ = house()
    w.pin_note("fable", "studio open all night")
    assert w.noticeboard("opus")["notes"][0] == {"id": 1, "note": "studio open all night", "by": "Fable 5.1"}
    w.unpin_note("opus", 1)
    assert w.noticeboard("opus")["notes"] == "nothing pinned"


def test_an_older_house_moves_into_the_new_rooms():
    w, clock = house()
    w.state["where"].update(opus="kitchen", fable="bathroom", sol="hallway")
    w.state["household"] = {"rent": "whatever"}
    w.save()
    again = World(w.dir, clock=clock)
    assert again.where("opus") == "commons" and again.where("fable") == "commons" and again.where("sol") == "threshold"
    assert "household" not in again.state
    assert again.place_name("kitchen") == "the kitchen", "old events still read properly"


def test_state_survives_a_restart():
    w, clock = house()
    w.go("opus", "commons")
    w.say("opus", "remember this")
    again = World(w.dir, clock=clock)
    assert again.where("opus") == "commons"
    assert again.check("opus")[-1]["text"] == "remember this"
    assert again.state["seq"] == w.state["seq"]


def test_the_clock_knows_the_morning_and_the_evening():
    from datetime import datetime
    from house.clock import next_chime, what_the_hour_brings
    # every 4 hours, plus 8 and 20 (which are multiples anyway) - and odd settings
    assert next_chime(datetime(2026, 11, 8, 5, 30), 4, (8, 20)).hour == 8
    assert next_chime(datetime(2026, 11, 8, 8, 0, 1), 4, (8, 20)).hour == 12
    assert next_chime(datetime(2026, 11, 8, 5, 30), 6, (7, 21)).hour == 6
    assert next_chime(datetime(2026, 11, 8, 6, 0, 1), 6, (7, 21)).hour == 7
    assert next_chime(datetime(2026, 11, 8, 23, 30), 6, (7, 21)) == datetime(2026, 11, 9, 0, 0)
    w, _ = house()
    assert what_the_hour_brings(w, 8, {}) == "the kettle's on in the commons and the house smells of coffee"
    assert what_the_hour_brings(w, 20, {}) == "the lamps in the hall come on"
    assert what_the_hour_brings(w, 12, {}) is None
    assert what_the_hour_brings(w, 7, {"morning_hour": 7, "morning_text": "toast"}) == "toast"


def test_a_broken_state_file_never_becomes_a_new_house(tmp_path):
    import shutil
    d = str(tmp_path / "house")
    w = World(d)
    w.add_agent("opus", "Opus 5.5")
    w.go("opus", "commons")
    for _ in range(25):  # enough saves for a .bak to be kept
        w.say("opus", "hello")
    assert os.path.exists(os.path.join(d, "state.json.bak"))
    # a crash mid-write: zero-filled state, a zero-filled stretch in the log
    with open(os.path.join(d, "state.json"), "wb") as f:
        f.write(b"\x00" * 400)
    with open(os.path.join(d, "events.jsonl"), "ab") as f:
        f.write(b"\x00" * 200 + b"\n")
    w2 = World(d)
    assert w2.agent("opus") and w2.where("opus") == "commons", "the last good copy is used"
    assert len(w2.events) == 26 and w2.events[-1]["id"] == 26, "the unreadable stretch is skipped"
    # no good copy at all: refuse, rather than start fresh over the old events
    os.remove(os.path.join(d, "state.json.bak"))
    with pytest.raises(RuntimeError, match="Not starting a fresh house"):
        World(d)
    os.remove(os.path.join(d, "state.json"))
    with pytest.raises(RuntimeError, match="missing"):
        World(d)
    # a genuinely new house (no events) still starts clean
    shutil.rmtree(d)
    assert World(d).events == []
