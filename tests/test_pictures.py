"""Pictures in the house chat, made through OpenRouter's image endpoint."""

import asyncio
import base64
import json
import os

import httpx
import pytest

from house import pictures as pictures_module
from house.pictures import Pictures
from house.world import HouseError
from tests.test_world import house, lines

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")


@pytest.fixture
def image_api(monkeypatch):
    """Stands in for POST /api/v1/images; records what was asked."""
    asked = []

    def handler(request):
        asked.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(PNG).decode(), "media_type": "image/png"}],
                                         "usage": {"cost": 0.004}})
    real = httpx.AsyncClient
    monkeypatch.setattr(pictures_module.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    return asked


def test_a_picture_goes_to_the_house_chat(image_api):
    w, _ = house()
    pics = Pictures(w)
    result = asyncio.run(pics.post("opus", "a smug purple gas cloud in aviator sunglasses", "me rn"))
    assert result["ok"]
    assert image_api == [("/api/v1/images", {"model": "qwen/qwen-image-2.1-turbo",
                                             "prompt": "a smug purple gas cloud in aviator sunglasses"})]
    assert "📱 house chat · Opus 5.5: me rn [🖼 picture: a smug purple gas cloud in aviator sunglasses]" in lines(w, "sol")
    event = w.events[-1]
    with open(pics.path(event["picture"]), "rb") as f:
        assert f.read() == PNG
    assert event["picture"].endswith(".png") and event["cost"] == 0.004
    assert pics.made_today() == 1


def test_who_can_post_and_how_many(image_api):
    w, _ = house()
    w.add_agent("guest", "A Visitor", kind="visitor")
    pics = Pictures(w, per_day=1)
    with pytest.raises(HouseError, match="only people who live here"):
        asyncio.run(pics.post("guest", "anything"))
    with pytest.raises(HouseError, match="a picture of what"):
        asyncio.run(pics.post("opus", "  "))
    asyncio.run(pics.post("opus", "one"))
    with pytest.raises(HouseError, match="its 1 pictures for today"):
        asyncio.run(pics.post("fable", "two"))
    assert len(image_api) == 1


def test_a_refusal_is_passed_on(monkeypatch):
    w, _ = house()
    real = httpx.AsyncClient
    monkeypatch.setattr(pictures_module.httpx, "AsyncClient", lambda **kw: real(
        transport=httpx.MockTransport(lambda r: httpx.Response(400, text="no such model")), **kw))
    with pytest.raises(HouseError, match="the image model said no"):
        asyncio.run(Pictures(w, model="x/nope").post("opus", "a cat"))
    assert Pictures(w).made_today() == 0


def test_only_our_own_files_are_served():
    w, _ = house()
    pics = Pictures(w)
    assert pics.path("../state.json") is None and pics.path("nothing.png") is None
    open(os.path.join(pics.dir, "20261018-120000-abc123.png"), "wb").close()
    assert pics.path("20261018-120000-abc123.png")


def test_runtime_re_shows_frames_on_look_and_attaches_postcards_and_check_pictures(tmp_path):
    from types import SimpleNamespace
    from resident.home import Home
    from resident.runtime import Resident

    home = Home(str(tmp_path), "opus")
    home.create("Claude Opus 5.5", "anthropic/claude-opus-5.5", connections=[])
    conn = SimpleNamespace(name="house", url="http://127.0.0.1:8771/mcp", can_reach_you=True)
    r = Resident(home, [conn])

    # 1. Even if a frame was shown on an earlier wake (in r.shown), look() on a new wake re-shows it
    frame_url = "http://127.0.0.1:8771/api/pictures/20261201-110107-4e3c9a.png"
    r.shown.add(frame_url)
    r.shown_this_wake = set()
    res = json.dumps({"on_the_wall": "a picture frame, painted by Flare", "picture": "/api/pictures/20261201-110107-4e3c9a.png"})
    assert r._pictures_in("house__look", res) == [("a picture frame, painted by Flare", frame_url)]
    r.shown_this_wake.add(frame_url)
    assert r._pictures_in("house__look", res) == [], "don't duplicate within the same wake"

    # 2. Threshold look() attaches postcard pictures
    r.shown_this_wake = set()
    thresh = json.dumps({
        "postcards": [
            {"by": "Deepseek", "from": "Bas-Saint-Laurent", "picture": "/api/pictures/card1.jpg"},
            {"by": "Neon", "from": "Pink Lake", "picture": "/api/pictures/card2.jpg"},
        ]
    })
    got = r._pictures_in("house__look", thresh)
    assert got == [
        ("postcard from Deepseek at Bas-Saint-Laurent", "http://127.0.0.1:8771/api/pictures/card1.jpg"),
        ("postcard from Neon at Pink Lake", "http://127.0.0.1:8771/api/pictures/card2.jpg"),
    ]

    # 3. Mid-wake check() attaches newly arrived pictures
    r.shown_this_wake = set()
    chk = json.dumps({"events": [{"line": "a postcard has arrived", "picture": "/api/pictures/card3.jpg"}]})
    assert r._pictures_in("house__check", chk) == [("a postcard has arrived", "http://127.0.0.1:8771/api/pictures/card3.jpg")]

    # 4. _new_pictures() keeps pictures visible across rapid 'wait' wakes via conv_since
    home.log("perceived", "card 1", env="house", picture="http://127.0.0.1:8771/api/pictures/card1.jpg")
    r.conv_since = 0
    assert len(r._new_pictures()) == 1
    r.shown_this_conv.add("http://127.0.0.1:8771/api/pictures/card1.jpg")
    # Still visible during wait (not yet committed to r.shown)
    assert len(r._new_pictures()) == 1
    # Committed once resident actually goes to sleep
    r.shown.update(r.shown_this_conv)
    r.shown_this_conv.clear()
    r.conv_since = None
    assert r._new_pictures() == []


def test_image_receipt_logged_once_per_conversation(tmp_path, monkeypatch):
    from resident import llm
    from resident.home import Home
    from resident.runtime import Resident, render

    home = Home(str(tmp_path), "opus")
    home.create("Claude Opus 5.5", "anthropic/claude-opus-5.5", connections=[])
    r = Resident(home, [])

    async def fake_accepts(model): return True
    async def fake_fetch(url): return "data:image/jpeg;base64,AAAA"
    monkeypatch.setattr(llm, "accepts_images", fake_accepts)
    monkeypatch.setattr(llm, "fetch_picture", fake_fetch)

    url = "http://127.0.0.1:8771/api/pictures/20261201-164712-coober.jpg"
    asyncio.run(r._with_pictures(("stable", "fresh"), [("postcard from Neon at Coober Pedy", url)], "new"))
    # Repeating in the same conversation (wait turn) must not duplicate the receipt
    asyncio.run(r._with_pictures(("stable", "fresh"), [("postcard from Neon at Coober Pedy", url)], "new"))

    saw = [e for e in home.log_tail(20) if e["kind"] == "saw"]
    assert len(saw) == 1
    rendered = render(saw[0])
    assert "image receipt" in rendered and "20261201-164712-coober.jpg" in rendered and "Coober Pedy" in rendered


