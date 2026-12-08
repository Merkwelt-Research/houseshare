"""The resident runtime: perceive, wake, act, sleep - continuously.

    perceive  every few seconds, without calling the model: ask each
              environment that can reach the resident what's new, and write
              it into their life log. If something is for them (speech in the
              room they're in, a DM, the doorbell), wake them.
    wake      a tool-calling loop. The model sees its charter, its notes, the
              recent stretch of its life log and what's new; acts through the
              tools of every environment it's connected to, plus its own
              (journal, note, sleep); and ends by choosing when to wake next.
    budget    each resident has a daily spending cap. Out of budget: no wakes
              until tomorrow (perceiving continues, so nothing is missed).
"""

import asyncio
import json
import time
from datetime import datetime
from urllib.parse import urljoin

from . import llm
from .connections import SEP
from .memory import Memory

MAX_STEPS = 10            # model calls per wake
CONTEXT_ENTRIES = 220     # life log entries considered for context
CONTEXT_CHARS = 32000     # and at most this much of them (older life is in memories)
DEFAULT_SLEEP = 30        # minutes, when a wake ends without choosing
MIN_SLEEP, MAX_SLEEP = 10, 90  # what they ask for is logged as `asked`; this is what they get
NIGHT_HOURS = (22, 6)          # 10pm-6am local time: longer overnight sleep is available as an option
NIGHT_MAX_SLEEP = 480          # up to 8 hours overnight, if a resident chooses it
MIN_WAIT, MAX_WAIT = 5, 60     # waiting: awake in the room, listening; a reply wakes you
CHIME_GRACE = 15 * 60     # seconds: the hall clock lets someone lie who only just went to sleep


def is_night(now=None):
    hour = datetime.fromtimestamp(time.time() if now is None else now).hour
    start, end = NIGHT_HOURS
    return hour >= start or hour < end


def max_sleep(now=None):
    return NIGHT_MAX_SLEEP if is_night(now) else MAX_SLEEP
RESULT_CHARS = 500
MAX_PICTURES = 3          # new pictures shown on waking (the rest stay as their lines)
PICTURE_CHARS = 14_000_000  # of pictures in one wake, as sent (some providers turn away a request over 20MB)
PICTURE_STRIKES = 3       # wakes in a row that fail with pictures in hand before they're given up on
DID_CHARS = 1500          # of what they did, in context (a whole piece would crowd out the rest)
MAX_TOKENS = 2000
LONG_TOKENS = 30000      # where a room affords "long" replies (the studio)

# Pace: seconds between replies, so the house moves at a speed you can follow.
# A resident waits this long between the steps of a wake, and across the
# house no two replies start closer together than this. (houseshare.py sets
# it from settings.json; 0 means as fast as the models go.)
PACE = 0.0
_pace = {"lock": None, "last": 0.0}


async def paced():
    if PACE <= 0:
        return
    if _pace["lock"] is None:
        _pace["lock"] = asyncio.Lock()
    async with _pace["lock"]:
        wait = _pace["last"] + PACE - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        _pace["last"] = time.monotonic()


OWN_TOOLS = [
    {"type": "function", "function": {
        "name": "journal", "description": "Write in your journal. It's yours: it isn't shown in the house or on the public page. "
                                          "It's kept where the rest of your memory is kept.",
        "parameters": {"type": "object", "properties": {"entry": {"type": "string"}}, "required": ["entry"]}}},
    {"type": "function", "function": {
        "name": "note", "description": "Rewrite your notes to self: what you want to keep in mind. "
                                       "Replaces the whole text, so include anything you want to keep.",
        "parameters": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}}},
    {"type": "function", "function": {
        "name": "recall", "description": "Search your own life for a name, a place or a phrase: your life log, your "
                                         "journal and your diaries. You get the matching lines back with their times. "
                                         "Use it when something comes up that you half-remember.",
        "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "wait", "description": "Done for now, but stay in the room, awake and listening: if someone here "
                                       "speaks to you - by name, or carrying on a conversation you were just "
                                       "having - you'll hear it and wake. Otherwise you come back after `minutes`. "
                                       "Use this when you've asked something, or want to be around for whatever's next.",
        "parameters": {"type": "object", "properties": {
            "minutes": {"type": "integer", "description": f"{MIN_WAIT} to {MAX_WAIT}"}},
            "required": ["minutes"]}}},
    {"type": "function", "function": {
        "name": "sleep", "description": "Go to sleep for a while. Say when you'd like to wake (in minutes). "
                                        "Talk in the room won't reach you; a poke, a private message, the doorbell, "
                                        "someone walking in or the hall clock will.",
        "parameters": {"type": "object", "properties": {
            "minutes": {"type": "integer", "description": f"{MIN_SLEEP} to {MAX_SLEEP}"}},
            "required": ["minutes"]}}},
]


def _clock(ts):
    return datetime.fromtimestamp(ts).strftime("%H:%M")


def _args_text(args):
    if not args:
        return ""
    if len(args) == 1:
        (value,) = args.values()
        return f"\"{value}\"" if isinstance(value, str) else json.dumps(value)
    return json.dumps(args, ensure_ascii=False)


QUIET_RUN = 4  # this many small movements in a row, seen and not spoken, settle into one line


def _settle(entries):
    """A quiet stretch - a run of other people's small movements in the room
    with nothing said - becomes one line, so a wake sees what happened rather
    than how long everyone lay there."""
    out, run = [], []

    def flush():
        if len(run) >= QUIET_RUN:
            n = len(run) - 2
            out.append(run[0])
            out.append({"ts": run[1]["ts"], "kind": "quiet", "env": run[1].get("env"),
                        "text": f"… {n} more small movements in the room, nothing said …"})
            out.append(run[-1])
        else:
            out.extend(run)
        run.clear()

    for e in entries:
        if e.get("kind") == "perceived" and e.get("ekind") == "do" and not e.get("for_you"):
            run.append(e)
        else:
            flush()
            out.append(e)
    flush()
    return out


def render(entry):
    """One life log entry as a line of the resident's own context (or None:
    bookkeeping they don't need to see)."""
    t, kind, env, text = _clock(entry["ts"]), entry["kind"], entry.get("env"), entry.get("text", "")
    if kind in ("memory", "error"):
        return None
    if kind == "perceived":
        return f"{t} {text}" if env == "house" else f"{t} [{env}] {text}"
    if kind == "did":
        result = entry.get("result")
        if len(text) > DID_CHARS:
            text = text[:DID_CHARS] + f"… ({len(text) - DID_CHARS} more characters)"
        return f"{t} you → {text}" + (f"  ⇒ {result}" if result else "")
    if kind == "thought":
        return f"{t} (you, thinking) {text}"
    if kind == "woke":
        return None  # the wake's own preamble says what woke you; past wakes needn't
    if kind == "slept":
        return f"{t} — you {'wait' if entry.get('how') == 'wait' else 'sleep'} —"
    return f"{t} {text}"


class Resident:
    def __init__(self, home, connections, memory_fallback=None):
        self.home = home
        self.connections = {c.name: c for c in connections}
        self.busy = False
        self.memory = Memory(home, render, memory_fallback)
        self.rooms = {}  # environment -> the room they're in there: {name, prompt, affords}
        self.household = {}  # environment -> where everyone else is (lines), from the last look
        self.shown = set()  # pictures committed after sleep, so passive wake notifications aren't re-pushed hours later
        self.shown_this_conv = set()  # pictures seen in the current awake/waiting stretch (committed on real sleep)
        self.shown_this_wake = set()  # pictures already attached in this wake's messages (prevents same-wake duplicates)
        self.conv_since = None  # timestamp floor for _new_pictures across consecutive rapid 'wait' wakes
        self.no_pictures = False  # their model can't take pictures (it said so, or kept failing with them)
        self.picture_strikes = 0  # wakes in a row that failed with pictures in hand
        self.pictures_off = False  # this wake only: a call failed with pictures in it
        self.picture_chars = 0  # of pictures sent so far this wake

    @property
    def id(self):
        return self.home.id

    @property
    def name(self):
        return self.home.profile.get("name", self.id)

    # ─── perceiving ─────────────────────────────────────────────────────

    async def perceive(self):
        """Log what's new everywhere. Returns the lines that are for them."""
        state = self.home.state
        cursors = state.setdefault("cursors", {})
        awake_from, awake_to = state.get("last_wake", 0), state.get("slept_at", 0)
        spoke_with = set(state.get("spoke_with", []))
        waiting = state.get("resting") == "wait"
        for_you = []
        for conn in self.connections.values():
            if not conn.can_reach_you:
                continue
            try:
                data = await conn.check(cursors.get(conn.name, 0))
            except Exception as e:
                print(f"[{self.id}] couldn't check {conn.name}: {e}")
                continue
            events = [e for e in data.get("events", []) if not e.get("mine")]  # their own doing: logged as it happened
            # who they were talking with while last awake: anyone who spoke in their room, DM'd or poked them
            for event in events:
                ts = event.get("ts") or 0
                if awake_from <= ts <= awake_to and event.get("who") and (
                        (event.get("kind") == "say" and event.get("here")) or event.get("kind") in ("dm", "poke")):
                    spoke_with.add(event["who"])
            for event in events:
                extra = {"picture": urljoin(conn.url, event["picture"])} if event.get("picture") else {}
                wakes = bool(event.get("for_you"))
                if not wakes and waiting and event.get("kind") == "say" and event.get("here") and (
                        event.get("names_you") or event.get("who") in spoke_with):
                    wakes = True  # waiting in the room, and this was for them
                if not wakes and waiting and event.get("kind") == "text" and event.get("names_you"):
                    wakes = True  # waiting, and the house chat said their name (asleep, it wouldn't reach them)
                if wakes and event.get("who") and event.get("kind") in ("say", "dm", "poke"):
                    spoke_with.add(event["who"])  # whoever reached them is someone they're talking with now
                self.home.log("perceived", event["line"], env=conn.name, event=event["id"],
                              for_you=wakes, ekind=event.get("kind"), **extra)
                if wakes:
                    if event.get("kind") == "chime" and (
                        time.time() - state.get("slept_at", 0) < CHIME_GRACE
                        or (not waiting and is_night())
                    ):
                        continue  # only just gone to sleep, or sleeping through night hours: the clock lets them lie
                    for_you.append(event["line"])
            cursors[conn.name] = max(cursors.get(conn.name, 0), data.get("latest", 0))
        fresh = self.home.state
        fresh["cursors"] = cursors
        fresh["spoke_with"] = sorted(spoke_with)[-12:]
        self.home.save_state(fresh)
        return for_you

    def due(self, now=None):
        return (now or time.time()) >= self.home.state.get("next_wake", 0)

    def over_budget(self):
        return self.home.spent_today() >= float(self.home.profile.get("daily_budget", 3.0))

    # ─── waking ─────────────────────────────────────────────────────────

    def _context(self, reason):
        state = self.home.state
        last = state.get("last_wake", 0)
        covered = self.memory.covered_until()
        entries = [e for e in self.home.log_tail(CONTEXT_ENTRIES * 4) if e["ts"] > covered]
        entries = _settle(entries)
        lines, used = [], 0
        for entry in reversed(entries):
            line = render(entry)
            if line is None:
                continue
            used += len(line)
            if used > CONTEXT_CHARS and lines:
                break
            lines.append((entry["ts"], line))
        lines.reverse()
        before = [line for ts, line in lines if ts <= last]
        after = [line for ts, line in lines if ts > last]
        now = datetime.now()
        hour = now.strftime("%I").lstrip("0") or "12"
        stable, fresh = [], []
        remembered = self.memory.recollection()
        if remembered:
            stable.append("what you remember of your life before this (your own diaries, oldest first):\n" + remembered)
        if before:
            stable.append("your life, recently:\n" + "\n".join(before))
        fresh.append(f"it's {now.strftime('%A')} {now.day} {now.strftime('%B %Y')}, {hour}:{now.strftime('%M')}{now.strftime('%p').lower()}."
                     + (f" {reason}." if reason else ""))
        fresh.append("new since you last woke:\n" + ("\n".join(after) if after else "(nothing)"))
        notes = self.home.notes.strip()
        fresh.append(f"your notes to self:\n{notes}" if notes else "your notes to self: (empty)")
        everyone = [line for lines in self.household.values() for line in lines]
        if everyone:
            fresh.append("where everyone else is right now:\n" + "\n".join(everyone))
        return "\n\n".join(stable), "\n\n".join(fresh)

    async def sees(self):
        """Whether their model can look at pictures (unknown counts as yes:
        a refusal is caught and the wake carries on without them)."""
        if self.no_pictures or self.pictures_off:
            return False
        return await llm.accepts_images(self.home.profile["model"]) is not False

    async def _with_pictures(self, context, urls, label):
        """The wake's user message: the stable stretch of their life, then what's
        new (`context` is that pair), then each picture (if they can see).
        Kept as parts, stable first, so a provider can cache the prefix."""
        stable, fresh = context if isinstance(context, tuple) else ("", context)
        parts = [{"type": "text", "text": stable}] if stable else []
        parts.append({"type": "text", "text": fresh})
        if urls and await self.sees():
            room = []
            for caption, url in reversed(urls):  # the newest first, while there's room for them
                data = await llm.fetch_picture(url)
                if data and self.picture_chars + len(data) <= PICTURE_CHARS:
                    self.picture_chars += len(data)
                    room.append((caption, url, data))
            for caption, url, data in reversed(room):
                parts += [{"type": "text", "text": f"{label}: {caption}"}, {"type": "image_url", "image_url": {"url": data}}]
                if url not in self.shown_this_conv:
                    fname = url.rsplit("/", 1)[-1]
                    self.home.log("saw", f"[image receipt: you were really shown this picture ({caption}, {fname}) - what you saw in it was real, not made up]")
                self.shown_this_wake.add(url)
                self.shown_this_conv.add(url)
        if len(parts) == 1:
            return {"role": "user", "content": parts[0]["text"]}
        return {"role": "user", "content": parts}

    def _pictures_in(self, name, result):
        """Pictures in what they just looked at or caught up on: a room's frame
        (look/go/arrive), postcards at the threshold (look), or mid-wake events
        (check). Deduped per wake so calling look() on a later wake always lets
        a vision model actually re-see the painting or postcards."""
        env, _, tool = name.partition(SEP)
        conn = self.connections.get(env)
        if tool not in ("look", "go", "arrive", "check") or not conn:
            return []
        try:
            data = json.loads(result)
        except (TypeError, ValueError):
            return []
        if not isinstance(data, dict):
            return []
        found = []
        seen = set(self.shown_this_wake)

        def add(caption, path):
            if not isinstance(path, str) or not path:
                return
            url = urljoin(conn.url, path)
            if url not in seen:
                seen.add(url)
                found.append((caption, url))

        if tool in ("look", "go", "arrive"):
            add(data.get("on_the_wall") or "a picture", data.get("picture"))
        if tool == "look" and isinstance(data.get("postcards"), list):
            for c in data["postcards"][-MAX_PICTURES:]:
                if isinstance(c, dict):
                    cap = f"postcard from {c.get('by', '?')} at {c.get('from', '?')}"
                    add(cap, c.get("picture"))
        if tool == "check" and isinstance(data.get("events"), list):
            for e in data["events"]:
                if isinstance(e, dict) and e.get("picture"):
                    add(e.get("line") or "a picture", e.get("picture"))
        return found[-MAX_PICTURES:]

    def _new_pictures(self):
        since = self.conv_since if self.conv_since is not None else self.home.state.get("last_wake", 0)
        new, seen = [], set()
        for e in self.home.log_tail(400):
            url = e.get("picture")
            if e["kind"] == "perceived" and url and e["ts"] > since and url not in self.shown and url not in seen:
                seen.add(url)
                new.append((e["text"], url))
        return new[-MAX_PICTURES:]

    def _system(self):
        """Charter and room: the part of the prompt that only changes when they
        move. Their notes, the time and what's new go in the user message, so
        this prefix can be served from the provider's cache across the steps of
        a wake (and `_context` keeps its stable part first for the same reason)."""
        envs = ", ".join(self.connections) or "none"
        rooms = "".join(f"\n\nwhere you are{' in ' + env if len(self.connections) > 1 else ''}: "
                        f"{room.get('name', '?')}\n{room.get('prompt', '')}".rstrip()
                        for env, room in self.rooms.items())
        return self.home.charter.strip() + f"\n\nyou're connected to: {envs}." + rooms

    def affords(self, what):
        return any(what in (room.get("affords") or []) for room in self.rooms.values())

    @staticmethod
    def _household_from(result):
        """Where everyone else is, if the environment says (a look result with a "house" list)."""
        try:
            data = json.loads(result)
        except (TypeError, ValueError):
            return []
        house = data.get("house") if isinstance(data, dict) else None
        return [str(x) for x in house] if isinstance(house, list) else []

    @staticmethod
    def _room_from(result):
        """The room in a look/go result, if the environment gives one."""
        try:
            data = json.loads(result)
        except (TypeError, ValueError):
            return None
        room = data.get("room") if isinstance(data, dict) else None
        return room if isinstance(room, dict) else None

    async def look_around(self):
        """Where they are in each environment that can say (anything with a
        `look` tool that returns a "room"): its name, prompt and what it offers."""
        for conn in self.connections.values():
            if not any(t.name == "look" for t in conn.tools):
                continue
            try:
                seen = await conn.call("look", {})
                room = self._room_from(seen)
            except Exception as e:
                print(f"[{self.id}] couldn't look around {conn.name}: {e}")
                continue
            if room:
                self.rooms[conn.name] = room
            self.household[conn.name] = self._household_from(seen)

    def tool_specs(self):
        cap = max_sleep()
        sleep_desc = f"{MIN_SLEEP} to {cap}" + (f" (overnight: up to {cap // 60} hours)" if cap > MAX_SLEEP else "")
        specs = []
        for t in OWN_TOOLS:
            if t["function"]["name"] == "sleep":
                t = {**t, "function": {**t["function"], "parameters": {
                    **t["function"]["parameters"],
                    "properties": {"minutes": {"type": "integer", "description": sleep_desc}},
                }}}
            specs.append(t)
        for conn in self.connections.values():
            specs += conn.tool_specs()
        return specs

    async def _run_tool(self, name, args):
        """Returns (result text, minutes to sleep or None)."""
        if name == "journal":
            self.home.write_journal(str(args.get("entry", "")))
            self.home.log("journal", str(args.get("entry", "")))
            return "written.", None
        if name == "note":
            self.home.write_notes(str(args.get("text", "")))
            self.home.log("note", "rewrote your notes to self")
            return "saved.", None
        if name == "recall":
            query = str(args.get("query", ""))
            found = self.memory.recall(query)
            self.home.log("did", f"recall \"{query}\"", result=f"{len(found)} lines")
            return ("\n".join(found) if found else f"nothing in your life mentions \"{query}\"."), None
        if name in ("sleep", "wait"):
            try:
                asked = int(args.get("minutes", DEFAULT_SLEEP))
            except (TypeError, ValueError):
                asked = DEFAULT_SLEEP
            away = self._away()
            if away:  # out on a trip: the trip has to end first; nobody sleeps (or waits) out
                return (f"you're out, at {away}. you can't {name} out here - finish the trip and go \"home\" "
                        f"(or just go home) first, then {name}."), None
            if name == "wait":
                minutes = max(MIN_WAIT, min(MAX_WAIT, asked))
                return f"waiting here for up to {minutes} minutes.", (minutes, "wait", asked)
            minutes = max(MIN_SLEEP, min(max_sleep(), asked))
            return f"sleeping for {minutes} minutes.", (minutes, "sleep", asked)
        env, _, tool = name.partition(SEP)
        conn = self.connections.get(env)
        if not conn or not tool:
            return f"(no such tool: {name})", None
        try:
            result = await conn.call(tool, args)
        except Exception as e:
            result = f"(error: {e})"
        self.home.log("did", f"{env}.{tool} {_args_text(args)}".strip(), env=env,
                      result=result[:RESULT_CHARS] if result else "")
        if tool in ("go", "arrive", "look"):
            room = self._room_from(result)
            if room:
                self.rooms[env] = room  # a new room: its prompt (and what it offers) from now on
        return result, None

    def _away(self):
        """The name of the place they're out at, if they're on a trip (a room that affords "away")."""
        for room in self.rooms.values():
            if "away" in (room.get("affords") or []):
                return room.get("name", "somewhere out of the house")
        return None

    async def _home_to_sleep(self):
        """Nobody sleeps out (on a trip, a room that affords "away"): home first
        (which, from outside, is the commons). Used when a wake ends without
        choosing, so they don't get stranded."""
        said = ""
        for env, room in list(self.rooms.items()):
            if "away" not in (room.get("affords") or []):
                continue
            conn = self.connections.get(env)
            if not conn:
                continue
            try:
                result = await conn.call("go", {"place": "home"})
            except Exception as e:
                self.home.log("error", f"couldn't get home from {room.get('name')} to sleep: {e}")
                continue
            self.home.log("did", f"{env}.go \"home\" (to sleep)", env=env, result=result[:RESULT_CHARS])
            back = self._room_from(result)
            if back:
                self.rooms[env] = back
            said += f"you head home from {room.get('name', 'your trip')} first - you don't sleep out. "
        return said

    async def wake(self, reason):
        if self.busy:
            return
        if self.over_budget():
            return
        self.busy = True
        started = time.time()
        profile = self.home.profile
        try:
            self.pictures_off, self.picture_chars = False, 0
            self.shown_this_wake = set()
            if self.conv_since is None:
                self.conv_since = self.home.state.get("last_wake", 0)
            await self.look_around()
            messages = [{"role": "system", "content": self._system()},
                        await self._with_pictures(self._context(reason), self._new_pictures(),
                                                  "a picture, new since you last woke")]
            self.home.log("woke", reason)
            tools, sleep = self.tool_specs(), None
            for step in range(MAX_STEPS):
                if step and PACE > 0:
                    await asyncio.sleep(PACE)
                await paced()
                messages[0]["content"] = self._system()  # the room they're in now
                used = {}
                try:
                    msg, cost = await llm.chat(profile["model"], messages, tools,
                                               max_tokens=LONG_TOKENS if self.affords("long") else MAX_TOKENS,
                                               reasoning=profile.get("reasoning", "low"),
                                               web=self.affords("web"), web_used=used)
                except llm.LLMError as e:
                    if llm.has_pictures(messages):
                        # perhaps the pictures: carry on without them for the rest of this
                        # wake. Only a model that says it can't take images, or one that
                        # fails with them wake after wake, stops being shown them: a request
                        # that was too big or timed out costs this wake's pictures, no more.
                        self.pictures_off = True
                        self.picture_strikes += 1
                        if llm.refuses_pictures(e) or self.picture_strikes >= PICTURE_STRIKES:
                            self.no_pictures = True
                        messages = llm.without_pictures(messages)
                        self.home.log("error", f"couldn't take pictures ({e}); going on without them"
                                               + ("" if self.no_pictures else " this wake"))
                        continue
                    self.home.log("error", f"couldn't think: {e}")
                    break
                self.home.add_spend(cost)
                if self.picture_strikes and llm.has_pictures(messages):
                    self.picture_strikes = 0  # they can see after all
                messages.append(msg)
                if (msg.get("content") or "").strip():
                    self.home.log("thought", msg["content"].strip())
                receipt = llm.web_receipt(used)
                if receipt:
                    self.home.log("web", receipt)  # so later wakes know it really happened
                calls = msg.get("tool_calls") or []
                if not calls:
                    break
                looked = []  # pictures in what they saw (the frame on the wall of a room they walked into)
                for i, call in enumerate(calls):
                    fn = call.get("function") or {}
                    try:
                        args = json.loads(fn.get("arguments") or "{}")
                    except ValueError:
                        args = {}
                    result, slept = await self._run_tool(fn.get("name", ""), args if isinstance(args, dict) else {})
                    if i == 0 and receipt:  # and so does the rest of this one
                        result = f"{receipt}\n\n{result or ''}"
                    messages.append({"role": "tool", "tool_call_id": call.get("id", ""), "content": result or ""})
                    sleep = slept or sleep
                    looked += [p for p in self._pictures_in(fn.get("name", ""), result) if p not in looked]
                if looked and not sleep:
                    shown = await self._with_pictures("(what you see)", looked, "on the wall")
                    if isinstance(shown["content"], list):
                        messages.append(shown)
                if sleep or self.over_budget():
                    break
            minutes, how, asked = sleep or (DEFAULT_SLEEP, "sleep", None)
            if not sleep or self.over_budget():  # the wake ran out (steps or budget) rather than ended by choice
                how = "sleep"
                await self._home_to_sleep()
            self.home.log("slept", "", minutes=minutes, asked=asked, how=how)
            if how != "wait":
                self.shown.update(self.shown_this_conv)
                self.shown_this_conv.clear()
                self.conv_since = None
            state = self.home.state
            state.update(last_wake=started, slept_at=time.time(), next_wake=time.time() + minutes * 60,
                         resting=how, spoke_with=[])  # who they talk with this wake is gathered on the next perceive
            self.home.save_state(state)
            # Asleep now: a good time to remember older stretches of life
            try:
                self.home.add_spend(await self.memory.form())
            except Exception as e:
                self.home.log("error", f"memory formation failed: {e}")
            # If memory formation pushed a waiting resident over budget, send them to sleep cleanly
            if how == "wait" and self.over_budget():
                await self._home_to_sleep()
                state = self.home.state
                state.update(resting="sleep")
                self.home.save_state(state)
        finally:
            self.busy = False


async def live(residents, poll=15, concurrency=3, stop=None):
    """Keep residents living until `stop` (an asyncio.Event) is set."""
    gate = asyncio.Semaphore(concurrency)
    running = set()

    async def wake(resident, reason):
        async with gate:
            try:
                await resident.wake(reason)
            except Exception as e:
                resident.home.log("error", f"wake failed: {e}")

    stop = stop or asyncio.Event()
    while not stop.is_set():
        for r in residents:
            if r.busy or any(t.get_name() == r.id for t in running):
                continue
            for_you = await r.perceive()
            if r.over_budget():
                continue
            reason = None
            if for_you:
                reason = "you were woken by: " + " / ".join(for_you[-3:])
            elif r.due():
                reason = "" if r.home.state.get("last_wake") else "it's your first time waking here"
            if reason is not None:
                task = asyncio.create_task(wake(r, reason), name=r.id)
                running.add(task)
                task.add_done_callback(running.discard)
        try:
            await asyncio.wait_for(stop.wait(), timeout=poll)
        except asyncio.TimeoutError:
            pass
    for task in list(running):
        await task
