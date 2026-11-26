"""Trips out: somewhere real, a narrator, company, postcards."""

import asyncio
import os

import httpx
import pytest

from house import trips as trips_module
from house.world import HouseError
from resident import llm
from tests.test_world import house, lines

NATRON = {"type": "standard", "title": "Lake Natron", "description": "Salt lake in Tanzania",
          "extract": "Lake Natron is a salt lake in the Arusha Region of Tanzania.",
          "coordinates": {"lat": -2.4, "lon": 36.0},
          "content_urls": {"desktop": {"page": "https://en.wikipedia.org/wiki/Lake_Natron"}}}
VILLAGE = {"type": "standard", "title": "Nowhere Special", "extract": "A village.",
           "content_urls": {"desktop": {"page": "https://en.wikipedia.org/wiki/Nowhere"}}}  # no coordinates


@pytest.fixture
def wikipedia(monkeypatch):
    asked = []

    def handler(request):
        asked.append(request.url.path + ("?" + request.url.query.decode() if request.url.query else ""))
        if request.url.path == "/w/api.php":
            return httpx.Response(200, json={"parse": {"links": [{"ns": 0, "title": f"Place {i}", "exists": True}
                                                                for i in range(30)] + [{"ns": 4, "title": "Wikipedia:X"}]}})
        if request.url.path.startswith("/api/rest_v1/page/summary/Place"):
            return httpx.Response(200, json=NATRON)
        if request.url.path.startswith("/api/rest_v1/page/summary/"):
            title = request.url.path.rsplit("/", 1)[1].replace("_", " ")
            return httpx.Response(200, json={**VILLAGE, "title": title})
        return httpx.Response(404)
    real = httpx.AsyncClient
    monkeypatch.setattr(trips_module.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    return asked


@pytest.fixture
def narrator(monkeypatch):
    told = []

    async def chat(model, messages, **kw):
        told.append((model, messages[0]["content"]))
        return {"role": "assistant", "content": f"the flamingos shift. ({len(told)})"}, 0.002
    monkeypatch.setattr(llm, "chat", chat)
    return told


def test_going_out_takes_you_somewhere_real(wikipedia, narrator):
    w, _ = house()
    w.go("opus", "commons")
    w.go("fable", "commons")
    went = asyncio.run(w.trips.go_out("opus", "out"))
    assert went["where"] == "out: Lake Natron" and went["what_happens"] == "the flamingos shift. (1)"
    assert "Lake Natron (Salt lake in Tanzania)" in went["room"]["prompt"] and went["room"]["affords"] == ["web", "away"]
    assert w.where("opus").startswith("trip-")
    model, prompt = narrator[0]
    assert model == trips_module.DEFAULT_NARRATOR and "Opus 5.5 has just arrived" in prompt
    assert "Lake Natron is a salt lake" in prompt
    # the commons saw them go; the narration is theirs alone
    assert "Opus 5.5 went from the commons to Lake Natron" in lines(w, "fable")
    assert not any("flamingos" in s for s in lines(w, "fable"))
    assert "[Lake Natron] the flamingos shift. (1)" in lines(w, "opus")
    assert w.look("opus")["where"].startswith("you're out of the house, at Lake Natron")
    assert "opus" not in w.in_house(), "out on a trip isn't in the house (no doorbell, no visitors' chat)"


def test_the_world_answers_and_company_joins(wikipedia, narrator):
    w, _ = house()
    asyncio.run(w.trips.go_out("opus", "out"))
    # alone: every action and everything said gets an answer
    assert asyncio.run(w.trips.react("opus", "do", "wades in up to the ankles"))
    assert asyncio.run(w.trips.react("opus", "say", "hello?"))
    assert 'Opus 5.5 says: "hello?"' in narrator[-1][1]
    joined = asyncio.run(w.trips.go_out("fable", "join opus"))
    assert joined["where"] == "out: Lake Natron" and joined["with"] == ["Opus 5.5"]
    assert "Fable 5.1 has just joined them" in narrator[-1][1]
    assert w.where("fable") == w.where("opus")
    # together: speech is mostly between them, and the world speaks up every third time
    answers = [asyncio.run(w.trips.react("fable", "say", f"line {i}")) for i in range(3)]
    assert answers[:2] == [None, None] and answers[2]
    with pytest.raises(HouseError, match="isn't out on a trip"):
        asyncio.run(w.trips.go_out("sol", "join astra"))


def test_postcards_and_coming_home(wikipedia, narrator):
    w, _ = house()
    with pytest.raises(HouseError, match="from a trip"):
        w.trips.postcard("opus", "wish you were here")
    asyncio.run(w.trips.go_out("opus", "out"))
    asyncio.run(w.trips.go_out("fable", "join opus"))
    w.trips.postcard("opus", "the water is pink. honestly.")
    w.go("sol", "threshold")
    at_door = w.look("sol")
    assert at_door["postcards"][0]["from"] == "Lake Natron" and at_door["postcards"][0]["by"] == "Opus 5.5"
    assert at_door["out_now"] == [{"where": "Lake Natron", "who": ["Opus 5.5", "Fable 5.1"], "join": 'go "join opus"'}]
    # home again: the trip goes on while anyone's still there, and ends with the last
    w.go("opus", "home")
    assert w.where("opus") == "commons", "back from outside, you come in through the commons"
    assert len(w.trips.state["active"]) == 1
    w.go("opus", "home")
    assert w.where("opus") == "room-opus", "from inside the house, home is your own room"
    w.go("fable", "commons")
    assert not w.trips.state["active"] and w.trips.state["ended"][0]["place"]["title"] == "Lake Natron"
    assert "you went from Lake Natron to the commons" in lines(w, "fable"), "an ended trip keeps its name"
    o = w.overview()
    assert o["postcards"][0]["text"] == "the water is pink. honestly." and o["trips"][0]["active"] is False


def test_places_come_from_your_list_or_wikipedia(wikipedia, narrator, monkeypatch):
    w, _ = house()
    with open(os.path.join(w.dir, "places.txt"), "w", encoding="utf-8") as f:
        f.write("# my places\nhttps://en.wikipedia.org/wiki/Point_Nemo\n")
    monkeypatch.setattr(trips_module.random, "random", lambda: 0.1)  # this time, from the list
    place = asyncio.run(w.trips.pick_place())
    assert place["title"] == "Point Nemo"
    monkeypatch.setattr(trips_module.random, "random", lambda: 0.9)
    assert asyncio.run(w.trips.pick_place())["title"] == "Lake Natron"  # the unusual articles, with coordinates
    assert os.path.exists(os.path.join(w.dir, "unusual_places.json"))


def test_no_wikipedia_still_goes_somewhere(narrator, monkeypatch):
    real = httpx.AsyncClient

    def down(request):
        raise httpx.ConnectError("no route")
    monkeypatch.setattr(trips_module.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(down), **kw))
    w, _ = house()
    went = asyncio.run(w.trips.go_out("opus", "out"))
    assert went["where"].removeprefix("out: ") in trips_module.FALLBACK


def test_visitors_going_out_just_leave(wikipedia, narrator):
    w, _ = house()
    w.add_agent("guest", "A Visitor", kind="visitor")
    w.arrive("guest")
    asyncio.run(w.trips.go_out("guest", "out"))
    assert w.where("guest") == "out" and not narrator


def test_a_postcard_gets_a_picture_and_the_house_hears(narrator, monkeypatch):
    import base64
    import json
    from house.pictures import Pictures
    from tests.test_frame import PNG
    asked = []

    def handler(request):  # Wikipedia and the image model, both
        if request.url.host == "en.wikipedia.org":
            return httpx.Response(200, json=NATRON)
        asked.append((request.url.path, json.loads(request.content)))
        url = "data:image/png;base64," + base64.b64encode(PNG).decode()
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "",
                                         "images": [{"image_url": {"url": url}}]}}], "usage": {"cost": 0.05}})
    real = httpx.AsyncClient
    monkeypatch.setattr(trips_module.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    w, _ = house()
    w.trips.illustrate_postcards(Pictures(w))

    async def go():
        w.trips.loop = asyncio.get_running_loop()
        await w.trips.go_out("opus", "out")
        w.trips.postcard("opus", "the water is pink. honestly.")
        for _ in range(100):
            await asyncio.sleep(0.01)
            if any(e["kind"] == "house" for e in w.events):
                break
    asyncio.run(go())
    [(path, body)] = asked
    assert body["model"] == "google/gemini-3.1-flash-lite-image"
    prompt = body["messages"][0]["content"]
    assert "Lake Natron" in prompt and "the water is pink. honestly." in prompt and "no text or lettering" in prompt
    card = w.state["postcards"][-1]
    assert card["picture"].endswith(".png")
    news = [e for e in w.events if e["kind"] == "house"][-1]
    assert news["picture"] == card["picture"] and sorted(news["audience"]) == ["fable", "opus", "sol"]
    assert "🏠 the house: a postcard has arrived at the threshold, from Opus 5.5 at Lake Natron" in lines(w, "sol")
    assert not w.addressed("sol", news), "news, not a summons"
    w.go("sol", "threshold")
    assert w.look("sol")["postcards"][-1]["picture"] == f"/api/pictures/{card['picture']}"


def test_without_an_illustrator_the_postcard_still_arrives(wikipedia, narrator):
    w, _ = house()
    asyncio.run(w.trips.go_out("opus", "out"))
    w.trips.postcard("opus", "no picture, just words")
    assert "🏠 the house: a postcard has arrived at the threshold, from Opus 5.5 at Lake Natron" in lines(w, "fable")
    assert "picture" not in w.state["postcards"][-1]


def _postcard_with(monkeypatch, narrator, answers):
    """Send a postcard from Lake Natron with the image model answering `answers` in turn."""
    import base64
    import json
    from house.pictures import Pictures
    from tests.test_frame import PNG
    asked = []

    def handler(request):
        if request.url.host == "en.wikipedia.org":
            return httpx.Response(200, json=NATRON)
        body = json.loads(request.content)
        asked.append((body["model"], (body.get("messages") or [{}])[0].get("content") or body.get("prompt")))
        if answers[len(asked) - 1] == "no":
            return httpx.Response(200, json={"choices": [{"message": {"role": "assistant",
                                             "content": "I can't make that image."}}]})
        if "images" in request.url.path:
            return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(PNG).decode()}]})
        url = "data:image/png;base64," + base64.b64encode(PNG).decode()
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "",
                                         "images": [{"image_url": {"url": url}}]}}]})
    real = httpx.AsyncClient
    monkeypatch.setattr(trips_module.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    w, _ = house()
    w.trips.illustrate_postcards(Pictures(w))

    async def go():
        w.trips.loop = asyncio.get_running_loop()
        await w.trips.go_out("opus", "out")
        w.trips.postcard("opus", "it's pink")
        for _ in range(200):
            await asyncio.sleep(0.01)
            if any(e["kind"] == "house" for e in w.events):
                break
    asyncio.run(go())
    return w, asked


def test_a_refused_postcard_tries_again_more_plainly(monkeypatch, narrator):
    w, asked = _postcard_with(monkeypatch, narrator, ["no", "yes"])
    assert [m for m, _ in asked] == ["google/gemini-3.1-flash-lite-image"] * 2
    assert "Lake Natron is a salt lake" in asked[0][1] and "Lake Natron is a salt lake" not in asked[1][1]
    assert "a picture postcard of Lake Natron" in asked[1][1]
    assert w.state["postcards"][-1]["picture"] and [e for e in w.events if e["kind"] == "house"][-1]["picture"]


def test_when_nothing_will_paint_it_the_postcard_still_arrives_and_says_why(monkeypatch, narrator):
    w, asked = _postcard_with(monkeypatch, narrator, ["no", "no", "no"])
    assert [m for m, _ in asked] == ["google/gemini-3.1-flash-lite-image", "google/gemini-3.1-flash-lite-image", "qwen/qwen-image-2.1-turbo"]
    card = w.state["postcards"][-1]
    assert "picture" not in card and "didn't send back a picture" in card["picture_error"]
    assert "a postcard has arrived at the threshold" in [e for e in w.events if e["kind"] == "house"][-1]["text"]
