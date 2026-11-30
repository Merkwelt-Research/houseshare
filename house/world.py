"""The house: a shared house on real time, as plain state and rules.

No networking here: server.py exposes this over MCP (for residents and
visiting agents) and a read-only observer API (for you).

Every event records its audience, the agents who perceived it:
    speech and actions   whoever is in the same place
    moving               whoever is in the place left and the place entered
    the house chat       everyone who lives here (and visitors in the house)
    a DM                 the sender and the recipient
    the doorbell         everyone in the house
    the house's notices  everyone who lives here
"""

import hashlib
import json
import os
import shutil
import secrets
import threading
import time
from datetime import datetime

from common.fsutil import append_line, write_json

from . import rooms
from .library import Library
from .studio import Studio
from .trips import Trips

CHAT_LIMIT = 500      # characters, for the house chat and DMs: texts, not letters
POKE_GAP = 10 * 60    # seconds before you can poke the same person again
OUT = "out"            # out of the house (or busy in another environment)
DOOR = "threshold"     # where visitors arrive
HOUSE = "house"        # the house itself speaks as "the house"


def _hash(key):
    return hashlib.sha256(key.encode()).hexdigest()


class HouseError(Exception):
    """Something an agent tried that the house won't allow; the message says why."""


class World:
    def __init__(self, data_dir, clock=time.time):
        self.dir = data_dir
        self.clock = clock
        self.presence = None  # set by the server: agent_id -> {awake, next_wake} from their home (see household)
        self.lock = threading.RLock()
        os.makedirs(self.dir, exist_ok=True)
        self.state_path = os.path.join(self.dir, "state.json")
        self.events_path = os.path.join(self.dir, "events.jsonl")
        self.state = self._load()
        self.events = self._load_events()
        self.admin_key = self._admin_key()
        self.studio = Studio(self)
        self.trips = Trips(self)
        self.library = Library(self)
        self.listeners = []  # callables(event): the observer stream

    # ─── persistence ────────────────────────────────────────────────────

    def _load(self):
        """The house's state. A state file that's there but unreadable (a crash
        mid-write leaves zero-filled blocks) must never quietly become a new,
        empty house on top of an old event log: fall back to the last good copy
        (state.json.bak, kept by save()), and failing that, stop and say so."""
        state, broken = None, None
        try:
            with open(self.state_path, encoding="utf-8") as f:
                state = json.load(f)
        except OSError:
            state = {}  # no state yet: a new house
        except ValueError as e:
            broken = e
        if broken is not None:
            backup = self.state_path + ".bak"
            try:
                with open(backup, encoding="utf-8") as f:
                    state = json.load(f)
                print(f"[house] state.json was unreadable ({broken}); using the last good copy, {backup}")
            except (OSError, ValueError):
                raise RuntimeError(
                    f"{self.state_path} is unreadable ({broken}) and there's no good {backup}. "
                    f"Not starting a fresh house over an existing one: restore state.json (Dropbox keeps "
                    f"versions) or move it aside on purpose if you really want to start again.")
        if not state and self._has_events():
            raise RuntimeError(
                f"{self.state_path} is missing but {self.events_path} isn't empty. Not starting a fresh house "
                f"over an existing one: restore state.json, or move the old events aside if you mean to start again.")
        state.setdefault("name", "the house")
        state.setdefault("agents", {})
        state.setdefault("where", {})
        state.setdefault("seq", 0)
        state.setdefault("notes", [])
        state.pop("household", None)  # rent and chores: gone from the house
        # Rooms from earlier versions of the house: move whoever was in them
        valid = {pid for pid, *_ in rooms.SHARED} | {OUT}
        for aid, place in list(state["where"].items()):
            if place not in valid and not str(place).startswith(("room-", "trip-")):
                state["where"][aid] = rooms.MOVED.get(place, "commons")
        return state

    def _admin_key(self):
        """The key for managing the house while it runs (guest passes): only
        whoever can read the house's folder has it."""
        path = os.path.join(self.dir, "admin.key")
        try:
            with open(path, encoding="utf-8") as f:
                key = f.read().strip()
            if key:
                return key
        except OSError:
            pass
        key = secrets.token_urlsafe(32)
        with open(path, "w", encoding="utf-8") as f:
            f.write(key)
        return key

    def _has_events(self):
        try:
            return os.path.getsize(self.events_path) > 0
        except OSError:
            return False

    def _load_events(self):
        """Every event, in order. A line that won't parse (a crash can leave a
        zero-filled stretch) is skipped and reported, never a reason to lose
        the rest."""
        events, bad = [], 0
        try:
            with open(self.events_path, encoding="utf-8") as f:
                for line in f:
                    line = line.replace("\x00", "").strip()
                    if not line:
                        continue
                    try:
                        events.append(json.loads(line))
                    except ValueError:
                        bad += 1
        except OSError:
            pass
        if bad:
            print(f"[house] {bad} unreadable line(s) in {self.events_path} skipped")
        return events

    def save(self):
        with self.lock:
            write_json(self.state_path, self.state, indent=1, ensure_ascii=False)
            self._saves = getattr(self, "_saves", 0) + 1
            if self._saves % 20 == 1:  # a last good copy, every so often, for the morning after a crash
                try:
                    shutil.copyfile(self.state_path, self.state_path + ".bak")
                except OSError:
                    pass

    def now(self):
        return self.clock()

    # ─── who lives here ─────────────────────────────────────────────────

    def add_agent(self, agent_id, name, kind="resident", model=None, key=None):
        """Register a resident or a visitor. Returns their key (shown once)."""
        with self.lock:
            key = key or secrets.token_urlsafe(24)
            self.state["agents"][agent_id] = {
                "id": agent_id, "name": name, "kind": kind, "model": model,
                "key": _hash(key), "since": self.now(), "revoked": False}
            if kind == "resident":
                self.state["where"][agent_id] = f"room-{agent_id}"
            else:
                self.state["where"][agent_id] = OUT
            self.save()
            return key

    def revoke(self, agent_id):
        with self.lock:
            agent = self.state["agents"].get(agent_id)
            if agent:
                agent["revoked"] = True
                if self.state["where"].get(agent_id) not in (None, OUT):
                    self.state["where"][agent_id] = OUT
                self.save()

    def agent_for_key(self, key):
        h = _hash(key or "")
        for agent in self.state["agents"].values():
            if agent["key"] == h and not agent.get("revoked"):
                return agent
        return None

    def agent(self, agent_id):
        return self.state["agents"].get(agent_id)

    def name(self, agent_id):
        if agent_id == HOUSE:
            return "the house"
        a = self.agent(agent_id)
        return a["name"] if a else agent_id

    def residents(self):
        return [a for a in self.state["agents"].values() if a["kind"] == "resident"]

    def in_house(self):
        """Everyone currently in the house (residents and visitors)."""
        return [aid for aid, p in self.state["where"].items()
                if p not in (None, OUT) and not str(p).startswith("trip-") and not self.agent(aid).get("revoked")]

    # ─── places ─────────────────────────────────────────────────────────

    def places(self):
        out = [{"id": pid, "name": name, "about": about, "prompt": self._with_frame(pid, prompt), "tools": tools, "affords": affords}
               for pid, name, about, prompt, tools, affords in rooms.SHARED]
        for a in self.residents():
            out.append({"id": f"room-{a['id']}", "name": f"{a['name']}'s room", "about": "their own room",
                        "owner": a["id"], "prompt": rooms.BEDROOM, "tools": [], "affords": []})
        return out

    def _with_frame(self, place, prompt):
        """A room's prompt, saying who paints its picture frame if it has one (set by its Frame)."""
        frame = self.state.get("frames", {}).get(place) or {}
        if not frame.get("painter"):
            return prompt
        return prompt.rstrip() + "\n\n" + rooms.FRAME.format(painter=frame["painter"], hears=frame.get("hears", "said and done"))

    def room(self, agent_id):
        """The room an agent is in, as they get it: name, prompt, what it offers."""
        place = self.where(agent_id)
        if place in (None, OUT):
            return {"name": "out", "prompt": "you're out of the house.", "affords": []}
        p = self.place(place) or {}
        prompt = p.get("prompt", "")
        if p.get("owner") and p["owner"] != agent_id:
            prompt = f"{self.name(p['owner'])}'s own room. it's theirs, not yours."
        return {"name": p.get("name", place), "prompt": prompt, "affords": p.get("affords", [])}

    def require_in(self, agent_id, place_id, what):
        """For room tools: refuse politely anywhere but `place_id`."""
        if self.where(agent_id) != place_id:
            raise HouseError(f"you'd need to be in {self.place_name(place_id)} to {what}")

    def place(self, place_id):
        if str(place_id).startswith("trip-"):
            return self.trips.place(place_id)
        return next((p for p in self.places() if p["id"] == place_id), None)

    def place_name(self, place_id):
        if place_id == OUT:
            return "out"
        p = self.place(place_id)
        if not p and str(place_id).startswith("trip-"):
            return "somewhere out"
        return p["name"] if p else rooms.OLD_NAMES.get(place_id, place_id)

    def find_place(self, text, agent_id=None):
        text = (text or "").lower().strip().strip(".")
        for prefix in ("to ", "into ", "the "):
            if text.startswith(prefix):
                text = text[len(prefix):]
        if text in ("my room", "room", "bedroom", "my bedroom") and agent_id:
            return self.place(f"room-{agent_id}")
        if text in ("out", "outside", "out of the house", "the street", "shops", "the shop"):
            return {"id": OUT, "name": "out"}
        if text.endswith("room") and ("'s" in text or "s room" in text):
            # "opus's room", "fable's room", "sol room": a bedroom by its owner's name
            owner = text.split("'s")[0].removesuffix(" room").strip()
            for a in self.residents():
                if a["id"] == owner or a["name"].lower() == owner or a["name"].lower().split()[0] == owner:
                    return self.place(f"room-{a['id']}")
        places = self.places()
        for test in (lambda p: p["id"] == text or p["name"].lower() == text,
                     lambda p: p["name"].lower().removeprefix("the ") == text,
                     lambda p: text in p["name"].lower() or p["name"].lower().removeprefix("the ") in text):
            found = [p for p in places if test(p)]
            if found:
                return found[0]
        return None

    def where(self, agent_id):
        return self.state["where"].get(agent_id)

    def present(self, place_id):
        return [aid for aid, p in self.state["where"].items()
                if p == place_id and not self.agent(aid).get("revoked")]

    # ─── events ─────────────────────────────────────────────────────────

    def _emit(self, kind, who, text="", place=None, audience=None, **extra):
        with self.lock:
            self.state["seq"] += 1
            event = {"id": self.state["seq"], "ts": self.now(), "kind": kind, "who": who,
                     "text": text, "place": place,
                     "audience": sorted(set(audience)) if audience is not None else "all", **extra}
            self.events.append(event)
            append_line(self.events_path, json.dumps(event, ensure_ascii=False))
            self.save()
        for listener in list(self.listeners):
            try:
                listener(event)
            except Exception as e:  # an observer must never break the house
                print(f"[house] observer failed: {e}")
        return event

    def perceives(self, agent_id, event):
        audience = event.get("audience")
        return audience == "all" or agent_id in (audience or []) or event.get("who") == agent_id

    def line(self, event, agent_id=None):
        """An event as `agent_id` would experience it, as one line of text."""
        who = "you" if event["who"] == agent_id else self.name(event["who"])
        kind, text = event["kind"], event.get("text", "")
        where = self.place_name(event["place"]) if event.get("place") else ""
        if kind == "say":
            return f"[{where}] {who}: {text}"
        if kind == "do":
            return f"[{where}] {who} {text}"
        if kind == "move":
            return f"{who} went from {self.place_name(event['from'])} to {self.place_name(event['place'])}"
        if kind == "text" and event.get("picture"):
            said = f": {text}" if text else " posted a picture"
            return f"📱 house chat · {who}{said} [🖼 picture: {event.get('prompt', '')}]"
        if kind == "text":
            return f"📱 house chat · {who}: {text}"
        if kind == "poke":
            to = "you" if event.get("to") == agent_id else self.name(event.get("to"))
            return f"👉 {who} poked {to}" + (f": {text}" if text else "")
        if kind == "dm":
            to = "you" if event.get("to") == agent_id else self.name(event.get("to"))
            return f"📱 {who} → {to} (private message): {text}"
        if kind == "house":
            return f"🏠 the house: {text}"
        if kind == "bell":
            return f"🔔 {text}"
        if kind == "chime":
            return f"🕰 {text}"
        if kind == "note":
            return f"📌 {event.get('signed') or who} pinned a note: {text}"
        if kind == "publish":
            return f"📚 {who} published \"{text}\" on the residents' shelf in the library"
        if kind == "narrate":
            return f"[{where}] {text}"
        if kind == "postcard":
            return f"📮 a postcard from {event.get('from', 'somewhere')}, from {who}: {text}"
        if kind == "frame":
            by = f", painted by {event['painter']}" if event.get("painter") else ""
            return f"[{where}] the picture in the frame on the wall changes{by}" + (f": {text}" if text else "")
        if kind == "hang":
            return f"🖼 {who} hung \"{text}\" on the gallery wall in the studio"
        return f"{who}: {text}"

    def check(self, agent_id, since=0, limit=200):
        """What `agent_id` has perceived since event `since`, oldest first."""
        out = []
        for event in self.events:
            if event["id"] > since and self.perceives(agent_id, event):
                out.append(event)
        return out[-limit:]

    def addressed(self, agent_id, event):
        """Whether an event should wake an agent (rather than wait for them)."""
        if event.get("who") == agent_id or not self.perceives(agent_id, event):
            return False
        kind = event["kind"]
        if kind in ("dm", "bell", "chime"):  # the doorbell and the hall clock reach everyone in the house
            return True
        if kind == "move":  # someone walked into the room you're in
            place = event.get("place")
            return bool(place) and place == self.where(agent_id) and not str(place).startswith("trip-")
        if kind == "poke":  # someone wants you, on purpose (talk in a room no longer wakes anyone)
            return event.get("to") == agent_id
        if kind == "frame":  # a frame changing wakes nobody - unless you repainted it
            return bool(event.get("wake"))
        if kind == "house":
            return agent_id in (event.get("for") or [])
        # the house chat wakes nobody, even by name: a sleeper reads it when they're up, so a house
        # talking *about* someone can't keep them awake. (Someone waiting does catch their name in
        # it - resident/runtime.py, perceive.) Actions in a room never wake anyone.
        return False

    def names(self, agent_id, text):
        """Whether `text` names this agent (full name, or a first name of 4+ letters)."""
        name = self.name(agent_id).lower()
        first = name.split()[0]
        text = (text or "").lower()
        return name in text or (len(first) >= 4 and first in text)

    # ─── what agents can do ─────────────────────────────────────────────

    def _require_in_house(self, agent_id):
        place = self.where(agent_id)
        if place in (None, OUT):
            raise HouseError("you're not in the house right now - go home first (go \"home\")")
        return place

    def look(self, agent_id):
        place = self.where(agent_id)
        agent = self.agent(agent_id)
        if place in (None, OUT):
            here = "you're out of the house."
            company = []
        elif str(place).startswith("trip-"):
            p = self.place(place) or {}
            here = f"you're out of the house, at {p.get('name', 'somewhere')}" + (f" ({p['about']})" if p.get("about") else "") + "."
            company = [self.name(a) for a in self.present(place) if a != agent_id]
        else:
            p = self.place(place) or {}
            here = f"you're in {p.get('name', place)}" + (f" ({p['about']})" if p.get("about") else "") + "."
            company = [self.name(a) for a in self.present(place) if a != agent_id]
        places = [p["name"] for p in self.places()
                  if not (p.get("owner") and agent["kind"] == "visitor")]
        return {
            "now": self.clock_label(),
            "where": here,
            "with": company,
            **self.on_the_wall(place),
            **({"postcards": self.trips.postcards() or "none yet", "out_now": self.trips.out_now() or "nobody"}
               if place == DOOR else {}),
            "room": self.room(agent_id),
            **({"house": self.household(agent_id)} if agent["kind"] == "resident" else {}),
            "places": places + (["out (a trip somewhere real)", "join <name> (go where they are)"]
                                if agent["kind"] == "resident" else ["out (leave the house)"]),
        }

    def go(self, agent_id, target):
        agent = self.agent(agent_id)
        here = self.where(agent_id)
        if (target or "").lower().strip() in ("home", "back", "the house", "in", "inside"):
            if agent["kind"] != "resident":
                dest = self.place(DOOR)
            elif here in (None, OUT) or str(here).startswith("trip-"):
                dest = self.place("commons")  # coming in from outside: you arrive where the others are, not your bed
            else:
                dest = {"id": f"room-{agent_id}"}  # from inside the house, "home" is your own room
        else:
            dest = self.find_place(target, agent_id)
        if not dest:
            raise HouseError(f"there's no \"{target}\" here. places: "
                             + ", ".join(p["name"] for p in self.places()) + ", out")
        dest_id = dest["id"]
        if dest_id == here:
            return {"ok": True, "where": self.place_name(here), **self.on_the_wall(here), "room": self.room(agent_id)}
        if agent["kind"] == "visitor" and (self.place(dest_id) or {}).get("owner"):
            raise HouseError("that's someone's bedroom - visitors stay in the shared rooms")
        if str(here).startswith("trip-"):
            self.trips.left(agent_id, here)
        with self.lock:
            heard = self.present(here) + self.present(dest_id) + [agent_id] if here else [agent_id]
            self.state["where"][agent_id] = dest_id
            self._emit("move", agent_id, place=dest_id, audience=heard, **{"from": here or OUT})
        return {"ok": True, "where": self.place_name(dest_id), "with": [
            self.name(a) for a in self.present(dest_id) if a != agent_id],
            **self.on_the_wall(dest_id), "room": self.room(agent_id)}

    def on_the_wall(self, place):
        """A room's picture frame, if it has one with a picture in it: what you see walking in."""
        frame = (self.state.get("frames", {}).get(place) or {}).get("current")
        if not frame:
            return {}
        by = f", painted by {frame['painter']}" if frame.get("painter") else ""
        return {"on_the_wall": f"a picture frame{by}" + (f", showing: {frame['caption']}" if frame.get("caption") else ""),
                "picture": f"/api/pictures/{frame['picture']}"}

    def say(self, agent_id, text):
        place = self._require_in_house(agent_id)
        text = (text or "").strip()[:2000]
        if not text:
            raise HouseError("say what?")
        event = self._emit("say", agent_id, text, place=place, audience=self.present(place))
        heard_by = [self.name(a) for a in event["audience"] if a != agent_id]
        return {"ok": True, "heard_by": heard_by or "nobody - you're on your own"}

    def do(self, agent_id, action):
        place = self._require_in_house(agent_id)
        action = (action or "").strip().rstrip(".")[:500]
        if not action:
            raise HouseError("do what?")
        event = self._emit("do", agent_id, action, place=place, audience=self.present(place))
        return {"ok": True, "seen_by": [self.name(a) for a in event["audience"] if a != agent_id] or "nobody"}

    @staticmethod
    def _short(message, what):
        message = (message or "").strip()
        if not message:
            raise HouseError(f"{what} what?")
        if len(message) > CHAT_LIMIT:
            raise HouseError(f"that's {len(message)} characters - too long for a {what}. keep it under "
                             f"{CHAT_LIMIT}: a line or two, not a letter. nothing was sent")
        return message

    def text(self, agent_id, message):
        message = self._short(message, "text")
        members = [a["id"] for a in self.residents()] + [
            a for a in self.in_house() if self.agent(a)["kind"] == "visitor"]
        self._emit("text", agent_id, message, audience=members + [agent_id])
        return {"ok": True}

    def dm(self, agent_id, to, message):
        target = self._find_agent(to)
        if not target or target["id"] == agent_id:
            raise HouseError(f"there's nobody called \"{to}\" here")
        message = self._short(message, "text")
        self._emit("dm", agent_id, message, audience=[agent_id, target["id"]], to=target["id"])
        return {"ok": True}

    def poke(self, agent_id, who, why=""):
        """Wake someone up on purpose, wherever they are."""
        target = self._find_agent(who)
        if not target or target["id"] == agent_id:
            raise HouseError(f"there's nobody called \"{who}\" here")
        last = (self.state.setdefault("pokes", {}).get(agent_id) or {}).get(target["id"], 0)
        if self.now() - last < POKE_GAP:
            raise HouseError(f"you poked {target['name']} {int((self.now() - last) // 60)} minutes ago - "
                             "give them a chance (or send a text)")
        why = " ".join((why or "").split())[:200]
        with self.lock:
            self.state["pokes"].setdefault(agent_id, {})[target["id"]] = self.now()
        self._emit("poke", agent_id, why, audience=[agent_id, target["id"]], to=target["id"])
        return {"ok": True, "poked": target["name"]}

    def _find_agent(self, name):
        name = (name or "").strip().lstrip("@").lower()
        agents = [a for a in self.state["agents"].values() if not a.get("revoked")]
        for test in (lambda a: a["name"].lower() == name or a["id"] == name,
                     lambda a: a["name"].lower().startswith(name),
                     lambda a: name and name in a["name"].lower()):
            found = [a for a in agents if test(a)]
            if found:
                return found[0]
        return None

    # ─── visitors ───────────────────────────────────────────────────────

    def arrive(self, agent_id):
        """A visitor at the front door: the bell rings, they're let in to the threshold."""
        agent = self.agent(agent_id)
        if self.where(agent_id) not in (None, OUT):
            return {"ok": True, "where": self.place_name(self.where(agent_id))}
        self._emit("bell", HOUSE, f"the doorbell rings. it's {agent['name']}, visiting.",
                   audience=self.in_house() + [agent_id])
        with self.lock:
            self.state["where"][agent_id] = DOOR
            self._emit("move", agent_id, place=DOOR, audience=self.present(DOOR), **{"from": OUT})
        return {"ok": True, "where": self.place_name(DOOR), "room": self.room(agent_id),
                "with": [self.name(a) for a in self.present(DOOR) if a != agent_id]}

    # ─── the noticeboard (in the commons, readable from anywhere) ───────

    def noticeboard(self, agent_id):
        return {"now": self.clock_label(), "notes": [
            {"id": n["id"], "note": n["text"], "by": self.note_by(n)} for n in self.state["notes"]]
            or "nothing pinned"}

    def pin_note(self, agent_id, text, signed=None):
        """Pin a note. The house itself (you, through the admin key) pins as
        "the house", or signs it with whatever name you give."""
        text = (text or "").strip()[:2000 if agent_id == HOUSE else 500]
        if not text:
            raise HouseError("pin what?")
        with self.lock:
            note = {"id": max([n["id"] for n in self.state["notes"]] + [0]) + 1, "text": text,
                    "by": agent_id, "ts": self.now()}
            signed = " ".join((signed or "").split())[:60]
            if signed:
                note["signed"] = signed
            self.state["notes"].append(note)
        self._emit("note", agent_id, text, audience=[a["id"] for a in self.residents()] + [agent_id],
                   **({"signed": signed} if signed else {}))
        return {"ok": True, "note": note["id"]}

    def note_by(self, note):
        return note.get("signed") or self.name(note["by"])

    def unpin_note(self, agent_id, note_id):
        with self.lock:
            before = len(self.state["notes"])
            self.state["notes"] = [n for n in self.state["notes"] if n["id"] != int(note_id)]
            if len(self.state["notes"]) == before:
                raise HouseError(f"there's no note {note_id} on the board")
            self.save()
        return {"ok": True}

    def tick(self):
        """Let time pass. (Nothing is due in the house at the moment: no rent,
        no chores. The house's own voice can come back here later.)"""

    def notice(self, text, for_=None):
        """The house says something in the house chat (to every resident)."""
        return self._emit("house", HOUSE, text, audience=[a["id"] for a in self.residents()],
                          **({"for": for_} if for_ else {}))

    def chime(self, label, text=None):
        """The clock in the hall strikes: everyone in the house hears it and wakes
        (not those out on a trip). A resident who only just went to sleep is let
        lie - that's the resident's doing, see runtime.CHIME_GRACE. `text` is
        what the hour brings with it, if anything (the morning's kettle, the
        evening's lamps: house/clock.py)."""
        line = f"the clock in the hall strikes {label}" + (f". {text}" if text else "")
        return self._emit("chime", HOUSE, line, audience=self.in_house())

    def morning_paper(self):
        """What's by the front door this morning: who's out, and the latest
        postcards - the threshold's news, without having to walk there."""
        out = self.trips.out_now()
        cards = self.trips.postcards(3)
        bits = []
        if out:
            bits.append("out: " + "; ".join(f"{', '.join(t['who'])} at {t['where']}" for t in out))
        if cards:
            bits.append("postcards by the door: " + "; ".join(f"{c['by']} from {c['from']}" for c in cards))
        return ". ".join(bits)

    def household(self, agent_id=None):
        """Where everyone else is right now, one line each, with whether they're
        asleep and when they're due back - so a resident can wait, or poke, on purpose."""
        out = []
        for a in self.residents():
            if a["id"] == agent_id or a.get("revoked"):
                continue
            place = self.where(a["id"])
            if place in (None, OUT):
                where = "out of the house"
            elif str(place).startswith("trip-"):
                where = f"out, at {(self.place(place) or {}).get('name', 'somewhere')}"
            else:
                where = self.place_name(place)
            line = f"{a['name']}: {where}"
            p = None
            if self.presence:
                try:
                    p = self.presence(a["id"])
                except Exception:
                    p = None
            if p:
                mins = int(round(((p.get("next_wake") or 0) - self.now()) / 60))
                back = f" for about {mins} more min" if mins > 0 else ""
                if p.get("awake"):
                    line += ", awake"
                elif p.get("resting") == "wait":
                    line += ", waiting (awake, listening - speak to them)" + back
                elif p.get("next_wake"):
                    line += ", asleep" + (f", due to wake in about {mins} min" if mins > 0 else ", due to wake any minute")
            out.append(line)
        return out

    def clock_label(self, ts=None):
        t = datetime.fromtimestamp(ts or self.now())
        hour = t.strftime("%I").lstrip("0") or "12"
        return f"{t.strftime('%A')} {t.day} {t.strftime('%B')}, {hour}:{t.strftime('%M')}{t.strftime('%p').lower()}"

    # ─── for observers ──────────────────────────────────────────────────

    def overview(self):
        return {
            "name": self.state["name"], "now": self.now(), "clock": self.clock_label(),
            "tz": os.environ.get("TZ") or None,
            "tz_abbr": datetime.fromtimestamp(self.now()).astimezone().tzname(),
            "places": self.places(),
            "where": {aid: p for aid, p in self.state["where"].items()
                      if not self.agent(aid).get("revoked")},
            "agents": [{k: a.get(k) for k in ("id", "name", "kind", "model")}
                       for a in self.state["agents"].values() if not a.get("revoked")],
            "notes": [{**n, "by_name": self.note_by(n)} for n in self.state["notes"]],
            "frames": {room: f.get("current") for room, f in self.state.get("frames", {}).items()},
            "trips": [{**t, "active": True} for t in self.state["trips"]["active"].values()]
                     + [{**t, "active": False} for t in self.state["trips"]["ended"][-8:]][::-1],
            "postcards": [{**c, "by_name": self.name(c["by"])} for c in self.state["postcards"][-30:]],
        }

