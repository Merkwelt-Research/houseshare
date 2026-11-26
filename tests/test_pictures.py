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
