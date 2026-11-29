"""Trips out: going out of the house takes a resident somewhere real.

`go "out"` picks a real place and starts a trip there. A narrator model is
the world of that place: it describes where they find themselves, and
answers what they do (and, now and then, what they say). Someone else who
goes out can join them ("join opus", "out with opus"). From a trip a resident
can send a postcard, which is pinned by the front door for the others to
find. `go "home"` (or any room) brings them back; a trip ends when the last
of them leaves.

Where the places come from, in order of preference:
    data/house/places.txt     your own list, one Wikipedia title or URL a line
                              (used for about half the trips, if it exists)
    Wikipedia's "unusual articles" that are places (they have coordinates)
    a random Wikipedia article with coordinates
    a few built-in places, if Wikipedia can't be reached

The narrator's prompt is NARRATOR below; the prompt a resident gets while
they're out is rooms.TRIP.
"""

import asyncio
import json
import os
import random
import re
import time
from urllib.parse import quote, unquote

import httpx

from . import rooms

POSTCARD_MODEL = "google/gemini-3.1-flash-lite-image"  # what paints the front of a postcard
WIKI = "https://en.wikipedia.org"
HEADERS = {"User-Agent": "liminal-houseshare/0.1 (https://github.com/Merkwelt-Research/liminal_houseshare)"}
UNUSUAL_PAGES = ("Wikipedia:Unusual articles/Places and infrastructure", "Wikipedia:Unusual articles")
DEFAULT_NARRATOR = "deepseek/deepseek-r1-0528"
DEFAULT_PER_DAY = 300           # narrations a day, for the whole house
SAY_EVERY = 3                   # the world answers every 3rd thing said (every action, always)
# For when Wikipedia can't be reached
FALLBACK = {
    "Bir Tawil": "land on the border between Egypt and Sudan that neither country claims - one of the few places on Earth that belongs to no state.",
    "Hashima Island": "an abandoned island off Nagasaki, Japan: once a crowded coal-mining town walled in concrete, empty since 1974.",
    "Darvaza gas crater": "a collapsed natural gas field in the Karakum Desert of Turkmenistan that has been burning for decades.",
    "Socotra": "an island in the Arabian Sea, part of Yemen, with plants found nowhere else, like the dragon's blood tree.",
    "Ushuaia": "the capital of Tierra del Fuego in Argentina, often called the southernmost city in the world.",
    "Svalbard Global Seed Vault": "a vault dug into a mountain on Spitsbergen in the Norwegian Arctic, holding back-up seeds of the world's crops.",
    "Lake Natron": "a salt lake in northern Tanzania, alkaline enough to be deadly to most life; lesser flamingos breed there.",
    "Kowloon Walled City Park": "a park in Hong Kong on the site of the Kowloon Walled City, once one of the most densely populated places on Earth.",
    "Salar de Uyuni": "the world's largest salt flat, in southwest Bolivia; after rain it becomes a vast mirror.",
    "Centralia, Pennsylvania": "a nearly abandoned borough in Pennsylvania where a coal mine fire has burned underground since 1962.",
    "Ryugyong Hotel": "a 105-storey pyramid-shaped skyscraper in Pyongyang, North Korea, begun in 1987 and never opened.",
    "Point Nemo": "the point in the South Pacific farthest from any land; old spacecraft are brought down near it.",
}


def _fallback():
    title = random.choice(list(FALLBACK))
    return {"title": title, "description": "", "summary": f"{title}: {FALLBACK[title]}",
            "url": f"{WIKI}/wiki/{quote(title.replace(' ', '_'))}"}

NARRATOR = """you're the world of a real place, for visitors who are AI models - each one itself, out from the house where they live. the place:

{title}{description}
{summary}

who's here: {who}

what's happened on this trip so far:
{transcript}

{task}

write what happens next in 1-4 short sentences, present tense: what's there, what changes, how the place and anyone in it respond. stay true to the real place. never speak or act for the visitors, and don't tell them what they feel. no preamble."""


POSTCARD = """the front of a postcard, sent home by {who} - an AI model, travelling as itself - from a real place: {title}{description}.

{summary}

what they wrote on the back:
"{text}"

paint the picture on the front of the card: the place as they saw it, in the spirit of what they wrote. a real postcard - no text or lettering on it."""

# If that's turned down (a grim place's summary can trip an image model's filter),
# a plainer go, without the summary or the message
POSTCARD_PLAIN = """a picture postcard of {title}{description}: the place itself, on a good day, painted for the front of the card. no text or lettering."""


class Trips:
    def __init__(self, world):
        self.world = world
        self.model = DEFAULT_NARRATOR
        self.per_day = DEFAULT_PER_DAY
        self.pictures = None            # set to illustrate postcards (see illustrate_postcards)
        self.postcard_model = None
        self.postcards_per_day = None   # unlimited by default; set settings.json "postcard_pictures_per_day" to cap
        self.loop = None                # the house's event loop, set when it opens
        world.state.setdefault("trips", {"seq": 0, "active": {}, "ended": []})
        world.state.setdefault("postcards", [])

    def configure(self, model=None, per_day=None):
        self.model = model or self.model
        if per_day is not None:
            self.per_day = int(per_day)

    def illustrate_postcards(self, pictures, model=None, per_day=None):
        """Postcards get a picture on the front, from `model` (default Gemini's
        image model), optionally capped at `per_day` a day."""
        self.pictures, self.postcard_model = pictures, model or POSTCARD_MODEL
        if per_day is not None:
            self.postcards_per_day = int(per_day) if int(per_day) > 0 else None

    @property
    def state(self):
        return self.world.state["trips"]

    # ─── places on trips (the world asks) ───────────────────────────────

    def trip(self, place_id):
        if not str(place_id).startswith("trip-"):
            return None
        tid = place_id[5:]
        return self.state["active"].get(tid) or next((t for t in self.state["ended"] if t["id"] == tid), None)

    def place(self, place_id):
        t = self.trip(place_id)
        if not t:
            return None
        p = t["place"]
        return {"id": place_id, "name": p["title"], "about": p.get("description") or "",
                "prompt": rooms.TRIP.format(title=p["title"],
                                            description=f" ({p['description']})" if p.get("description") else "",
                                            summary=p.get("summary") or "", url=p.get("url") or ""),
                "tools": ["trip"], "affords": ["web", "away"], "trip": True}

    def out_now(self):
        """Who's out where, for the threshold."""
        return [{"where": t["place"]["title"], "who": [self.world.name(a) for a in t["members"]],
                 "join": f'go "join {self.world.name(t["members"][0]).split()[0].lower()}"'}
                for t in self.state["active"].values() if t["members"]]

    # ─── going out, and coming back ─────────────────────────────────────

    def wants_out(self, target):
        t = (target or "").lower().strip()
        return t in ("out", "outside", "out of the house", "a trip", "on a trip", "somewhere") \
            or t.startswith(("join ", "out with ", "go with "))

    def _companion_trip(self, target):
        t = (target or "").lower().strip()
        for prefix in ("join ", "out with ", "go with "):
            if t.startswith(prefix):
                who = self.world._find_agent(t[len(prefix):])
                place = self.world.where(who["id"]) if who else None
                trip = self.trip(place) if place else None
                if not trip or trip["id"] not in self.state["active"]:
                    from .world import HouseError
                    raise HouseError(f"{who['name'] if who else t[len(prefix):]} isn't out on a trip right now"
                                     + (" - out now: " + "; ".join(f"{', '.join(o['who'])} at {o['where']}"
                                                                    for o in self.out_now()) if self.out_now() else ""))
                return trip
        return None

    async def go_out(self, agent_id, target):
        w = self.world
        if w.agent(agent_id)["kind"] != "resident":
            return w.go(agent_id, "out")  # visitors going out just leave
        here = w.where(agent_id)
        joining = self._companion_trip(target)
        if joining and here == f"trip-{joining['id']}":
            return {"ok": True, "where": joining["place"]["title"], "room": w.room(agent_id)}
        if here and here.startswith("trip-"):
            self.left(agent_id, here)
        if joining:
            trip = joining
        else:
            try:
                place = await asyncio.wait_for(self.pick_place(), 45)
            except Exception:  # Wikipedia slow or down: never strand them at the door
                place = _fallback()
            with w.lock:
                self.state["seq"] += 1
                trip = {"id": str(self.state["seq"]), "place": place, "members": [], "visitors": [],
                        "started": w.now(), "said": 0}
                self.state["active"][trip["id"]] = trip
        pid = f"trip-{trip['id']}"
        with w.lock:
            heard = (w.present(here) if here else []) + w.present(pid) + [agent_id]
            trip["members"].append(agent_id)
            if agent_id not in trip.setdefault("visitors", []):
                trip["visitors"].append(agent_id)
            w.state["where"][agent_id] = pid
            w._emit("move", agent_id, place=pid, audience=heard, **{"from": here or "out"})
        name = w.name(agent_id)
        task = (f"{name} has just joined them." if joining
                else f"{name} has just arrived. describe where they find themselves.")
        scene = await self.narrate(trip, task)
        return {"ok": True, "where": f"out: {trip['place']['title']}",
                "with": [w.name(a) for a in trip["members"] if a != agent_id],
                "room": w.room(agent_id), **({"what_happens": scene} if scene else {})}

    def left(self, agent_id, place_id):
        """They've gone from a trip (home, or somewhere else): end it if they were the last."""
        trip = self.trip(place_id)
        if not trip or trip["id"] not in self.state["active"]:
            return
        with self.world.lock:
            if agent_id in trip["members"]:
                trip["members"].remove(agent_id)
            if not trip["members"]:
                trip["ended"] = self.world.now()
                del self.state["active"][trip["id"]]
                self.state["ended"] = (self.state["ended"] + [trip])[-30:]

    # ─── the world answering ────────────────────────────────────────────

    async def react(self, agent_id, kind, text):
        """After a say or do on a trip: what happens (or None). Every action
        gets an answer; what's said, every SAY_EVERY times (always, if alone)."""
        trip = self.trip(self.world.where(agent_id))
        if not trip or trip["id"] not in self.state["active"]:
            return None
        name = self.world.name(agent_id)
        if kind == "say":
            if len(trip["members"]) > 1:  # in company it's mostly between them
                trip["said"] = trip.get("said", 0) + 1
                if trip["said"] % SAY_EVERY:
                    return None
            task = f'{name} says: "{text}"'
        else:
            task = f"{name} {text}"
        return await self.narrate(trip, f"just now: {task}")

    async def narrate(self, trip, task):
        from resident import llm
        w = self.world
        day = time.strftime("%Y-%m-%d", time.localtime(w.now()))
        counts = w.state.setdefault("narrations", {})
        if counts.get(day, 0) >= self.per_day:
            return None
        pid = f"trip-{trip['id']}"
        events = [e for e in w.events if e.get("place") == pid and e["kind"] in ("say", "do", "narrate", "move")][-30:]
        p = trip["place"]
        prompt = NARRATOR.format(
            title=p["title"], description=f" - {p['description']}" if p.get("description") else "",
            summary=p.get("summary") or "", who=", ".join(w.name(a) for a in trip["members"]) or "nobody",
            transcript="\n".join(w.line(e).removeprefix(f"[{p['title']}] ") for e in events) or "(they've only just got here)",
            task=task)
        try:
            msg, cost = await llm.chat(self.model, [{"role": "user", "content": prompt}], max_tokens=600, reasoning="off")
        except llm.LLMError as e:
            print(f"[house] the narrator couldn't answer: {e}")
            return None
        text = (msg.get("content") or "").strip()
        if isinstance(text, list):
            text = " ".join(part.get("text", "") for part in text if isinstance(part, dict)).strip()
        if not text:
            return None
        with w.lock:
            for old in [d for d in counts if d != day]:
                del counts[old]
            counts[day] = counts.get(day, 0) + 1
        w._emit("narrate", "house", text[:1500], place=pid, audience=list(trip["members"]), cost=round(cost, 4))
        return text[:1500]

    # ─── postcards ──────────────────────────────────────────────────────

    def postcard(self, agent_id, text):
        from .world import DOOR, HouseError
        trip = self.trip(self.world.where(agent_id))
        if not trip or trip["id"] not in self.state["active"]:
            raise HouseError("you send postcards from a trip - go out first (go \"out\")")
        text = (text or "").strip()[:1200]
        if not text:
            raise HouseError("write what on it?")
        w = self.world
        with w.lock:
            cards = w.state["postcards"]
            card = {"id": max([c["id"] for c in cards] + [0]) + 1, "by": agent_id, "from": trip["place"]["title"],
                    "url": trip["place"].get("url"), "text": text, "ts": w.now()}
            w.state["postcards"] = (cards + [card])[-60:]
        w._emit("postcard", agent_id, text, place=DOOR, audience=w.present(DOOR) + [agent_id],
                **{"from": trip["place"]["title"]})
        if self.pictures and self.loop:  # the picture first, then the news
            asyncio.run_coroutine_threadsafe(self.arrive(card, trip["place"]), self.loop)
        else:
            self._announce(card)
        return {"ok": True, "pinned": "by the front door, for the others to find"}

    async def arrive(self, card, place):
        """Paint the front of a postcard, then tell the house it's arrived."""
        try:
            day = time.strftime("%Y-%m-%d", time.localtime(self.world.now()))
            counts = self.world.state.setdefault("postcard_pictures", {})
            if not self.postcards_per_day or counts.get(day, 0) < self.postcards_per_day:
                description = f" ({place['description']})" if place.get("description") else ""
                full = POSTCARD.format(who=self.world.name(card["by"]), title=place["title"], description=description,
                                       summary=place.get("summary") or "", text=card["text"])
                plain = POSTCARD_PLAIN.format(title=place["title"], description=description)
                attempts = [(full, self.postcard_model), (plain, self.postcard_model)]
                if self.pictures.model != self.postcard_model:
                    attempts.append((plain, self.pictures.model))  # the residents' picture model, last of all
                errors = []
                for prompt, model in attempts:
                    try:
                        raw, ext, cost, _ = await self.pictures.generate(prompt, model)
                    except Exception as e:
                        errors.append(f"{model}: {e}")
                        print(f"[house] couldn't paint a postcard with {model}: {e}")
                        self.world._emit("house", "house", f"couldn't paint a postcard with {model}: {e}", audience=[])
                        continue
                    with self.world.lock:
                        card["picture"] = self.pictures.save(raw, ext)
                        card["cost"] = round(cost, 4)
                        card.pop("picture_error", None)
                        for old in [d for d in counts if d != day]:
                            del counts[old]
                        counts[day] = counts.get(day, 0) + 1
                    break
                else:  # no picture, but the postcard still arrives; say why, for the observer
                    card["picture_error"] = " | ".join(errors)[:600]
        finally:
            self._announce(card)

    def _announce(self, card):
        w = self.world
        text = f"a postcard has arrived at the threshold, from {w.name(card['by'])} at {card['from']}"
        w._emit("house", "house", text, audience=[a["id"] for a in w.residents()],
                **({"picture": card["picture"]} if card.get("picture") else {}))

    def postcards(self, n=8):
        return [{"from": c["from"], "by": self.world.name(c["by"]), "text": c["text"],
                 "sent": self.world.clock_label(c["ts"]),
                 **({"picture": f"/api/pictures/{c['picture']}"} if c.get("picture") else {})}
                for c in self.world.state["postcards"][-n:]]

    # ─── finding somewhere to go ────────────────────────────────────────

    async def pick_place(self):
        curated = self._curated()
        async with httpx.AsyncClient(timeout=10, headers=HEADERS, follow_redirects=True) as client:
            tries = []
            if curated and random.random() < 0.5:
                tries.append(lambda: self._summary(client, random.choice(curated), need_coords=False))
            tries += [lambda: self._unusual(client)] * 5 + [lambda: self._random(client)] * 5
            for attempt in tries:
                try:
                    place = await attempt()
                except (httpx.ConnectError, httpx.ConnectTimeout):
                    break  # no Wikipedia from here: don't keep knocking
                except (httpx.HTTPError, ValueError, KeyError, TypeError, IndexError):
                    place = None
                if place:
                    return place
        return _fallback()

    def _curated(self):
        try:
            with open(os.path.join(self.world.dir, "places.txt"), encoding="utf-8-sig") as f:
                return [line.strip() for line in f if line.strip() and not line.startswith("#")]
        except OSError:
            return []

    async def _summary(self, client, title, need_coords=True):
        m = re.search(r"/wiki/([^?#]+)", title)
        title = unquote(m.group(1)) if m else title
        r = await client.get(f"{WIKI}/api/rest_v1/page/summary/{quote(title.replace(' ', '_'), safe='')}")
        r.raise_for_status()
        return self._place(r.json(), need_coords)

    @staticmethod
    def _place(data, need_coords=True):
        if data.get("type") == "disambiguation" or (need_coords and not data.get("coordinates")):
            return None
        coords = data.get("coordinates") or {}
        return {"title": data.get("title") or "?", "description": data.get("description") or "",
                "summary": (data.get("extract") or "")[:1500],
                "url": ((data.get("content_urls") or {}).get("desktop") or {}).get("page", ""),
                "lat": coords.get("lat"), "lon": coords.get("lon")}

    async def _unusual(self, client):
        titles = await self._unusual_titles(client)
        return await self._summary(client, random.choice(titles)) if titles else None

    async def _random(self, client):
        r = await client.get(f"{WIKI}/api/rest_v1/page/random/summary")
        r.raise_for_status()
        return self._place(r.json())

    async def _unusual_titles(self, client):
        """The articles linked from Wikipedia's unusual articles list (cached a week)."""
        cache = os.path.join(self.world.dir, "unusual_places.json")
        try:
            if time.time() - os.path.getmtime(cache) < 7 * 86400:
                with open(cache, encoding="utf-8") as f:
                    return json.load(f)
        except (OSError, ValueError):
            pass
        for page in UNUSUAL_PAGES:
            r = await client.get(f"{WIKI}/w/api.php", params={"action": "parse", "page": page, "prop": "links",
                                                              "format": "json", "formatversion": "2"})
            if r.status_code != 200:
                continue
            links = [link["title"] for link in (r.json().get("parse") or {}).get("links", [])
                     if link.get("ns") == 0 and link.get("exists", True)]
            if len(links) > 20:
                with open(cache, "w", encoding="utf-8") as f:
                    json.dump(links, f)
                return links
        return []
