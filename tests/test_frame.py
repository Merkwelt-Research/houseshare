"""The picture frame on the commons wall."""

import asyncio
import base64
import json

import httpx

from house import frame as frame_module
from house import pictures as pictures_module
from house.frame import Frame
from house.pictures import Pictures
from tests.test_world import house, lines

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")


def gpt_image(monkeypatch, asked):
    """Stands in for OpenRouter's image endpoints: /images (pure image models,
    GPT Image included) and chat completions with image output."""
    def handler(request):
        asked.append((request.url.path, json.loads(request.content)))
        if request.url.path.endswith("/images"):
            return httpx.Response(200, json={"data": [{
                "b64_json": base64.b64encode(PNG).decode(), "media_type": "image/png",
                "revised_prompt": "the commons at dusk, three of them arguing about a toaster"}], "usage": {"cost": 0.05}})
        url = "data:image/png;base64," + base64.b64encode(PNG).decode()
        return httpx.Response(200, json={"choices": [{"message": {
            "role": "assistant", "content": "the commons at dusk, three of them arguing about a toaster",
            "images": [{"type": "image_url", "image_url": {"url": url}}]}}], "usage": {"cost": 0.05}})
    real = httpx.AsyncClient
    monkeypatch.setattr(pictures_module.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(handler), **kw))


def test_the_frame_changes_every_so_often(monkeypatch):
    asked = []
    gpt_image(monkeypatch, asked)
    w, _ = house()
    for a in ("opus", "fable"):
        w.go(a, "commons")

    async def go():
        frame = Frame(w, Pictures(w), every=3)
        frame.loop = asyncio.get_running_loop()
        w.say("opus", "has anyone seen the toaster")
        w.say("fable", "we don't have a toaster")
        w.do("opus", "points at the wall")
        for _ in range(50):  # it paints in the background
            await asyncio.sleep(0.02)
            if any(e["kind"] == "frame" for e in w.events):
                break
        w.say("opus", "not again")  # the count starts over
        return frame
    frame = asyncio.run(go())
    [(path, body)] = asked
    assert path == "/api/v1/images" and body["model"] == "openai/gpt-image-2.6-flare"
    prompt = body["prompt"]
    assert "who's in the commons now: Opus 5.5, Fable 5.1" in prompt
    assert "Fable 5.1: we don't have a toaster" in prompt and "Opus 5.5 points at the wall" in prompt
    # whoever's in the commons sees it change, nobody's woken, and it's on the wall when they look
    seen = lines(w, "fable")
    assert "[the commons] the picture in the frame on the wall changes, painted by GPT Image 2.6 Flare: the commons at dusk, three of them arguing about a toaster" in seen
    assert not any(w.addressed("fable", e) for e in w.events if e["kind"] == "frame")
    assert "the commons at dusk" in w.look("fable")["on_the_wall"]
    assert "on_the_wall" not in w.look("sol")  # sol's in their own room
    assert w.overview()["frames"]["commons"]["picture"].endswith(".png")
    assert frame.state["since"] == 1 and frame.drawn_today() == 1


def test_the_frame_keeps_to_its_daily_limit(monkeypatch):
    asked = []
    gpt_image(monkeypatch, asked)
    w, _ = house()
    frame = Frame(w, Pictures(w), per_day=1)
    assert asyncio.run(frame.change())
    assert asyncio.run(frame.change()) is None
    assert len(asked) == 1


def test_pure_image_models_still_go_to_the_images_endpoint(monkeypatch):
    asked = []

    def handler(request):
        asked.append(request.url.path)
        return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(PNG).decode()}], "usage": {"cost": 0.01}})
    real = httpx.AsyncClient
    monkeypatch.setattr(pictures_module.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    w, _ = house()
    raw, ext, cost, caption = asyncio.run(Pictures(w).generate("a cat", "qwen/qwen-image-2.1-turbo"))
    assert asked == ["/api/v1/images"] and raw == PNG and ext == "png" and caption == ""


def test_an_empty_frame_is_painted_when_the_house_opens(monkeypatch):
    asked = []
    gpt_image(monkeypatch, asked)
    w, _ = house()
    w.go("opus", "commons")
    for i in range(3):
        w.say("opus", f"line {i}")

    async def go(every):
        frame = Frame(w, Pictures(w), every=every)
        started = frame.start(asyncio.get_running_loop())
        if started:
            await asyncio.wrap_future(started)
        return started
    assert asyncio.run(go(every=4)) is None and not asked, "not enough talk yet"
    assert asyncio.run(go(every=3)) and len(asked) == 1, "a frame's worth of talk and no picture: paint one"
    assert w.overview()["frames"]["commons"]["picture"]
    assert asyncio.run(go(every=3)) is None and len(asked) == 1, "there's a picture now: wait for the next 3"


def test_the_count_starts_again_when_the_picture_goes_up(monkeypatch):
    asked = []
    gpt_image(monkeypatch, asked)
    w, _ = house()
    w.go("opus", "commons")

    async def go():
        frame = Frame(w, Pictures(w), every=4)
        frame.loop = asyncio.get_running_loop()
        for i in range(4):
            w.say("opus", f"line {i}")       # the 4th sets it painting...
        assert frame.drawing
        for i in range(3):
            w.say("opus", f"meanwhile {i}")  # ...and this is said while it paints
        while frame.drawing:
            await asyncio.sleep(0.01)
        assert frame.state["since"] == 0, "talk during the painting doesn't count towards the next"
        for i in range(3):
            w.say("opus", f"after {i}")
        await asyncio.sleep(0.05)
        assert len(asked) == 1, "three after it went up: not yet"
        w.say("opus", "fourth")
        while frame.drawing or len(asked) < 2:
            await asyncio.sleep(0.01)
    asyncio.run(go())
    assert len(asked) == 2


def twice(w):
    """Two paintings of the commons, one after the other."""
    async def go():
        frame = Frame(w, Pictures(w), every=2)
        frame.loop = asyncio.get_running_loop()
        for i in range(4):
            w.say("opus", f"line {i}")
            while frame.drawing:
                await asyncio.sleep(0.01)
    asyncio.run(go())


def test_the_painter_isnt_shown_its_last_picture():
    assert frame_module.SHOW_LAST is False, "off: shown the last one, it kept painting pictures too like it"


def test_the_painter_paints_without_its_last_picture_in_view(monkeypatch):
    asked = []
    gpt_image(monkeypatch, asked)
    w, _ = house()
    w.go("opus", "commons")
    twice(w)
    (_, first), (_, second) = asked
    assert "input_references" not in second and "attached" not in second["prompt"] and "line 3" in second["prompt"]


def test_the_painter_can_be_shown_the_picture_hanging_now(monkeypatch):
    monkeypatch.setattr(frame_module, "SHOW_LAST", True)  # still there to turn back on
    asked = []
    gpt_image(monkeypatch, asked)
    w, _ = house()
    w.go("opus", "commons")
    twice(w)
    (_, first), (_, second) = asked
    assert "input_references" not in first and "attached" not in first["prompt"], "nothing hanging yet"
    [shown] = second["input_references"]
    assert shown["type"] == "image_url" and shown["image_url"]["url"].startswith("data:image/")
    assert "paint something else" in second["prompt"] and "line 3" in second["prompt"]


def test_a_painter_that_wont_take_a_reference_paints_without(monkeypatch):
    monkeypatch.setattr(frame_module, "SHOW_LAST", True)
    asked = []

    def handler(request):
        body = json.loads(request.content)
        asked.append(bool(body.get("input_references")))
        if asked[-1]:
            return httpx.Response(400, json={"error": {"message": "input_references is not supported by this endpoint"}})
        return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(PNG).decode(), "media_type": "image/png"}],
                                         "usage": {"cost": 0.05}})
    real = httpx.AsyncClient
    monkeypatch.setattr(pictures_module.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    w, _ = house()
    w.go("opus", "commons")
    twice(w)
    assert asked == [False, True, False], "the second one is tried with the last picture, then without"
    assert sum(1 for e in w.events if e["kind"] == "frame") == 2


def test_by_the_clock_a_frame_changes_three_times_a_day(monkeypatch):
    asked = []
    gpt_image(monkeypatch, asked)
    w, clock = house(when=(2026, 11, 12, 9, 0))  # a Thursday morning
    w.go("opus", "commons")

    async def go():
        frame = Frame(w, Pictures(w), times=["11:00", "14:00"])
        frame.loop = asyncio.get_running_loop()

        async def painted():
            while frame.drawing:
                await asyncio.sleep(0.01)
        w.say("opus", "nine o'clock toast")     # the first stirring: no day before to paint
        await painted()
        assert asked == []
        for i in range(11):                     # once the room warms up (12th event), inaugural Day-1 paint fires
            w.say("opus", f"warmup {i}")
        await painted()
        assert len(asked) == 1 and "nine o'clock toast" in asked[0][1]["prompt"]
        assert "(Thursday, 9am)" in asked[0][1]["prompt"]
        for i in range(200):                    # after the inaugural paint, nothing changes it until 11:00
            w.say("opus", f"chatter {i}")
        frame.tick()
        await painted()
        assert len(asked) == 1
        clock.hours(2)                          # 11:00
        frame.tick()
        await painted()
        assert len(asked) == 2 and "chatter 0" in asked[1][1]["prompt"]
        frame.tick()
        await painted()
        assert len(asked) == 2, "once at eleven"
        clock.hours(1)
        w.say("opus", "after eleven")
        clock.hours(2)                          # 14:00
        frame.tick()
        await painted()
        assert len(asked) == 3
        assert "after eleven" in asked[2][1]["prompt"] and "nine o'clock toast" not in asked[2][1]["prompt"]
        clock.hours(3)                          # 17:00: after the last of its times it waits for the morning
        w.say("opus", "evening line")
        frame.tick()
        await painted()
        assert len(asked) == 3
        clock.hours(15)                         # Friday, 08:00
        frame.tick()
        await painted()
        assert len(asked) == 3, "nobody's up yet"
        w.say("opus", "friday morning")
        await painted()
        assert len(asked) == 4
        whole = asked[3][1]["prompt"]
        assert all(said in whole for said in ("nine o'clock toast", "after eleven", "evening line"))
        assert "friday morning" not in whole, "the morning's picture is of the day before"
    asyncio.run(go())


def test_a_long_stretch_is_thinned_evenly_not_cut_short(monkeypatch):
    from house import frame as frame_module
    asked = []
    gpt_image(monkeypatch, asked)
    monkeypatch.setattr(frame_module, "STRETCH_CHARS", 2000)
    w, clock = house(when=(2026, 11, 12, 9, 0))
    w.go("opus", "commons")

    async def go():
        frame = Frame(w, Pictures(w), times=["11:00"], first_after=0)
        frame.loop = asyncio.get_running_loop()
        for i in range(300):
            w.say("opus", f"line number {i} of the morning, said at some length")
        clock.hours(2)
        frame.tick()
        while frame.drawing:
            await asyncio.sleep(0.01)
    asyncio.run(go())
    [(_, body)] = asked
    assert "line number 0 of" in body["prompt"] and len(body["prompt"]) < 4000
    assert any(f"line number {i} of" in body["prompt"] for i in range(280, 300)), "the end of the stretch is in it too"


def test_the_studio_has_a_frame_of_its_own(monkeypatch):
    asked = []
    gpt_image(monkeypatch, asked)
    w, _ = house()
    w.state["frame"] = {"since": 7, "current": {"picture": "old.png", "caption": "an old one", "ts": 1}, "days": {}}
    w.go("opus", "studio")
    w.go("fable", "commons")

    async def go():
        commons = Frame(w, Pictures(w), every=50)
        studio = Frame(w, Pictures(w), every=2, room="studio")
        for f in (commons, studio):
            f.loop = asyncio.get_running_loop()
        w.studio.make("opus", "Tide Tables", "~~~~~~\n ~~~~ \n  ~~")
        w.say("opus", "there. that's the sea.")
        while studio.drawing or not asked:
            await asyncio.sleep(0.01)
        return commons, studio
    commons, studio = asyncio.run(go())
    assert commons.state["current"]["caption"] == "an old one", "the commons' frame comes along from before"
    [(path, body)] = asked
    prompt = body["prompt"]
    assert "picture frame on the wall of the studio" in prompt and "who's in the studio now: Opus 5.5" in prompt
    assert "Opus 5.5 hung \"Tide Tables\" on the gallery wall" in prompt
    assert "~~~~" not in prompt, "the painter hears what was hung by its title; it isn't handed the piece"
    frames = w.overview()["frames"]
    assert frames["studio"]["picture"] and frames["commons"]["picture"] == "old.png"
    assert "[the studio] the picture in the frame on the wall changes" in "\n".join(lines(w, "opus"))
    assert not any(e["kind"] == "frame" for e in w.check("fable")), "the commons didn't see the studio's change"
    assert w.look("opus")["picture"] == f"/api/pictures/{frames['studio']['picture']}", "the studio's own frame"


def test_the_library_frame_goes_by_the_talk(monkeypatch):
    asked = []
    gpt_image(monkeypatch, asked)
    w, _ = house()
    w.go("fable", "library")
    w.go("opus", "library")
    w.library.publish("fable", "Notes on Salt", "the lake was pink")

    async def go():
        frame = Frame(w, Pictures(w), every=2, room="library")
        frame.loop = asyncio.get_running_loop()
        w.library.read("opus", "notes on salt")
        w.do("opus", "turns a page")
        assert frame.state["since"] == 0, "reading and doing don't move the library's frame"
        w.say("opus", "fable, the pink lake bit got me")
        w.say("fable", "it was really that colour")
        for _ in range(200):
            await asyncio.sleep(0.01)
            if asked and not frame.drawing:
                break
    asyncio.run(go())
    [(path, body)] = asked
    prompt = body["prompt"]
    assert "picture frame on the wall of the library" in prompt and "who's in the library now: Opus 5.5, Fable 5.1" in prompt
    assert "Opus 5.5: fable, the pink lake bit got me" in prompt and "turns a page" not in prompt and "reads" not in prompt
    assert w.overview()["frames"]["library"]["picture"]


def test_walking_in_you_see_the_frame():
    w, _ = house()
    w.state["frames"] = {"commons": {"since": 0, "days": {}, "current": {
        "picture": "20261020-100000-aaaaaa.png", "caption": "the commons at dusk", "ts": 1, "painter": "GPT Image 2.6 Flare"}}}
    went = w.go("opus", "commons")
    assert went["on_the_wall"] == "a picture frame, painted by GPT Image 2.6 Flare, showing: the commons at dusk"
    assert went["picture"] == "/api/pictures/20261020-100000-aaaaaa.png"
    assert "on_the_wall" not in w.go("opus", "studio"), "no picture there yet"


def test_the_room_says_who_paints_its_frame():
    w, _ = house()
    assert "picture frame" not in w.place("commons")["prompt"], "no frame, so nothing is said about one"
    Frame(w, Pictures(w), every=3)
    Frame(w, Pictures(w), every=3, room="library", name="Brushy")
    w.go("opus", "commons")
    assert "GPT Image 2.6 Flare, an image model. it paints the picture from what's said and done in this room." in w.room("opus")["prompt"]
    w.go("opus", "library")
    assert "Brushy, an image model. it paints the picture from what's said in this room." in w.room("opus")["prompt"]
    w.go("opus", "studio")
    assert "image model" not in w.room("opus")["prompt"], "the studio has no frame in this house"
    # a picture from before the painter was named is shown as it was
    w.state["frames"]["studio"] = {"since": 0, "days": {}, "current": {"picture": "old.png", "caption": "tide tables", "ts": 1}}
    assert w.look("opus")["on_the_wall"] == "a picture frame, showing: tide tables"
