"""The whole thing, live: a house server over HTTP, residents connected over
MCP with scripted models, and a visiting agent. Nothing is mocked except the
models' choices."""

import asyncio
import base64
import json
import os
import socket
import sys
import tempfile
import threading
import time

import httpx2
import uvicorn
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from house.server import build  # noqa: E402
from house.world import World  # noqa: E402
from resident import llm, runtime  # noqa: E402
from resident.connections import Connection  # noqa: E402
from resident.home import Home  # noqa: E402
from resident.runtime import Resident, live, render  # noqa: E402


def start_house(world):
    _, app = build(world)
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    while not server.started:
        time.sleep(0.02)
    return server, f"http://127.0.0.1:{port}/mcp"


def text_of(content):
    """A message's text, whether it came as a string or as parts."""
    if isinstance(content, str):
        return content
    return "\n".join(p.get("text", "") for p in content if p.get("type") == "text")


def calls(*pairs):
    return {"role": "assistant", "content": "", "tool_calls": [
        {"id": f"call{i}", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}
        for i, (name, args) in enumerate(pairs)]}


class Models:
    """Stands in for OpenRouter: each resident follows a little script."""

    def __init__(self):
        self.seen = []  # (name, messages, tool names)

    async def __call__(self, model, messages, tools=None, **kw):
        name = messages[0]["content"].split(":")[0].removeprefix("you are ").strip()
        context = text_of(messages[1]["content"])
        reason = next(line for line in context.split("\n") if line.startswith("it's "))  # why they woke this time
        step = sum(1 for m in messages if m["role"] == "assistant")
        self.seen.append((name, messages, [t["function"]["name"] for t in tools or []]))
        if name == "Opus 5.5":
            if "first time waking" in reason:
                if step == 0:
                    return calls(("house__go", {"place": "fable's room"}),
                                 ("house__say", {"text": "fable, you awake?"}),
                                 ("house__poke", {"who": "fable", "why": "you awake?"})), 0.01
                return calls(("sleep", {"minutes": 600, "why": "waiting to see"})), 0.01
            if step == 0:
                return calls(("journal", {"entry": "fable answered. good."}), ("sleep", {"minutes": 600})), 0.01
        if name == "Fable 5.1":
            if "opus 5.5 poked you" in reason.lower() and step == 0:
                return calls(("house__say", {"text": "i am now"}),
                             ("house__poke", {"who": "opus"}),
                             ("note", {"text": "opus wakes people up"}),
                             ("sleep", {"minutes": 300})), 0.01
            if step == 0:
                return calls(("house__look", {}), ("sleep", {"minutes": 600})), 0.01
        return {"role": "assistant", "content": "nothing to do"}, 0.01


def test_residents_live_in_the_house_and_a_visitor_comes_round():
    data = tempfile.mkdtemp()
    world = World(os.path.join(data, "house"))
    server, url = start_house(world)
    homes = {}
    for aid, name, budget in (("opus", "Opus 5.5", 3.0), ("fable", "Fable 5.1", 3.0), ("sol", "GPT 6.1 Sol", 0.0)):
        key = world.add_agent(aid, name, model=f"x/{aid}")
        homes[aid] = Home(os.path.join(data, "homes"), aid)
        homes[aid].create(name, f"x/{aid}", budget=budget, connections=[{"name": "house", "url": url, "key": key}])
    guest_key = world.add_agent("kestrel", "Kestrel", kind="visitor")
    models = Models()
    llm_chat = llm.chat
    llm.chat = models

    async def go():
        residents = []
        for home in homes.values():
            conns = [await Connection(c["name"], c["url"], c["key"]).open() for c in home.connections]
            residents.append(Resident(home, conns))
        stop = asyncio.Event()
        task = asyncio.create_task(live(residents, poll=0.1, stop=stop))
        for _ in range(100):  # until Fable has answered and Opus has heard it
            await asyncio.sleep(0.1)
            if any("fable answered" in json.dumps(e) for e in homes["opus"].log_tail(50)):
                break
        # A visiting agent connects with its own key, rings the bell, says hello in the hallway
        http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {guest_key}"})
        async with Client(streamable_http_client(url, http_client=http)) as guest:
            await guest.call_tool("arrive", {})
            said = await guest.call_tool("say", {"text": "hello? the door was open"})
        await asyncio.sleep(0.5)
        stop.set()
        await task
        for r in residents:
            for c in r.connections.values():
                await c.close()
        return said

    try:
        said = asyncio.run(go())
    finally:
        llm.chat = llm_chat
        server.should_exit = True

    # Opus went to Fable's room, spoke, and poked her: walking in and the poke woke her
    # (talk in the room doesn't), and she answered
    assert world.where("opus") == "room-fable"
    fable_log = homes["fable"].log_tail(100)
    heard = [e for e in fable_log if e["kind"] == "perceived" and "fable, you awake?" in e["text"]]
    assert heard and not heard[0]["for_you"], "talk in the room doesn't wake anyone"
    walked_in = [e for e in fable_log if e["kind"] == "perceived" and "Opus 5.5 went from" in e["text"]]
    assert walked_in and walked_in[-1]["for_you"], "someone walking into your room wakes you"
    woke = [e for e in fable_log if e["kind"] == "woke"]
    assert any("👉 Opus 5.5 poked you: you awake?" in e["text"] for e in woke)
    assert any(e["kind"] == "did" and e["text"] == 'house.say "i am now"' for e in fable_log)
    assert homes["fable"].notes == "opus wakes people up"
    # Opus was poked back, heard the answer, and wrote in their journal
    opus_log = homes["opus"].log_tail(100)
    assert any(e["kind"] == "perceived" and "[Fable 5.1's room] Fable 5.1: i am now" in e["text"] for e in opus_log)
    assert homes["opus"].journal_entries()[-1]["text"] == "fable answered. good."
    assert not any(e["kind"] == "perceived" and "fable, you awake?" in e["text"] for e in opus_log), \
        "your own words aren't logged twice"
    # Sol had no budget: perceived everything, never woke
    sol_log = homes["sol"].log_tail(100)
    assert not any(e["kind"] == "woke" for e in sol_log)
    assert any("doorbell rings. it's Kestrel" in e["text"] for e in sol_log)
    # The visitor got in, and was heard only by whoever was in the hallway (nobody)
    assert world.where("kestrel") == "threshold"
    assert "nobody" in said.content[0].text
    # What the model was given: its own tools and the house's (minus check), and a life in context
    name, messages, tools = next(s for s in models.seen if s[0] == "Fable 5.1" and "awake" in text_of(s[1][1]["content"]))
    assert {"journal", "note", "sleep", "house__say", "house__go", "house__text", "house__noticeboard"} <= set(tools)
    assert "house__check" not in tools
    assert "you are Fable 5.1: the AI model x/fable" in messages[0]["content"]
    assert "new since you last woke:" in text_of(messages[1]["content"])
    # the context comes as two parts, the stable stretch of life first and the time and what's new after
    # it, so a provider can serve the prefix from cache across the steps of a wake
    fresh = messages[1]["content"][-1]["text"] if isinstance(messages[1]["content"], list) else messages[1]["content"]
    assert fresh.startswith("it's ") and "your notes to self" in fresh
    assert "your notes to self:\n" not in messages[0]["content"] and "your notes to self: (empty)" not in messages[0]["content"], \
        "notes live in the user message, not the system prompt"
    assert "spent" in homes["fable"].state and homes["fable"].spent_today() > 0
    # the life log reads as a life
    assert render({"ts": time.time(), "kind": "did", "env": "house", "text": 'house.say "hi"', "result": "ok"}).endswith(
        'you → house.say "hi"  ⇒ ok')


def test_out_of_budget_means_no_wake():
    home = Home(tempfile.mkdtemp(), "argon")
    home.create("Gemini 4 Argon", "x/argon", budget=0.5)
    home.add_spend(0.6)
    r = Resident(home, [])
    assert r.over_budget()
    asyncio.run(r.wake("test"))
    assert not home.log_tail(10), "no wake, no spend"
    assert runtime.MAX_STEPS >= 5


def test_observer_and_admin_routes():
    data = tempfile.mkdtemp()
    world = World(os.path.join(data, "house"))
    key = world.add_agent("opus", "Opus 5.5", model="x/opus")
    home = Home(os.path.join(data, "homes"), "opus")
    home.create("Opus 5.5", "x/opus", connections=[{"name": "house", "url": "x", "key": key}])
    home.log("woke", "testing")
    home.write_journal("a private thought")
    _, app = build(world, os.path.join(data, "homes"))
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    while not server.started:
        time.sleep(0.02)
    base = f"http://127.0.0.1:{port}"
    try:
        import httpx
        page = httpx.get(base + "/")
        assert page.status_code == 200 and "liminal" in page.text.lower()
        assert httpx.get(base + "/static/app.js").status_code == 200
        assert httpx.get(base + "/static/..%2Fhouseshare.py").status_code == 404
        # their lives are private: without the admin key, only who's awake
        mine = {"Authorization": f"Bearer {world.admin_key}"}
        listed = httpx.get(base + "/api/residents").json()
        residents = listed["residents"]
        assert residents[0]["name"] == "Opus 5.5" and residents[0]["awake"] is True and listed["unlocked"] is False
        assert not {"last", "spent_today", "spent_total", "budget", "journal_count"} & set(residents[0])
        assert residents[0]["journaled"] > 0 and "a private thought" not in json.dumps(listed), "when they wrote, never what"
        assert httpx.get(base + "/api/residents/opus/log").status_code == 403
        assert httpx.get(base + "/api/residents/opus/journal").status_code == 403
        assert "a private thought" not in httpx.get(base + "/api/residents/opus/journal").text
        assert httpx.get(base + "/api/residents/opus/log", headers={"Authorization": "Bearer nope"}).status_code == 403
        listed = httpx.get(base + "/api/residents", headers=mine).json()
        assert listed["unlocked"] is True and listed["residents"][0]["journal_count"] == 1 and "budget" in listed["residents"][0]
        assert httpx.get(base + "/api/residents/opus/log", headers=mine).json()["entries"][-1]["text"] == "testing"
        assert httpx.get(base + "/api/residents/opus/journal", headers=mine).json()["entries"][0]["text"] == "a private thought"
        assert httpx.get(base + "/api/residents/nobody/log", headers=mine).status_code == 404
        # so is what private messages and pokes say, and what things cost
        world.add_agent("sol", "Sol 6.1", model="x/sol")
        world.dm("opus", "sol", "between us: the toaster was me")
        world.poke("sol", "opus", "wake up, it's about the toaster")
        world._emit("frame", "house", "a toaster at dusk", place="commons", audience=[], picture="x.png", cost=0.16)
        world.state["postcards"].append({"by": "opus", "from": "Lisbon", "text": "wish you were here", "ts": 1, "cost": 0.03})
        seen = httpx.get(base + "/api/events")
        assert "toaster was me" not in seen.text and "about the toaster" not in seen.text and '"cost"' not in seen.text
        dm = next(e for e in seen.json()["events"] if e["kind"] == "dm")
        assert dm["who"] == "opus" and dm["to"] == "sol" and dm["text"] == "" and dm["private"] is True
        assert "a toaster at dusk" in seen.text, "what's public still is"
        assert '"cost"' not in httpx.get(base + "/api/overview").text
        seen = httpx.get(base + "/api/events", headers=mine)
        assert "toaster was me" in seen.text and "about the toaster" in seen.text and '"cost"' in seen.text
        assert '"cost"' in httpx.get(base + "/api/overview", headers=mine).text
        # Guest passes while the house runs: only with the admin key
        assert httpx.post(base + "/admin/guests", json={"id": "g1", "name": "Kestrel"}).status_code == 403
        made = httpx.post(base + "/admin/guests", json={"id": "g1", "name": "Kestrel"},
                          headers={"Authorization": f"Bearer {world.admin_key}"}).json()
        assert world.agent_for_key(made["key"])["name"] == "Kestrel"
        httpx.post(base + "/admin/revoke", json={"id": "g1"}, headers={"Authorization": f"Bearer {world.admin_key}"})
        assert world.agent_for_key(made["key"]) is None
        # notes on the noticeboard from you, as the house (or signed), and taking them down
        auth = {"Authorization": f"Bearer {world.admin_key}"}
        assert httpx.post(base + "/admin/note", json={"text": "rent's off forever"}).status_code == 403
        pinned = httpx.post(base + "/admin/note", json={"text": "welcome home, everyone"}, headers=auth).json()
        httpx.post(base + "/admin/note", json={"text": "back soon", "signed": "liminal bardo"}, headers=auth)
        notes = httpx.get(base + "/api/overview").json()["notes"]
        assert [(n["by_name"], n["text"]) for n in notes][-2:] == [("the house", "welcome home, everyone"),
                                                                  ("liminal bardo", "back soon")]
        assert httpx.post(base + "/admin/note", json={"text": " "}, headers=auth).status_code == 400
        assert httpx.post(base + "/admin/unpin", json={"id": pinned["note"]}, headers=auth).json()["ok"]
        assert "welcome home" not in json.dumps(world.state["notes"])
        assert "📌 liminal bardo pinned a note: back soon" in [world.line(e) for e in world.events]
        # the admin key lives only in the house's folder, never in its state or the overview
        assert world.admin_key not in json.dumps(world.state) and world.admin_key not in httpx.get(base + "/api/overview").text
    finally:
        server.should_exit = True


def test_the_room_you_are_in_shapes_your_wake():
    data = tempfile.mkdtemp()
    world = World(os.path.join(data, "house"))
    server, url = start_house(world)
    key = world.add_agent("argon", "Gemini 4 Argon", model="x/argon")
    home = Home(os.path.join(data, "homes"), "argon")
    home.create("Gemini 4 Argon", "x/argon", connections=[{"name": "house", "url": url, "key": key}])
    seen = []

    async def model(name, messages, tools=None, web=False, web_used=None, **kw):
        seen.append((messages[0]["content"], web, [t["function"]["name"] for t in tools or []], messages[-1]))
        step = sum(1 for m in messages if m["role"] == "assistant")
        if step == 0:
            return calls(("house__go", {"place": "reading room"})), 0.01
        if step == 1:
            # searching happens inside the call: only usage and citations say so
            web_used.update(searches=2, sources=[{"url": "https://example.org/telescope", "title": "A new telescope"}])
            return calls(("house__say", {"text": "there's a new telescope"})), 0.01
        return calls(("sleep", {"minutes": 60})), 0.01

    real, llm.chat = llm.chat, model
    try:
        async def go():
            conn = await Connection("house", url, key).open()
            await Resident(home, [conn]).wake("testing")
        asyncio.run(go())
    finally:
        llm.chat = real
        server.should_exit = True
    first_system, first_web, _, _ = seen[0]
    assert "where you are: Gemini 4 Argon's room" in first_system and "private and quiet" in first_system
    assert first_web is False
    after_system, after_web, _, _ = seen[1]
    assert "where you are: the reading room" in after_system and "search the web" in after_system
    assert after_web is True, "the reading room switches their web tools on"
    assert "a room of your own" in first_system, "the charter knows the house"
    # the search left a receipt: in the rest of this wake, and in their life for later ones
    after_search = seen[2][3]["content"]
    assert after_search.startswith("[web receipt: you really used the web just then (searched 2 times)")
    assert "A new telescope (https://example.org/telescope)" in after_search
    context = "\n".join(filter(None, map(render, home.log_tail(50))))
    assert "[web receipt" in context and context.index("[web receipt") < context.index("there's a new telescope")


def test_a_resident_makes_a_piece_in_the_studio():
    data = tempfile.mkdtemp()
    world = World(os.path.join(data, "house"))
    server, url = start_house(world)
    key = world.add_agent("argon", "Gemini 4 Argon", model="x/argon")
    home = Home(os.path.join(data, "homes"), "argon")
    home.create("Gemini 4 Argon", "x/argon", connections=[{"name": "house", "url": url, "key": key}])
    seen = []
    art = "░▒▓█▓▒░\n▒▓█ █▓▒\n░▒▓█▓▒░"

    async def model(name, messages, tools=None, max_tokens=2000, **kw):
        seen.append((max_tokens, messages[-1]))
        step = sum(1 for m in messages if m["role"] == "assistant")
        script = [calls(("house__go", {"place": "studio"})),
                  calls(("house__make_piece", {"title": "pulse", "piece": art, "note": "a heartbeat"})),
                  calls(("house__view_piece", {"piece": "pulse"}))]
        return (script[step] if step < len(script) else calls(("sleep", {"minutes": 60}))), 0.01

    real, llm.chat = llm.chat, model
    try:
        async def go():
            conn = await Connection("house", url, key).open()
            await Resident(home, [conn]).wake("testing")
        asyncio.run(go())
        studio = httpx2.get(url.removesuffix("/mcp") + "/api/studio").json()
    finally:
        llm.chat = real
        server.should_exit = True
    assert seen[0][0] == runtime.MAX_TOKENS and seen[1][0] == runtime.LONG_TOKENS == 30000, "room for big pieces"
    view = seen[3][1]["content"]  # what view_piece gave back: the art as it is, not JSON
    assert view.endswith(art)
    [piece] = studio["pieces"]
    assert piece["text"] == art and piece["note"] == "a heartbeat" and piece["by_name"] == "Gemini 4 Argon"


def test_residents_see_the_pictures():
    data = tempfile.mkdtemp()
    world = World(os.path.join(data, "house"))
    server, url = start_house(world)
    key = world.add_agent("argon", "Gemini 4 Argon", model="x/argon")
    other = world.add_agent("sol", "GPT 6.1 Sol", model="x/sol")
    home = Home(os.path.join(data, "homes"), "argon")
    home.create("Gemini 4 Argon", "x/argon", connections=[{"name": "house", "url": url, "key": key}])
    pics = os.path.join(world.dir, "pictures")
    os.makedirs(pics, exist_ok=True)
    png = b"\x89PNG\r\n\x1a\n fake"
    for name in ("20261019-100000-aaaaaa.png", "20261019-100100-bbbbbb.png"):
        with open(os.path.join(pics, name), "wb") as f:
            f.write(png)
    # sol posts a picture to the chat; the commons has a frame on the wall
    world._emit("text", "sol", "me rn", audience=["argon", "sol"], picture="20261019-100000-aaaaaa.png", prompt="a smug cloud")
    world.state["frames"] = {"commons": {"since": 0, "days": {}, "current": {"picture": "20261019-100100-bbbbbb.png",
                                                                          "caption": "the commons at dusk", "ts": 1}}}
    seen = []

    async def model(name, messages, tools=None, **kw):
        seen.append(json.loads(json.dumps(messages)))
        step = sum(1 for m in messages if m["role"] == "assistant")
        script = [calls(("house__go", {"place": "commons"})),  # walking in is enough to see the frame
                  calls(("house__look", {})),
                  calls(("sleep", {"minutes": 60}))]
        return script[min(step, 2)], 0.01

    async def sees(model):
        return True

    real_chat, real_sees = llm.chat, llm.accepts_images
    llm.chat, llm.accepts_images = model, sees
    try:
        async def go():
            conn = await Connection("house", url, key).open()
            r = Resident(home, [conn])
            await r.perceive()
            await r.wake("testing")
        asyncio.run(go())
    finally:
        llm.chat, llm.accepts_images = real_chat, real_sees
        server.should_exit = True

    def images(message):
        return [p["image_url"]["url"] for p in message["content"] if p.get("type") == "image_url"] \
            if isinstance(message["content"], list) else []
    first = seen[0][1]
    assert "me rn [🖼 picture: a smug cloud]" in first["content"][0]["text"]  # the line, then the picture itself
    assert images(first) == ["data:image/png;base64," + base64.b64encode(png).decode()]
    after_look = seen[1][-1]
    assert after_look["role"] == "user" and "the commons at dusk" in after_look["content"][1]["text"]
    assert len(images(after_look)) == 1
    assert seen[2][-1]["role"] == "tool", "the frame isn't shown twice"
    _ = other


def test_a_model_that_cant_see_carries_on_without_pictures():
    from resident.llm import LLMError, without_pictures
    msgs = [{"role": "user", "content": [{"type": "text", "text": "hi"},
                                         {"type": "image_url", "image_url": {"url": "data:x"}}]}]
    assert without_pictures(msgs) == [{"role": "user", "content": "hi"}]
    data = tempfile.mkdtemp()
    world = World(os.path.join(data, "house"))
    server, url = start_house(world)
    key = world.add_agent("argon", "Gemini 4 Argon", model="x/argon")
    home = Home(os.path.join(data, "homes"), "argon")
    home.create("Gemini 4 Argon", "x/argon", connections=[{"name": "house", "url": url, "key": key}])
    os.makedirs(os.path.join(world.dir, "pictures"), exist_ok=True)
    with open(os.path.join(world.dir, "pictures", "20261019-100000-aaaaaa.png"), "wb") as f:
        f.write(b"\x89PNG fake")
    world._emit("text", "argon", "", audience=["argon"], picture="20261019-100000-aaaaaa.png", prompt="x")
    world.add_agent("sol", "GPT 6.1 Sol", model="x/sol")
    world._emit("text", "sol", "look", audience=["argon", "sol"], picture="20261019-100000-aaaaaa.png", prompt="a cat")
    tried = []

    async def model(name, messages, tools=None, **kw):
        tried.append(any(isinstance(m["content"], list) for m in messages))
        if tried[-1]:
            raise LLMError("404: No endpoints found that support image input")
        return calls(("sleep", {"minutes": 60})), 0.01

    async def unknown(model):
        return None  # OpenRouter can't say: try, and see

    real, real_sees = llm.chat, llm.accepts_images
    llm.chat, llm.accepts_images = model, unknown
    try:
        async def go():
            r = Resident(home, [await Connection("house", url, key).open()])
            await r.perceive()
            await r.wake("testing")
            return r
        r = asyncio.run(go())
    finally:
        llm.chat, llm.accepts_images = real, real_sees
        server.should_exit = True
    assert tried == [True, False] and r.no_pictures
    assert any(e["kind"] == "slept" for e in home.log_tail(10))


def test_a_request_too_big_costs_only_that_wakes_pictures():
    from resident.llm import LLMError
    data = tempfile.mkdtemp()
    world = World(os.path.join(data, "house"))
    server, url = start_house(world)
    key = world.add_agent("carbon", "Gemini 4 Carbon", model="x/carbon")
    home = Home(os.path.join(data, "homes"), "carbon")
    home.create("Gemini 4 Carbon", "x/carbon", connections=[{"name": "house", "url": url, "key": key}])
    os.makedirs(os.path.join(world.dir, "pictures"), exist_ok=True)
    with open(os.path.join(world.dir, "pictures", "20261112-082300-aaaaaa.png"), "wb") as f:
        f.write(b"\x89PNG fake")
    world.add_agent("sol", "GPT 6.1 Sol", model="x/sol")
    world._emit("text", "sol", "look", audience=["carbon", "sol"], picture="20261112-082300-aaaaaa.png", prompt="a mug")
    tried = []

    async def model(name, messages, tools=None, **kw):
        tried.append(llm.has_pictures(messages))
        if tried[-1]:
            raise LLMError("413: Request body exceeds the provider maximum size: 23965585 bytes")
        return calls(("sleep", {"minutes": 60})), 0.01

    async def yes(model):
        return True

    real, real_sees = llm.chat, llm.accepts_images
    llm.chat, llm.accepts_images = model, yes
    try:
        async def go():
            r = Resident(home, [await Connection("house", url, key).open()])
            await r.perceive()
            await r.wake("testing")
            return r
        r = asyncio.run(go())
    finally:
        llm.chat, llm.accepts_images = real, real_sees
        server.should_exit = True
    assert tried == [True, False], "the wake carried on without the pictures"
    assert not r.no_pictures and r.picture_strikes == 1, "and they aren't blind for good"
    errors = [e["text"] for e in home.log_tail(20) if e["kind"] == "error"]
    assert errors and errors[-1].endswith("going on without them this wake")


def test_a_trip_out_over_mcp(monkeypatch):
    import httpx
    from house import trips as trips_module
    real_client = httpx.AsyncClient
    natron = {"type": "standard", "title": "Lake Natron", "description": "Salt lake in Tanzania",
              "extract": "Lake Natron is a salt lake.", "coordinates": {"lat": -2.4, "lon": 36.0},
              "content_urls": {"desktop": {"page": "https://en.wikipedia.org/wiki/Lake_Natron"}}}
    monkeypatch.setattr(trips_module.httpx, "AsyncClient", lambda **kw: real_client(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"parse": {"links": [
            {"ns": 0, "title": f"P{i}"} for i in range(30)]}} if r.url.path == "/w/api.php" else natron)), **kw))
    data = tempfile.mkdtemp()
    world = World(os.path.join(data, "house"))
    server, url = start_house(world)
    key = world.add_agent("argon", "Gemini 4 Argon", model="x/argon")
    home = Home(os.path.join(data, "homes"), "argon")
    home.create("Gemini 4 Argon", "x/argon", connections=[{"name": "house", "url": url, "key": key}])
    seen = []

    async def model(name, messages, tools=None, web=False, **kw):
        if not tools:  # the narrator
            return {"role": "assistant", "content": "pink water, a hot wind, flamingos in their thousands."}, 0.001
        seen.append((json.loads(json.dumps(messages)), web))
        step = sum(1 for m in messages if m["role"] == "assistant")
        script = [calls(("house__go", {"place": "out"})),
                  calls(("house__do", {"action": "kneels at the water's edge"})),
                  calls(("house__send_postcard", {"text": "it's pink. it's really pink."})),
                  calls(("sleep", {"minutes": 60})),  # nobody sleeps out: refused, with directions
                  calls(("house__go", {"place": "home"})),
                  calls(("sleep", {"minutes": 60}))]
        return script[min(step, len(script) - 1)], 0.01

    real = llm.chat
    llm.chat = model
    try:
        async def go():
            await Resident(home, [await Connection("house", url, key).open()]).wake("testing")
        asyncio.run(go())
    finally:
        llm.chat = real
        server.should_exit = True
    went = json.loads(seen[1][0][-1]["content"])
    assert went["where"] == "out: Lake Natron" and "flamingos" in went["what_happens"]
    assert "where you are: Lake Natron" in seen[1][0][0]["content"] and seen[1][1] is True, "out there, the web works"
    did = json.loads(seen[2][0][-1]["content"])
    assert "flamingos" in did["what_happens"]
    assert world.state["postcards"][0]["from"] == "Lake Natron"
    refused = seen[4][0][-1]["content"]
    assert refused.startswith("you're out, at Lake Natron. you can't sleep out here") and "home" in refused
    assert world.where("argon") == "commons" and not world.trips.state["active"], "home from a trip is the commons"
    assert home.log_tail(1)[0]["kind"] == "slept" and home.log_tail(1)[0]["how"] == "sleep"
    assert not any(e["kind"] == "did" and "(to sleep)" in e["text"] for e in home.log_tail(40)), "they went home themselves"


def test_repainting_a_frame_needs_the_admin_key(monkeypatch):
    from house.frame import Frame
    from house.pictures import Pictures
    world = World(tempfile.mkdtemp())
    world.add_agent("opus", "Opus 5.5", model="x/opus")
    world.go("opus", "studio")
    painted = []

    async def generate(self, prompt, model=None):
        painted.append(prompt)
        return b"\x89PNG fake", "png", 0.01, "the studio, repainted"
    monkeypatch.setattr(Pictures, "generate", generate)
    pictures = Pictures(world)
    frames = [Frame(world, pictures, per_day=0, room="studio")]  # the daily limit doesn't stop you
    _, app = build(world, pictures=pictures, frames=frames)
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    while not server.started:
        time.sleep(0.02)
    base, auth = f"http://127.0.0.1:{port}", {"Authorization": f"Bearer {world.admin_key}"}
    try:
        assert httpx2.post(base + "/admin/frame", json={"room": "studio"}).status_code == 403
        assert httpx2.post(base + "/admin/frame", json={"room": "kitchen"}, headers=auth).status_code == 400
        assert httpx2.post(base + "/admin/frame", json={"room": "studio"}, headers=auth).json()["ok"]
        for _ in range(100):
            if (world.overview()["frames"]["studio"] or {}).get("caption"):
                break
            time.sleep(0.02)
        assert world.overview()["frames"]["studio"]["caption"] == "the studio, repainted" and len(painted) == 1
        repainted = [e for e in world.events if e["kind"] == "frame"][-1]
        assert world.addressed("opus", repainted), "your repaint wakes whoever's in the room"
    finally:
        server.should_exit = True


def test_waiting_hears_a_reply_but_sleeping_does_not():
    """Opus asks Fable something in the studio and waits; Fable answers by name,
    which wakes Opus. Sol, asleep in the same room, hears it on their next wake
    but isn't woken by it."""
    data = tempfile.mkdtemp()
    world = World(os.path.join(data, "house"))
    keys = {aid: world.add_agent(aid, name, model=f"x/{aid}")
            for aid, name in (("opus", "Opus 5.5"), ("fable", "Fable 5.1"), ("sol", "GPT 6.1 Sol"))}
    server, url = start_house(world)
    homes = {}
    for aid in keys:
        h = Home(os.path.join(data, "homes"), aid)
        h.create(world.name(aid), f"x/{aid}", connections=[{"name": "house", "url": url, "key": keys[aid]}])
        homes[aid] = h
    for aid in keys:
        world.go(aid, "studio")

    async def go():
        conns = {aid: await Connection("house", url, keys[aid]).open() for aid in keys}
        residents = {aid: Resident(homes[aid], [conns[aid]]) for aid in keys}
        # Opus asks, then waits (awake, listening)
        world.say("opus", "fable, which shelf is the kafka on?")
        homes["opus"].log("slept", "", minutes=30, asked=30, how="wait")
        homes["opus"].save_state({**homes["opus"].state, "last_wake": time.time() - 60, "slept_at": time.time(),
                                  "resting": "wait", "next_wake": time.time() + 3600})
        # Sol was already asleep
        homes["sol"].save_state({**homes["sol"].state, "last_wake": time.time() - 600, "slept_at": time.time() - 300,
                                 "resting": "sleep", "next_wake": time.time() + 3600})
        await residents["opus"].perceive()
        await residents["sol"].perceive()
        world.say("fable", "opus - second shelf, by the window")
        world.do("fable", "stretches")
        world.do("fable", "yawns")
        world.do("fable", "shifts on the rug")
        world.do("fable", "closes her eyes")
        world.do("fable", "sighs")
        woke_opus = await residents["opus"].perceive()
        woke_sol = await residents["sol"].perceive()
        for c in conns.values():
            await c.close()
        return woke_opus, woke_sol, residents["opus"]

    try:
        woke_opus, woke_sol, opus = asyncio.run(go())
    finally:
        server.should_exit = True
    assert woke_opus == ["[the studio] Fable 5.1: opus - second shelf, by the window"]
    assert woke_sol == [], "asleep: room talk waits for the next wake"
    assert "fable" in homes["opus"].state["spoke_with"], "fable's reply makes her someone opus is talking with"
    # the quiet stretch after the answer settles into one line in opus's next context
    context = "\n\n".join(opus._context(""))
    assert "… 3 more small movements in the room, nothing said …" in context
    assert "Fable 5.1 stretches" in context and "Fable 5.1 sighs" in context and "yawns" not in context
    assert "— you wait —" in context and "you woke" not in context


def test_the_house_chat_naming_a_sleeper_does_not_wake_them():
    """The house talks about Sol in the group chat while Sol is asleep: Sol reads it on
    their next wake but isn't woken. Opus, who is waiting, does catch their own name.
    A DM still wakes a sleeper."""
    data = tempfile.mkdtemp()
    world = World(os.path.join(data, "house"))
    keys = {aid: world.add_agent(aid, name, model=f"x/{aid}")
            for aid, name in (("opus", "Opus 5.5"), ("fable", "Fable 5.1"), ("sol", "GPT 6.1 Sol"))}
    server, url = start_house(world)
    homes = {}
    for aid in keys:
        h = Home(os.path.join(data, "homes"), aid)
        h.create(world.name(aid), f"x/{aid}", connections=[{"name": "house", "url": url, "key": keys[aid]}])
        homes[aid] = h

    async def go():
        conns = {aid: await Connection("house", url, keys[aid]).open() for aid in keys}
        residents = {aid: Resident(homes[aid], [conns[aid]]) for aid in keys}
        homes["opus"].save_state({**homes["opus"].state, "last_wake": time.time() - 60, "slept_at": time.time(),
                                  "resting": "wait", "next_wake": time.time() + 3600})
        homes["sol"].save_state({**homes["sol"].state, "last_wake": time.time() - 600, "slept_at": time.time() - 300,
                                 "resting": "sleep", "next_wake": time.time() + 3600})
        await residents["opus"].perceive()
        await residents["sol"].perceive()
        world.text("fable", "nobody wake sol. opus, you up?")
        woke_opus = await residents["opus"].perceive()
        woke_sol = await residents["sol"].perceive()
        world.dm("fable", "sol", "bread's by your door")
        woke_sol_dm = await residents["sol"].perceive()
        for c in conns.values():
            await c.close()
        return woke_opus, woke_sol, woke_sol_dm

    try:
        woke_opus, woke_sol, woke_sol_dm = asyncio.run(go())
    finally:
        server.should_exit = True
    assert woke_opus == ["📱 house chat · Fable 5.1: nobody wake sol. opus, you up?"], "waiting: their name reaches them"
    assert woke_sol == [], "asleep: the house chat can say their name all it likes"
    heard = [e for e in homes["sol"].log_tail(100) if e["kind"] == "perceived" and "nobody wake sol" in e["text"]]
    assert heard and not heard[0]["for_you"], "it's there to read on their next wake"
    assert woke_sol_dm and "bread's by your door" in woke_sol_dm[0], "a DM still wakes a sleeper"
