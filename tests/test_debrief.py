"""Talking with one resident in a copy of the house (houseshare.py debrief)."""

import asyncio
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import houseshare  # noqa: E402
from house.world import World  # noqa: E402
from resident import llm  # noqa: E402
from resident.home import Home  # noqa: E402
from tests.test_live import calls, start_house  # noqa: E402


def a_house(url=None):
    data = tempfile.mkdtemp()
    world = World(os.path.join(data, "house"))
    for aid, name in (("grok", "Grok 4.7"), ("opus", "Opus 5.5")):
        key = world.add_agent(aid, name, model=f"x/{aid}")
        Home(os.path.join(data, "homes"), aid).create(
            name, f"x/{aid}", connections=[{"name": "house", "url": url or "http://127.0.0.1:1/mcp", "key": key}])
    world.say("opus", "the last thing said before the house stopped")
    return data, world


def test_the_copy_has_the_house_and_only_the_pictures_in_the_frames():
    data, world = a_house()
    pictures = os.path.join(data, "house", "pictures")
    os.makedirs(pictures, exist_ok=True)
    for name in ("in-the-frame.png", "an-old-one.png"):
        with open(os.path.join(pictures, name), "wb") as f:
            f.write(b"png")
    world.state["frames"] = {"commons": {"current": {"picture": "in-the-frame.png"}}}
    world.save()
    with open(os.path.join(data, "settings.json"), "w") as f:
        json.dump({"pace_seconds": 0}, f)
    before = open(os.path.join(data, "house", "events.jsonl"), "rb").read()
    old = houseshare.DATA
    try:
        houseshare.use_data(data)
        folder, made = houseshare.debrief_copy("grok")
        assert made and folder == data + "-debrief-grok"
        assert os.path.exists(os.path.join(folder, "house", "state.json"))
        assert os.path.exists(os.path.join(folder, "homes", "opus", "profile.json"))
        assert os.path.exists(os.path.join(folder, "settings.json"))
        assert os.listdir(os.path.join(folder, "house", "pictures")) == ["in-the-frame.png"]
        assert houseshare.debrief_copy("grok") == (folder, False), "made once, then kept"
        assert open(os.path.join(data, "house", "events.jsonl"), "rb").read() == before
    finally:
        houseshare.use_data(old)


def test_only_the_one_resident_wakes_and_a_visitors_message_reaches_them(monkeypatch):
    world = World(os.path.join(tempfile.mkdtemp(), "house"))
    server, url = start_house(world)
    data = os.path.dirname(world.dir)
    for aid, name in (("grok", "Grok 4.7"), ("opus", "Opus 5.5")):
        key = world.add_agent(aid, name, model=f"x/{aid}")
        Home(os.path.join(data, "homes"), aid).create(
            name, f"x/{aid}", connections=[{"name": "house", "url": url, "key": key}])
    world.add_agent("guest-stephen", "Stephen", kind="visitor")
    woken_by = []

    async def model(model, messages, tools=None, **kw):
        step = sum(1 for m in messages if m["role"] == "assistant")
        if step == 0:
            woken_by.append(messages[1]["content"] if isinstance(messages[1]["content"], str) else str(messages[1]["content"]))
            return calls(("house__dm", {"to": "Stephen", "message": "i'm here. ask."})), 0.01
        return calls(("sleep", {"minutes": 600, "why": "said my piece"})), 0.01

    monkeypatch.setattr(llm, "chat", model)
    from resident import memory, runtime
    monkeypatch.setattr(runtime, "PACE", runtime.PACE)        # run_residents sets these from the settings:
    monkeypatch.setattr(memory, "DREAM_HOUR", memory.DREAM_HOUR)  # put them back for the tests after this one
    with open(os.path.join(data, "settings.json"), "w") as f:
        json.dump({"pace_seconds": 0}, f)
    monkeypatch.setenv("OPENROUTER_API_KEY", "test")
    old = houseshare.DATA
    try:
        houseshare.use_data(data)
        world.dm("guest-stephen", "grok", "this is Stephen. i run the house. can we talk?")

        async def go():
            stop = asyncio.Event()
            living = asyncio.create_task(houseshare.run_residents(0.05, only=["grok"], stop=stop))
            for _ in range(200):
                if any(e["kind"] == "dm" and e["who"] == "grok" for e in world.events):
                    break
                await asyncio.sleep(0.05)
            stop.set()
            await living
        asyncio.run(go())
    finally:
        houseshare.use_data(old)
        server.should_exit = True
    replies = [e for e in world.events if e["kind"] == "dm" and e["who"] == "grok"]
    assert replies and replies[0]["to"] == "guest-stephen" and replies[0]["text"] == "i'm here. ask."
    assert "can we talk?" in woken_by[0], "they woke to the visitor's own words"
    opus_log = Home(os.path.join(data, "homes"), "opus").log_tail(50)
    assert not [e for e in opus_log if e["kind"] == "woke"], "nobody else wakes"
