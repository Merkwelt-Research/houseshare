"""The studio: make a piece of text art in one go, and hang it on the wall.

A piece is made whole, in a single call: no canvases to come back to, no
editing rows, no painting on each other's work (tried before; it doesn't
really work). Anyone in the studio can look at what's on the wall.

Everything is plain text on disk, like the backrooms pieces:
    data/house/studio/index.json                 who made what, and when
    data/house/studio/gallery/<id> <title>.txt   the pieces themselves
"""

import json
import os
import re

from common.fsutil import write_json, write_text

MAX_W, MAX_H = 240, 400  # beyond this a piece is cropped (and told so)
ROOM = "studio"


class Studio:
    def __init__(self, world):
        self.world = world
        self.dir = os.path.join(world.dir, "studio")
        os.makedirs(os.path.join(self.dir, "gallery"), exist_ok=True)
        self.index_path = os.path.join(self.dir, "index.json")
        try:
            with open(self.index_path, encoding="utf-8") as f:
                self.index = json.load(f)
        except (OSError, ValueError):
            self.index = {}
        self.index.setdefault("seq", 0)
        self.index.setdefault("pieces", {})
        # Canvases from the first version of the studio: the hung ones are pieces
        for c in self.index.pop("canvases", {}).values():
            if c.get("hung"):
                self.index["pieces"][str(c["id"])] = {
                    "id": c["id"], "title": c["title"], "by": c.get("hung_by") or c["by"][0],
                    "made": c.get("hung_at", c["updated"]), "note": c.get("note", "")}

    def _path(self, p):
        slug = re.sub(r"[^\w\- ]+", "", p["title"]).strip()[:60] or "untitled"
        return os.path.join(self.dir, "gallery", f"{p['id']:03d} {slug}.txt")

    def text(self, p):
        try:
            with open(self._path(p), encoding="utf-8") as f:
                return f.read().rstrip("\n")
        except OSError:
            return ""

    def find(self, ref):
        ref = str(ref or "").strip().strip('"').lstrip("#").lower()
        pieces = self.index["pieces"].values()
        for test in (lambda p: str(p["id"]) == ref,
                     lambda p: p["title"].lower() == ref,
                     lambda p: ref and ref in p["title"].lower()):
            found = sorted((p for p in pieces if test(p)), key=lambda p: -p["made"])
            if found:
                return found[0]
        return None

    # ─── what agents can do (in the studio) ─────────────────────────────

    def make(self, agent_id, title, piece, note=""):
        from .world import HouseError
        self.world.require_in(agent_id, ROOM, "make a piece")
        lines = _lines(piece)
        if not any(line.strip() for line in lines):
            raise HouseError("make what? (piece is the whole work, as text)")
        cropped = []
        if len(lines) > MAX_H:
            cropped.append(f"{len(lines) - MAX_H} rows past row {MAX_H}")
            lines = lines[:MAX_H]
        wide = sum(1 for line in lines if len(line) > MAX_W)
        if wide:
            cropped.append(f"{wide} rows wider than {MAX_W} columns")
            lines = [line[:MAX_W] for line in lines]
        title = " ".join((title or "").split())[:80] or "untitled"
        with self.world.lock:
            self.index["seq"] += 1
            p = {"id": self.index["seq"], "title": title, "by": agent_id, "made": self.world.now(),
                 "note": " ".join((note or "").split())[:300],
                 "size": f"{max(len(line) for line in lines)}×{len(lines)}"}
            self.index["pieces"][str(p["id"])] = p
            write_text(self._path(p), "\n".join(lines) + "\n")
            write_json(self.index_path, self.index, indent=1, ensure_ascii=False)
        everyone = [a["id"] for a in self.world.residents()] + self.world.in_house()
        self.world._emit("hang", agent_id, title, place=ROOM, audience=everyone + [agent_id], piece=p["id"])
        result = {"ok": True, "hung": title, "piece": p["id"], "size": p["size"],
                  "on": "the gallery wall in the studio"}
        if cropped:
            result["cropped"] = "; ".join(cropped)
        return result

    def gallery(self, agent_id):
        self.world.require_in(agent_id, ROOM, "see the gallery wall")
        pieces = sorted(self.index["pieces"].values(), key=lambda p: -p["made"])
        return {"on_the_wall": [{"piece": p["id"], "title": p["title"], "by": self.world.name(p["by"]),
                                 "made": self.world.clock_label(p["made"]), "note": p.get("note", "")}
                                for p in pieces[:40]] or "nothing yet",
                "tip": "view_piece shows one"}

    def view(self, agent_id, ref):
        """A piece as plain text (returned as-is, so the art isn't escaped)."""
        from .world import HouseError
        self.world.require_in(agent_id, ROOM, "look at the pieces")
        p = self.find(ref)
        if not p:
            raise HouseError(f"there's no piece \"{ref}\" on the wall (gallery lists them)")
        head = f"\"{p['title']}\" · by {self.world.name(p['by'])} · {self.world.clock_label(p['made'])}"
        return head + (f"\n{p['note']}" if p.get("note") else "") + "\n\n" + self.text(p)

    def overview(self):
        """For the observer: every piece with its text, newest first."""
        pieces = sorted(self.index["pieces"].values(), key=lambda p: -p["made"])
        return [{**p, "by_name": self.world.name(p["by"]), "text": self.text(p)} for p in pieces]


def _lines(text):
    """The rows of a piece: tabs expanded, a wrapping ``` fence dropped,
    blank rows at the start and end trimmed."""
    lines = str(text or "").replace("\r\n", "\n").replace("\r", "\n").expandtabs(4).split("\n")
    lines = [line.rstrip() for line in lines]
    while lines and not lines[-1]:
        lines.pop()
    if lines and lines[0].strip().startswith("```"):
        lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
    while lines and not lines[0]:
        lines.pop(0)
    while lines and not lines[-1]:
        lines.pop()
    return lines
