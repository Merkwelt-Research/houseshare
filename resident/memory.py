"""Memory: how a resident holds more life than fits in one wake.

Four layers, after the shape in Anthropic's "components of agent memory":

    the life log   log.jsonl - the transcript. Everything perceived, done and
                   thought, forever. Searched, never summarised away.
    diaries        memories.json - one entry a day, written at the day's end
                   in the resident's own voice: what happened, who was there,
                   what mattered, what's unresolved. Weeks settle into one.
    notes          notes.md - the small standing layer, read on every wake:
                   who you live with, what's owed, what you want to keep in
                   mind. The resident edits it (the `note` tool); dreaming
                   revises it.
    recall         a tool: search your own life log, journal and diaries for
                   a name or a phrase, and get the lines back with their times.

Dreaming is the background pass that ties them together. It runs while a
resident sleeps, on the first sleep after the day's end (DREAM_HOUR, 10pm by
default: aligned with the 10pm-6am overnight sleep window): it reads the day's log as a whole, writes the diary entry for it,
and revises the notes - correcting
what turned out to be wrong, dropping what no longer matters, keeping what
tomorrow will need. You can't know what will matter when it happens; you
can by the end of the day.

A wake sees: notes (in the user message), the diaries not yet settled into
weeks, then the live stretch of life since the newest diary. While a day's
life is still in context it isn't remembered - there's nothing to remember
yet. Only if a single day outgrows what a wake can hold (LIVE_MAX) is the
oldest part of it remembered early, as a stretch, and the day's dream then
folds that stretch into the diary.

The resident's own model writes its memories. If its provider refuses (it
has happened), a fallback model writes them on its behalf, in its voice,
and the memory says so.

    memories.json  [{id, level, kind, start, end, text, written_by?, merged_into?, made}]
                   level 1: a day (kind "day") or a stretch of one (kind "stretch")
                   level 2: a week   level 3: longer ago
"""

import asyncio
import re
import time
import uuid
from datetime import datetime, timedelta

from . import llm

DREAM_HOUR = 22     # the day ends here; the first sleep after it dreams the day (settings.json: dream_hour)
KEEP_LIVE = 14000   # characters of recent life always kept verbatim
LIVE_MAX = 40000    # a day's live life beyond this: remember the oldest part early
MERGE = 7           # days that settle into a week; weeks into longer ago
MAX_LEVEL = 3
DIARY_WORDS = (250, 600)   # a day's entry: scaled to how much happened
NOTES_WORDS = 350
WORDS = {2: 300, 3: 300}   # settled memories
RECALL_LIMIT = 24

DREAM = """you're {name}. you're asleep, and this is the end of a day of your life.

here is the day ({day}, up to {hour}), exactly as you lived it: what you perceived, what you did (lines with "you →"), what you thought.{earlier}

<day>
{life}
</day>

your notes to self, as they stood at the end of the day (you keep these for yourself; they're read to you every time you wake, so they're for what you'll need, not for everything):

<notes>
{notes}
</notes>

two things, in this order.

### diary
the whole day, from morning to night, as you remember it in the first person (if an <earlier_today> section is above, weave it together with <day> into one complete account): where you were, who was there, what happened, what mattered to you, what you felt or wanted, anything unresolved. you only know what had happened by the end of this day. {diary_words} words at most - more if a lot happened, less if little did.

### notes
your notes to self, revised for tomorrow: the people you live with and how things stand with each of them, anything you said you'd do, what you were wrong about and have corrected, what you want to keep in mind. drop what no longer matters. plain text, {notes_words} words at most. write the whole notes, not a diff.

reply with those two sections and nothing else."""

STRETCH = """you're {name}. this is a stretch of one day of your life, exactly as you lived it: what you perceived, what you did (lines with "you →"), what you thought. the day isn't over; this is only its earlier part.

<life>
{life}
</life>

what do you remember of this stretch? first person, as your own recollection: where you were, who was there, what happened, what mattered, anything unresolved. you only know what had happened by the end of it. {words} words at most. reply with the memory only."""

MERGE_PROMPT = """these are several of your own memories, oldest first:

{memories}

time has passed. let them settle into one broader memory, still in your own voice. keep what still matters - people, places, what changed - and let small details go. keep it under {words} words. reply with the memory only."""

ON_BEHALF = "(you're writing this on behalf of {name}, the AI model {model}, in their voice, because their own model can't. write it as they would.)\n\n"


class Memory:
    def __init__(self, home, render, fallback_model=None, clock=time.time, retry_delay=2.0):
        self.home = home
        self.render = render  # life log entry -> line (the runtime's renderer)
        self.fallback = fallback_model
        self.clock = clock
        self.retry_delay = retry_delay
        self.refused = False  # this model's provider explicitly refuses memory requests

    # ─── storage ────────────────────────────────────────────────────────

    def load(self):
        return self.home._read_json("memories.json", [])

    def save(self, memories):
        self.home._write_json("memories.json", memories)

    def current(self):
        """Memories not yet settled into broader ones, oldest first."""
        return sorted((m for m in self.load() if not m.get("merged_into")), key=lambda m: m["start"])

    def covered_until(self):
        return max((m["end"] for m in self.load()), default=0)

    # ─── reading: what a wake sees ──────────────────────────────────────

    def recollection(self):
        """The memories to put before the live life log, as text (or "")."""
        current = self.current()
        if not current:
            return ""

        def span(m):
            a, b = datetime.fromtimestamp(m["start"]), datetime.fromtimestamp(m["end"])
            if m.get("day"):
                return datetime.strptime(m["day"], "%Y-%m-%d").strftime("%a %d %b")
            if a.date() == b.date():
                return a.strftime("%a %d %b")
            return f"{a.strftime('%a %d %b')} - {b.strftime('%a %d %b')}"
        return "\n\n".join(f"[{span(m)}] {m['text']}" for m in current)

    def recall(self, query, limit=RECALL_LIMIT):
        """Lines of your own life that match `query` (all its words, any
        order, case-insensitive): the life log, your journal, your diaries.
        Oldest first, with their times. For the `recall` tool."""
        words = [w for w in re.findall(r"\w+", (query or "").lower()) if len(w) > 1]
        if not words:
            return []

        def hit(text):
            t = text.lower()
            return all(w in t for w in words)
        found = []
        for e in self.home.log_tail(50000):
            line = self.render(e)
            if line and hit(line):
                when = datetime.fromtimestamp(e["ts"]).strftime("%a %d %b %H:%M")
                found.append((e["ts"], when + " " + re.sub(r"^\d\d:\d\d ", "", line)))
        for j in self.home.journal_entries():
            if hit(j["text"]):
                found.append((j["ts"], datetime.fromtimestamp(j["ts"]).strftime("%a %d %b %H:%M") + " (your journal) " + j["text"]))
        for m in self.load():
            if hit(m["text"]):
                found.append((m["start"], datetime.fromtimestamp(m["start"]).strftime("%a %d %b") + " (your diary) " + m["text"]))
        found.sort(key=lambda x: x[0])
        if len(found) > limit:  # keep the ends: how it started, and the latest
            head, tail = limit // 3, limit - limit // 3
            found = found[:head] + [(0, f"… {len(found) - limit} more …")] + found[-tail:]
        return [line for _, line in found]

    # ─── dreaming ───────────────────────────────────────────────────────

    def _uncovered(self):
        since = self.covered_until()
        return [e for e in self.home.log_tail(50000) if e["ts"] > since]

    def _lines(self, entries):
        return [(e, line) for e in entries if (line := self.render(e)) is not None]

    @staticmethod
    def day_of(ts):
        """Which day a moment belongs to: a day ends at DREAM_HOUR, so the
        evening after it already belongs to the next day. Labelled by the
        date it ends on."""
        return (datetime.fromtimestamp(ts) + timedelta(hours=24 - DREAM_HOUR)).date()

    def days_to_dream(self, include_today=False):
        """The finished days that still have life nobody has remembered,
        oldest first, each as its (date, entries). With `include_today`, the
        current day too - for dreaming before the house is shut down."""
        today = self.day_of(self.clock())
        by_day = {}
        for e in self._uncovered():
            d = self.day_of(e["ts"])
            if d < today or include_today:
                by_day.setdefault(d, []).append(e)
        return sorted(by_day.items())

    def overflow(self):
        """When today's live life is more than a wake can hold: the oldest
        part of it, down to KEEP_LIVE, to be remembered early. Else []."""
        lines = self._lines(self._uncovered())
        total = sum(len(line) for _, line in lines)
        if total <= LIVE_MAX:
            return []
        chunk, used, spare = [], 0, total - KEEP_LIVE
        for e, line in lines:
            if used >= spare * 0.6 and e["kind"] in ("slept", "woke"):
                break  # end on a natural boundary once most of the spare is covered
            if used + len(line) > spare:
                break  # never eat into the KEEP_LIVE that stays verbatim
            chunk.append((e, line))
            used += len(line)
        return chunk

    async def form(self, most=3, include_today=False):
        """Dream: a diary (and revised notes) for each finished day with life
        not yet remembered, up to `most` a sleep; remember the oldest part of
        an overlong day early; then let days settle into weeks. Returns the cost.
        `include_today` dreams the current day as well (before a shutdown)."""
        spent = 0.0
        for day, entries in self.days_to_dream(include_today)[:most]:
            done = await self._dream(day, entries)
            if done is None:
                break
            spent += done
        chunk = self.overflow()
        if chunk:
            done = await self._stretch(chunk)
            spent += done or 0.0
        spent += await self._settle()
        return spent

    async def _dream(self, day, entries):
        """One day's diary, and the notes revised for tomorrow."""
        name = self.home.profile.get("name", self.home.id)
        lines = self._lines(entries)
        life = "\n".join(line for _, line in lines)
        # what's already remembered of this day - a stretch remembered early, or a
        # diary written before the day was over (`dream` before a shutdown, then
        # the evening) - folds into this one, which covers the whole day
        stretches = [m for m in self.current()
                     if (m.get("kind") == "stretch" and self.day_of(m["start"]) == day)
                     or (m.get("kind") == "day" and m.get("day") == day.isoformat())]
        earlier = ""
        if stretches:
            earlier = ("\n\nearlier in the day, which you already remembered as:\n\n<earlier_today>\n"
                       + "\n\n".join(m["text"] for m in stretches)
                       + "\n</earlier_today>")
        lo, hi = DIARY_WORDS
        words = int(min(hi, max(lo, lo + (hi - lo) * len(life) / LIVE_MAX)))
        notes = self.home.notes.strip() or "(empty)"
        hour = datetime.fromtimestamp(entries[-1]["ts"]).strftime("%H:%M")
        prompt = DREAM.format(name=name, day=day.strftime("%A %d %B %Y"), hour=hour, earlier=earlier, life=life,
                              notes=notes, diary_words=words, notes_words=NOTES_WORDS)
        done = await self._write(prompt, words + NOTES_WORDS)
        if not done:
            return None
        text, who, cost = done
        diary, new_notes = _split(text)
        memories = self.load()
        new_id = uuid.uuid4().hex[:10]
        start = min([entries[0]["ts"]] + [s["start"] for s in stretches])
        for m in memories:
            if m["id"] in {s["id"] for s in stretches}:
                m["merged_into"] = new_id
        memories.append({"id": new_id, "level": 1, "kind": "day", "day": day.isoformat(),
                         "start": start, "end": entries[-1]["ts"], "text": diary, "made": time.time(),
                         **({"written_by": who} if who != self.home.profile["model"] else {})})
        self.save(memories)
        if new_notes:
            self.home.write_notes(new_notes)
        self.home.log("memory", f"dreamed: the diary for {day.strftime('%a %d %b')}"
                      + (", notes revised" if new_notes else ""), level=1)
        return cost

    async def _stretch(self, chunk):
        """The oldest part of an overlong day, remembered early. Returns its cost, or None."""
        name = self.home.profile.get("name", self.home.id)
        life = "\n".join(line for _, line in chunk)
        done = await self._write(STRETCH.format(name=name, life=life, words=DIARY_WORDS[0]), DIARY_WORDS[0])
        if not done:
            return None
        text, who, cost = done
        memories = self.load()
        memories.append({"id": uuid.uuid4().hex[:10], "level": 1, "kind": "stretch",
                         "start": chunk[0][0]["ts"], "end": chunk[-1][0]["ts"], "text": text, "made": time.time(),
                         **({"written_by": who} if who != self.home.profile["model"] else {})})
        self.save(memories)
        self.home.log("memory", f"a long day: remembered its first {len(chunk)} moments early", level=1)
        return cost

    async def _settle(self):
        """Days settle into weeks, weeks into longer ago (stretches never
        settle on their own: they fold into their day)."""
        spent = 0.0
        for level in range(1, MAX_LEVEL):
            group = [m for m in self.current() if m["level"] == level and m.get("kind") != "stretch"]
            if len(group) < MERGE:
                continue
            group = group[:MERGE]
            listed = "\n\n".join(f"- {m['text']}" for m in group)
            done = await self._write(MERGE_PROMPT.format(memories=listed, words=WORDS[level + 1]), WORDS[level + 1])
            if not done:
                continue
            text, who, cost = done
            spent += cost
            memories = self.load()
            new_id = uuid.uuid4().hex[:10]
            ids = {m["id"] for m in group}
            for m in memories:
                if m["id"] in ids:
                    m["merged_into"] = new_id
            memories.append({"id": new_id, "level": level + 1, "kind": "week" if level == 1 else "long ago",
                             "start": group[0]["start"], "end": group[-1]["end"], "text": text, "made": time.time(),
                             **({"written_by": who} if who != self.home.profile["model"] else {})})
            self.save(memories)
            self.home.log("memory", f"let {len(group)} memories settle into one", level=level + 1)
        return spent

    @staticmethod
    def _is_refusal(error):
        msg = str(error).lower()
        return any(k in msg for k in ("refus", "content_filter", "anti-distill", "safety", "blocked by"))

    async def _write(self, prompt, words):
        """Ask the resident's own model (or the fallback on explicit provider
        refusal / exhausted retries) to write. Returns (text, written_by, cost)
        or None.

        Thinking/reasoning models count reasoning tokens inside `max_tokens`,
        so we give a generous ceiling (min 4096) and retry empty or transient
        failures on the resident's own model before ever using the fallback.
        Only an explicit provider refusal sets `self.refused = True`."""
        profile = self.home.profile
        model = profile["model"]
        base_tokens = max(4096, words * 6)
        hi_tokens = max(8192, words * 10)
        reason = "provider refused"

        if not self.refused:
            # Ladder for the resident's own model: generous budget -> larger budget
            # without reasoning param -> larger budget with low reasoning.
            plans = [
                (base_tokens, "low"),
                (hi_tokens, "off"),
                (hi_tokens, "low"),
            ]
            for attempt, (tok, reas) in enumerate(plans):
                try:
                    msg, cost = await llm.chat(model, [{"role": "user", "content": prompt}],
                                               max_tokens=tok, reasoning=reas)
                except llm.LLMError as e:
                    self.home.log("error", f"couldn't form a memory ({model}): {e}")
                    if self._is_refusal(e):
                        self.refused = True
                        reason = f"refused: {e}"
                        break
                    reason = str(e)
                    if attempt + 1 < len(plans) and self.retry_delay > 0:
                        await asyncio.sleep(self.retry_delay * (attempt + 1))
                    continue
                out = (msg.get("content") or "").strip()
                if out:
                    return out, model, cost
                reason = f"empty reply at max_tokens={tok} reasoning={reas}"
                self.home.log("error", f"couldn't form a memory ({model}): {reason}")
                if attempt + 1 < len(plans) and self.retry_delay > 0:
                    await asyncio.sleep(self.retry_delay)

        if self.fallback and self.fallback != model:
            fb_prompt = ON_BEHALF.format(name=profile.get("name"), model=model) + prompt
            try:
                msg, cost = await llm.chat(self.fallback, [{"role": "user", "content": fb_prompt}],
                                           max_tokens=base_tokens, reasoning="low")
            except llm.LLMError as e:
                self.home.log("error", f"couldn't form a memory ({self.fallback}): {e}")
                return None
            out = (msg.get("content") or "").strip()
            if out:
                self.home.log("memory", f"wrote via fallback {self.fallback} ({reason})", level=1)
                return out, self.fallback, cost
        return None


def _split(text):
    """A dream's reply into (diary, notes). Without the markers, it's all diary
    and the notes are left as they were."""
    m = re.split(r"^\s*#{1,4}\s*notes\s*$", text, maxsplit=1, flags=re.I | re.M)
    diary = re.sub(r"^\s*#{1,4}\s*diary\s*$", "", m[0], flags=re.I | re.M).strip()
    notes = m[1].strip() if len(m) > 1 else ""
    return diary or text.strip(), notes
