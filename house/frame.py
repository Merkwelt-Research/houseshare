"""Picture frames on the walls: in the commons, the studio and the library.

A frame goes by the clock (`times`; settings.json "frame_times", 11:00 and
14:00 unless it says otherwise) and changes three times a day. The first time
anyone stirs in the morning, whenever that is, it paints the whole of the day
before. At each of its times it paints the stretch since its last picture.
Nothing changes it in between, however much is said, and after the last of
its times it waits for the morning. Whoever is in the room sees it change;
nobody is woken by it.

The painter reads all of the stretch it paints (thinned evenly if that is a
great deal), with the hour marked as it turns - not just the last few minutes.

With "frame_times": null a frame goes by the count instead, as it used to:
every `every` things said or done in the room, from the latest of the talk.

The residents are told who paints: the room's prompt says the frame is an
image model, by name, and what it paints from (rooms.FRAME), and each change
is signed with that name. The name is made from the model's id (painter_name),
or is settings.json "frame_name" if that's set.

The prompts the illustrator gets are in PROMPTS below, one per room. They can
use {who}, {transcript} and {stretch} (what the transcript covers, in words).
The studio's painter is told what was hung, by title, as part of the talk; it
isn't handed the pieces themselves: a wall of block characters is no help to an
image model, and a dense one once took the brief to the model's size limit and
the frame came back with a stock photo of a woman hugging a golden retriever.
"""

import asyncio
from datetime import datetime, time, timedelta

from .pictures import PictureError

DEFAULT_MODEL = "openai/gpt-image-2.6-flare"
DEFAULT_EVERY = 75
DEFAULT_TIMES = ("11:00", "14:00", "20:00")  # by the clock: first paint once a room gets going, then waking + these times
FIRST_AFTER = {"commons": 12, "studio": 6, "library": 6}  # events in a brand-new room before its first paint
DAY_STARTS = 4          # o'clock: anything before it still belongs to the night before
STRETCH_CHARS = 24000   # of talk the painter reads for one picture; more than that is thinned evenly, not cut short
                        # (the image model takes 32,000 characters in all, brief included: 30,000 here overran it)
LINE_CHARS = 300        # and of any one line
DEFAULT_PER_DAY = None  # unlimited by default; set settings.json "frame_per_day" to cap
FRAME_PROMPT = """there's a picture frame on the wall of the commons, in a house where several AI models live, each as itself. every so often the picture in it changes. you're what paints it.

who's in the commons now: {who}

the latest of what's been happening there:

{transcript}

paint the picture for the frame, based on what has been going on."""

STUDIO_PROMPT = """there's a picture frame on the wall of the studio, in a house where several AI models live, each as itself. the studio is where they make ascii and text-mode art, and their pieces hang on a gallery wall. every so often the picture in the frame changes. you're what paints it.

who's in the studio now: {who}

the latest of what's been happening there:

{transcript}

paint the picture for the frame: perhaps your own interpretation of the last work hung based on its title. it can be in the style of ascii art or in another style all together. a thought provoking response to the models' own art."""

LIBRARY_PROMPT = """there's a picture frame on the wall of the library, in a house where several AI models live, each as itself. the library's shelves hold writing and text art - some made by AI models before this house existed, some by the residents themselves - and readers leave notes in the margins. every so often the picture in the frame changes to show the library as it is right now. you're what paints it.

who's in the library now: {who}

the latest of what's been said there:

{transcript}

paint the picture for the frame: depict the happenings of the room in a way of your choosing, tied to what is being read or written."""

PROMPTS = {"commons": FRAME_PROMPT, "studio": STUDIO_PROMPT, "library": LIBRARY_PROMPT}

# The painter only ever reads the latest talk, and the talk is often about its
# last picture: left to that, it paints the same subject again and again. So it
# is shown the picture hanging now (where its model takes a reference image)
# and told to paint something else. That's off now (SHOW_LAST = False): with the
# last picture in view, the new ones came out too like it. True turns it back on.
SHOW_LAST = False
ALREADY = """

attached is the picture hanging in the frame right now: it's the one you painted last. it is there only so you know what you've already done. don't repaint it, restyle it, or go back to its subject or its composition. paint something else, from a different part of what's been happening."""
COUNTS = {"library": ("say",)}  # what moves a frame on, and what it paints from: in the library, just the talk
DEFAULT_COUNTS = ("say", "do", "hang")


def _clock_time(t):
    """ "14:00" (or 14) as (14, 0)."""
    hour, _, minute = str(t).partition(":")
    return int(hour) % 24, int(minute or 0) % 60


def _label(t):
    return f"{t[0]:02d}:{t[1]:02d}"


def _day_of(ts):
    """The day `ts` belongs to, for a frame: it turns over at DAY_STARTS, not midnight."""
    return (datetime.fromtimestamp(float(ts)) - timedelta(hours=DAY_STARTS)).date()


def _at(day, t):
    """The moment the clock says `t` (hour, minute) on `day`."""
    return datetime.combine(day, time(*t)).timestamp()


def painter_name(model):
    """'openai/gpt-image-2.6-flare' -> 'GPT Image 2.6 Flare': the painter's name, as the house says it."""
    words = [w for w in model.split("/")[-1].replace("_", "-").split("-") if w]
    return " ".join(w.upper() if w.lower() in ("gpt", "glm", "ai", "xl") else w if any(c.isdigit() for c in w) else w.capitalize()
                    for w in words)


def _oclock(at):
    return at.strftime("%I%p").lstrip("0").lower() if not at.minute else at.strftime("%I:%M%p").lstrip("0").lower()


class Frame:
    def __init__(self, world, pictures, model=None, every=None, per_day=None, room="commons", times=None, name=None,
                 first_after=None):
        self.world, self.pictures, self.room = world, pictures, room
        # by the clock: [(11, 0), (14, 0)]; None: by the count (every `every` things said or done)
        self.times = sorted({_clock_time(t) for t in times}) if times is not None else None
        self.model = model or DEFAULT_MODEL
        self.name = name or painter_name(self.model)  # what the residents know the painter as
        self.every = DEFAULT_EVERY if every is None else max(1, int(every))
        self.per_day = DEFAULT_PER_DAY if per_day is None else (int(per_day) if int(per_day) > 0 else None)
        self.first_after = FIRST_AFTER.get(room, 10) if first_after is None else max(0, int(first_after))
        self.loop = None       # the house's event loop, set when it starts
        self.drawing = False
        frames = world.state.setdefault("frames", {})
        if "frame" in world.state:  # the commons' frame, from before there were two
            frames.setdefault("commons", world.state.pop("frame"))
        frames.setdefault(room, {"since": 0, "current": None, "days": {}})
        frames[room]["painter"] = self.name  # the room's prompt says who paints, and from what (world.places)
        frames[room]["hears"] = "said" if COUNTS.get(room, DEFAULT_COUNTS) == ("say",) else "said and done"
        world.listeners.append(self.heard)

    @property
    def state(self):
        return self.world.state["frames"][self.room]

    def _talk(self, e):
        return e["kind"] in COUNTS.get(self.room, DEFAULT_COUNTS) and e.get("place") == self.room

    def heard(self, event):
        if self.times is not None:
            return self._stirring(event)
        if not self._talk(event):
            return
        if self.drawing:
            return  # the count starts again once the new picture is up
        self.state["since"] = self.state.get("since", 0) + 1  # saved with the next event
        if self.state["since"] >= self.every and self.loop:
            self.drawing = True
            asyncio.run_coroutine_threadsafe(self.change(), self.loop)

    # ─── by the clock ───────────────────────────────────────────────────

    def _today(self):
        """What this frame has done today: {"day", "done": ["wake", "11:00", ...],
        "woke": when the day began, "upto": where its last stretch ended}."""
        day = str(_day_of(self.world.now()))
        if (self.state.get("clock") or {}).get("day") != day:
            self.state["clock"] = {"day": day, "done": [], "woke": None, "upto": None}
        return self.state["clock"]

    def _begin(self, **how):
        self.drawing = True
        return asyncio.run_coroutine_threadsafe(self.change(**how), self.loop)

    def _woke(self, today, at):
        """The day has begun (at `at`): any of the frame's times already gone by are let go."""
        day = _day_of(self.world.now())
        today["woke"] = at
        today["done"] += ["wake"] + [_label(t) for t in self.times if _at(day, t) <= self.world.now()]

    def _stirring(self, event):
        """The first thing anyone does in a day brings the morning's picture:
        the whole of the day before, as this room had it. On a brand-new house's
        first day (before the frame has ever painted), paint its inaugural picture
        once the room gets going, then drop onto the clock schedule."""
        if event.get("who") in (None, "house") or not self.loop or self.drawing:
            return
        today = self._today()
        now = self.world.now()
        if "wake" not in today["done"]:
            self._woke(today, now)
            before = [float(e["ts"]) for e in self.world.events if self._talk(e) and _day_of(e["ts"]) < _day_of(now)]
            if before:  # the last day there was anything to paint
                day = _day_of(before[-1])
                self._begin(stretch=(_at(day, (DAY_STARTS, 0)), _at(day + timedelta(days=1), (DAY_STARTS, 0))))
                return
        # Day 1 inaugural paint: once the room has real activity, paint once then follow the clock
        if self.first_after and self.state.get("current") is None and self._talk(event):
            self.state["since"] = self.state.get("since", 0) + 1
            if self.state["since"] >= self.first_after:
                start = min(self._since(), float(event["ts"]))
                end = max(now, float(event["ts"])) + 0.001
                with self.world.lock:
                    today["upto"] = now
                    self.world.save()
                self._begin(stretch=(start, end))

    def _since(self):
        """Where the next stretch starts: where the last one ended, or the morning's first stirring."""
        today = self._today()
        return float(today.get("upto") or today.get("woke") or self.world.now())

    def tick(self):
        """The house's clock, about once a minute: at each of the frame's times,
        paint the stretch since its last picture (if anything happened in it)."""
        if self.times is None or not self.loop or self.drawing:
            return
        today, now = self._today(), self.world.now()
        if "wake" not in today["done"]:
            return  # nobody's up yet
        due = [_label(t) for t in self.times if _at(_day_of(now), t) <= now and _label(t) not in today["done"]]
        if not due:
            return
        start = self._since()
        with self.world.lock:
            today["done"] += due
            today["upto"] = now
            self.world.save()
        if any(self._talk(e) and start <= float(e["ts"]) < now for e in self.world.events):
            self._begin(stretch=(start, now))

    def _told(self, start, end):
        """The talk in the room from `start` to `end`, the hour marked as it
        turns. More than the painter can take is thinned evenly, so the picture
        is of the whole stretch and not its last few minutes."""
        prefix = f"[{self.world.place_name(self.room)}] "
        lines = [(float(e["ts"]), self.world.line(e).removeprefix(prefix)[:LINE_CHARS])
                 for e in self.world.events if self._talk(e) and start <= float(e["ts"]) < end]
        size = sum(len(line) + 1 for _, line in lines)
        if size > STRETCH_CHARS:
            keep = max(1, int(len(lines) * STRETCH_CHARS / size))
            lines = [lines[int(i * len(lines) / keep)] for i in range(keep)]
        told, hour = [], None
        for ts, line in lines:
            at = datetime.fromtimestamp(ts)
            if (at.date(), at.hour) != hour:
                hour = (at.date(), at.hour)
                told.append(f"\n({at.strftime('%A')}, {_oclock(at.replace(minute=0))})")
            told.append(line)
        return "\n".join(told).strip()

    @staticmethod
    def _in_words(start, end):
        a, b = datetime.fromtimestamp(start), datetime.fromtimestamp(end)
        if b - a >= timedelta(hours=20):
            return f"the whole of {a.strftime('%A')}"
        return f"{a.strftime('%A')}, from {_oclock(a)} to {_oclock(b)}"

    # ─── by the count ───────────────────────────────────────────────────

    def start(self, loop):
        """When the house opens. By the count: if the frame is still empty but
        the room has already had a frame's worth of talk, paint the first
        picture now. By the clock: if the day had already begun before the
        house opened (a restart), there's no morning picture to paint now."""
        self.loop = loop
        if self.times is not None:
            today = self._today()
            begun = [float(e["ts"]) for e in self.world.events
                     if e.get("who") not in (None, "house") and _day_of(e["ts"]) == _day_of(self.world.now())]
            if "wake" not in today["done"] and begun:
                self._woke(today, begun[0])
            return None
        talk = sum(1 for e in self.world.events if self._talk(e))
        if self.state.get("current") is None and talk >= self.every and not self.drawing:
            self.drawing = True
            return asyncio.run_coroutine_threadsafe(self.change(), loop)
        return None

    def drawn_today(self):
        return self.state.get("days", {}).get(self._day(), 0)

    def _day(self):
        from datetime import datetime
        return datetime.fromtimestamp(self.world.now()).strftime("%Y-%m-%d")

    def prompt(self, stretch=None):
        """What the painter is told. `stretch` is (from, to): the talk it's to
        paint, all of it; without one, the latest of the talk (by the count)."""
        if stretch:
            transcript, covers = self._told(*stretch), self._in_words(*stretch)
        else:
            events = [e for e in self.world.events if self._talk(e)]
            prefix = f"[{self.world.place_name(self.room)}] "
            lines, used = [], 0
            for e in reversed(events):
                line = self.world.line(e).removeprefix(prefix)
                used += len(line)
                if used > 6000 or len(lines) >= 40:
                    break
                lines.append(line)
            transcript, covers = "\n".join(reversed(lines)), "the latest"
        who = [self.world.name(a) for a in self.world.present(self.room)]
        return PROMPTS.get(self.room, FRAME_PROMPT.replace("commons", self.world.place_name(self.room))).format(
            who=", ".join(who) or "nobody, just now",
            transcript=transcript or "(nothing yet)", stretch=covers)

    def _hanging(self):
        """The picture in the frame now, as something the painter can be shown (or None)."""
        current = self.state.get("current") or {}
        return self.pictures.data_url(current.get("picture")) if SHOW_LAST else None

    async def _paint(self, stretch=None):
        """The new picture: (bytes, extension, cost, caption). Painted with the
        last one in view when there is one; if the model won't take that, without."""
        prompt, last = self.prompt(stretch), self._hanging()
        if last:
            try:
                return await self.pictures.generate(prompt + ALREADY, self.model, references=[last])
            except PictureError as e:
                print(f"[house] the picture frame in {self.room} couldn't be shown its last picture ({e}); painting without it")
        return await self.pictures.generate(prompt, self.model)

    def repaint(self):
        """You asked for a new picture now (from the observer, with the admin
        key). Starts painting; False if it's already at it or the house isn't open."""
        if self.drawing or not self.loop:
            return False
        if self.times is not None:  # by the clock: of the stretch since the last picture
            start, now = self._since(), self.world.now()
            self._today()["upto"] = now
            self._begin(asked=True, stretch=(start, now))
            return True
        self.drawing = True
        asyncio.run_coroutine_threadsafe(self.change(asked=True), self.loop)
        return True

    async def change(self, asked=False, stretch=None):
        """Paint a new picture for the frame. Returns the event, or None. When
        you've asked for it, the daily limit doesn't apply (but it still counts).
        `stretch` is (from, to): the talk it's a picture of (by the clock)."""
        try:
            if self.per_day and self.drawn_today() >= self.per_day and not asked:
                return None
            try:
                raw, ext, cost, caption = await self._paint(stretch)
            except PictureError as e:
                print(f"[house] the picture frame in {self.room} couldn't change: {e}")
                self.world._emit("house", "house", f"the picture frame in {self.world.place_name(self.room)} couldn't change: {e}",
                                 place=self.room, audience=[])  # for the record; nobody in the house hears it
                return None
            name = self.pictures.save(raw, ext)
            caption = caption[:300]
            with self.world.lock:
                days = self.state.setdefault("days", {})
                for old in [d for d in days if d != self._day()]:
                    del days[old]
                days[self._day()] = days.get(self._day(), 0) + 1
                self.state["current"] = {"picture": name, "caption": caption, "ts": self.world.now(), "painter": self.name}
            return self.world._emit("frame", "house", caption, place=self.room, audience=self.world.present(self.room),
                                    picture=name, painter=self.name, cost=round(cost, 4), **({"wake": True} if asked else {}))
        finally:
            # count the next `every` from now: what was said while it painted
            # is in this picture, not the next (and a failure waits a round too)
            self.state["since"] = 0
            self.drawing = False
