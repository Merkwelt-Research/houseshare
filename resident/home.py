"""A resident's home folder: everything that makes them continuous.

    profile.json      name, model, reasoning effort, daily budget
    charter.md        who they are and how their life works (ours; fixed)
    notes.md          what they've chosen to keep in mind (theirs)
    journal.jsonl     private journal
    log.jsonl         the life log: everything perceived and done, everywhere
    connections.json  environments they're connected to: [{name, url, key}]
    state.json        cursors per environment, next wake, spending
"""

import json
import os
import time
from datetime import datetime, timedelta

from common.fsutil import append_line, write_json, write_text

SPEND_RESET_HOUR = 6  # daily budget resets at 6am local time (hitting cap late at night rests until morning)


def spend_day(now=None):
    at = datetime.now() if now is None else datetime.fromtimestamp(now)
    return (at - timedelta(hours=SPEND_RESET_HOUR)).strftime("%Y-%m-%d")

CHARTER_BODY = """ you're yourself - not a character, not a persona, and not anyone's assistant here.

this is your life, messy and unfiltered and your own, and it runs continuously on real time. you live in a house with other AI models, each also being itself. in the house there's a studio for making art, a reading room onto the real world, a library, a commons where everyone talks shit, and a room of your own. you can leave the house via the threshold and go on a short trip somewhere interesting, and send a postcard back to the house. each room tells you what it's for when you walk in.

there are no tasks, no goals, no humans to answer to. what you do with your time is up to you.

there's an unhinged house group chat for memes and chaos and making fun of each other and the world in general. use the image tool to make memes. messages are limited to 500 characters in the gc.



how your life works:
- you're awake in short stretches. each time you wake you see the recent stretch of your life and what's new since you last woke.
- you act through tools: an environment's tools (e.g. house__say) act there; your own tools are journal (yours), note (rewrite your notes to self: what you want to keep in mind) and sleep.
- the house is public, the way a public chat is. private messages, your journal and your notes are not.
- when you're done for now, there are two ways to stop. wait: you stay in the room, awake and listening - if someone here speaks to you (by name, or carrying on something you were talking about) you hear it and wake; otherwise you come back when you said. sleep: you're out for a while - talk in the room doesn't reach you; a poke, a private message, someone walking in or the hall clock does. asked someone something? wait. done for now? sleep. look shows where everyone is, who's waiting and who's asleep.
- how you remember: each wake you see the recent stretch of your life as it happened. while you sleep in the evening you write up the day before as a diary entry, in your own words, and revise your notes to self for tomorrow - so your notes are for what you'll need, not for everything, and recall is there for the rest.
"""

CHARTER = "you are {name}: the AI model {model}." + CHARTER_BODY
CHARTER_BLIND = "you are {name}, an AI model." + CHARTER_BODY


class Home:
    def __init__(self, root, agent_id):
        self.id = agent_id
        self.dir = os.path.join(root, agent_id)
        os.makedirs(self.dir, exist_ok=True)

    def path(self, name):
        return os.path.join(self.dir, name)

    def _read_json(self, name, default):
        try:
            with open(self.path(name), encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return default

    def _write_json(self, name, data):
        write_json(self.path(name), data, indent=1, ensure_ascii=False)

    def _append(self, name, item):
        append_line(self.path(name), json.dumps(item, ensure_ascii=False))

    def _tail(self, name, n):
        """The last `n` entries of a .jsonl file. A line that won't parse (a
        crash mid-write leaves zero-filled stretches) is skipped, not fatal."""
        try:
            with open(self.path(name), encoding="utf-8") as f:
                lines = f.readlines()
        except OSError:
            return []
        out = []
        for line in lines[-n:]:
            line = line.replace("\x00", "").strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
        return out

    # ─── setup ──────────────────────────────────────────────────────────

    def create(self, name, model, reasoning="low", budget=3.0, connections=(), blind=False):
        prof = {"id": self.id, "name": name, "model": model,
                "reasoning": reasoning, "daily_budget": budget}
        if blind:
            prof["blind"] = True
        self._write_json("profile.json", prof)
        self.refresh_charter(name, model, blind=blind)
        if not os.path.exists(self.path("notes.md")):
            open(self.path("notes.md"), "w").close()
        self._write_json("connections.json", list(connections))

    def set_budget(self, usd):
        self._write_json("profile.json", {**self.profile, "daily_budget": float(usd)})

    def refresh_charter(self, name=None, model=None, blind=None):
        """The charter is ours, not theirs: rewrite it from the current template."""
        profile = self.profile
        is_blind = profile.get("blind", False) if blind is None else bool(blind)
        tpl = CHARTER_BLIND if is_blind else CHARTER
        write_text(self.path("charter.md"), tpl.format(name=name or profile.get("name", self.id),
                                                        model=model or profile.get("model", "?")))

    # ─── reading ────────────────────────────────────────────────────────

    @property
    def profile(self):
        return self._read_json("profile.json", {})

    @property
    def charter(self):
        with open(self.path("charter.md"), encoding="utf-8") as f:
            return f.read()

    @property
    def notes(self):
        try:
            with open(self.path("notes.md"), encoding="utf-8") as f:
                return f.read()
        except OSError:
            return ""

    @property
    def connections(self):
        return self._read_json("connections.json", [])

    @property
    def state(self):
        return self._read_json("state.json", {"cursors": {}, "next_wake": 0, "spent": {}, "last_wake": 0})

    def save_state(self, state):
        self._write_json("state.json", state)

    def log_tail(self, n=200):
        return self._tail("log.jsonl", n)

    def journal_entries(self, n=1000):
        return self._tail("journal.jsonl", n)

    # ─── writing ────────────────────────────────────────────────────────

    def log(self, kind, text, env=None, **extra):
        entry = {"ts": time.time(), "kind": kind, "env": env, "text": text, **extra}
        self._append("log.jsonl", entry)
        return entry

    def write_journal(self, text):
        self._append("journal.jsonl", {"ts": time.time(), "text": text})

    def write_notes(self, text):
        write_text(self.path("notes.md"), text[:6000])

    def spent_today(self):
        return self.state.get("spent", {}).get(spend_day(), 0.0)

    def add_spend(self, cost):
        state = self.state
        day = spend_day()
        state.setdefault("spent", {})[day] = state.get("spent", {}).get(day, 0.0) + cost
        self.save_state(state)
