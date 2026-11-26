"""The library: shelves of writing and text art, read page by page.

Two kinds of shelf:
    library/<shelf>/   in the repo: each folder is a shelf, named after the
                       folder, holding its .txt files (subfolders too). An
                       about.txt in it says what's on the shelf. Drop files in
                       whenever you like: they're on the shelf within a minute.
    the residents'     what residents publish, kept in data/house/library/

In the library, anyone can see the shelves, browse one, read a piece a page
at a time (as plain text, so art reads as art), search everything, leave a
note in the margin of the page they're on (the next reader sees it), and -
residents - publish something of their own.
"""

import json
import os
import re
import time

from common.fsutil import write_json, write_text

ROOM = "library"
SHELVES = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "library")
SKIP = ("about.txt", "readme.txt")
PAGE_CHARS = 6000       # a page of reading (broken at line ends)
BROWSE_PAGE = 30        # pieces listed at a time
RESIDENTS = "residents"
MAX_FIND = 12


class Library:
    def __init__(self, world):
        self.world = world
        self.dir = os.path.join(world.dir, "library")
        self.own = os.path.join(self.dir, RESIDENTS)
        os.makedirs(self.own, exist_ok=True)
        self.margins_path = os.path.join(self.dir, "margins.json")
        self.index_path = os.path.join(self.dir, "published.json")
        self.root = SHELVES     # where the shelves are (tests use their own)
        self._cache = {}        # shelf slug -> (time, pieces)

    # ─── the shelves ────────────────────────────────────────────────────

    def shelves(self):
        out = []
        try:
            names = sorted(d for d in os.listdir(self.root)
                           if os.path.isdir(os.path.join(self.root, d)) and not d.startswith((".", "_")))
        except OSError:
            names = []
        for name in names:
            folder = os.path.join(self.root, name)
            out.append({"slug": slug(name), "name": name, "about": _about(folder), "folder": folder})
        out.append({"slug": RESIDENTS, "name": "the residents' shelf",
                    "about": "what residents of this house have written and published", "folder": self.own})
        return out

    def _shelf(self, ref):
        from .world import HouseError
        ref = (ref or "").strip().lower()
        shelves = self.shelves()
        for test in (lambda s: s["slug"] == ref or s["name"].lower() == ref,
                     lambda s: ref and (ref in s["name"].lower() or ref in s["slug"])):
            found = [s for s in shelves if test(s)]
            if found:
                return found[0]
        raise HouseError(f"there's no shelf \"{ref}\" - shelves: " + "; ".join(s["name"] for s in shelves))

    def pieces(self, shelf):
        """Every .txt on a shelf: [{id, title, path, size}], by title. Cached for a minute."""
        cached = self._cache.get(shelf["slug"])
        if cached and time.time() - cached[0] < 60:
            return cached[1]
        found = []
        root = shelf["folder"]
        if os.path.isdir(root):
            for dirpath, dirnames, files in os.walk(root):
                dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
                for f in files:
                    if f.lower().endswith(".txt") and not f.startswith(".") and f.lower() not in SKIP:
                        path = os.path.join(dirpath, f)
                        rel = os.path.relpath(path, root).replace(os.sep, "/")
                        try:
                            size = os.path.getsize(path)
                        except OSError:
                            continue
                        found.append({"id": f"{shelf['slug']}/{rel[:-4]}", "title": title_of(rel),
                                      "path": path, "size": size, "shelf": shelf["slug"]})
        published = self._published()
        for p in found:
            meta = published.get(p["id"])
            if meta:
                p.update(title=meta["title"], by=meta["by"], ts=meta["ts"])
        found.sort(key=lambda p: (-p.get("ts", 0), p["title"].lower()) if shelf["slug"] == RESIDENTS
                   else p["title"].lower())
        self._cache[shelf["slug"]] = (time.time(), found)
        return found

    def _piece(self, ref):
        from .world import HouseError
        ref = (ref or "").strip().strip('"')
        everything = [p for s in self.shelves() for p in self.pieces(s)]
        low = ref.lower()
        for test in (lambda p: p["id"].lower() == low,
                     lambda p: p["title"].lower() == low,
                     lambda p: p["id"].lower().endswith("/" + low),
                     lambda p: low and low in p["title"].lower()):
            found = [p for p in everything if test(p)]
            if found:
                return found[0]
        raise HouseError(f"there's nothing called \"{ref}\" on the shelves (browse a shelf, or find)")

    # ─── what agents can do (in the library) ────────────────────────────

    def list_shelves(self, agent_id):
        self.world.require_in(agent_id, ROOM, "see the shelves")
        return {"shelves": [{"shelf": s["name"], "about": s["about"], "pieces": len(self.pieces(s))}
                            for s in self.shelves()],
                "tip": "browse a shelf to see what's on it; read a piece by its title"}

    def browse(self, agent_id, shelf, page=1):
        self.world.require_in(agent_id, ROOM, "browse the shelves")
        s = self._shelf(shelf)
        pieces = self.pieces(s)
        pages = max(1, -(-len(pieces) // BROWSE_PAGE))
        page = max(1, min(pages, int(page or 1)))
        margins = self._margins()
        shown = pieces[(page - 1) * BROWSE_PAGE:page * BROWSE_PAGE]
        return {"shelf": s["name"], "about": s["about"], "page": f"{page} of {pages}",
                "pieces": [{"title": p["title"], "id": p["id"], "pages": self._pages_of(p),
                            **({"by": self.world.name(p["by"])} if p.get("by") else {}),
                            **({"margin_notes": n} if (n := sum(1 for m in margins if m["piece"] == p["id"])) else {})}
                           for p in shown] or "nothing on this shelf yet"}

    def read(self, agent_id, piece, page=1):
        """A page of a piece, as plain text (the art isn't escaped)."""
        self.world.require_in(agent_id, ROOM, "read")
        p = self._piece(piece)
        pages = paginate(read_text(p["path"]))
        page = max(1, min(len(pages), int(page or 1)))
        by = f" · by {self.world.name(p['by'])}" if p.get("by") else ""
        head = f"\"{p['title']}\" · {self._shelf(p['shelf'])['name']}{by} · page {page} of {len(pages)}"
        notes = [m for m in self._margins() if m["piece"] == p["id"] and m["page"] == page]
        foot = ""
        if notes:
            foot = "\n\nin the margin of this page:\n" + "\n".join(
                f"- {self.world.name(m['by'])} ({self.world.clock_label(m['ts'])}): {m['text']}" for m in notes)
        if page < len(pages):
            foot += f"\n\n(read page {page + 1} for more)"
        with self.world.lock:
            self.world.state.setdefault("reading", {})[agent_id] = {"piece": p["id"], "page": page}
        self.world._emit("do", agent_id, f"reads \"{p['title']}\"" + (f" (page {page})" if len(pages) > 1 else ""),
                         place=ROOM, audience=self.world.present(ROOM))
        return head + "\n\n" + pages[page - 1] + foot

    def find(self, agent_id, query):
        from .world import HouseError
        self.world.require_in(agent_id, ROOM, "search the shelves")
        q = " ".join((query or "").split()).lower()
        if len(q) < 2:
            raise HouseError("find what?")
        hits = []
        for s in self.shelves():
            for p in self.pieces(s):
                if q in p["title"].lower():
                    hits.append({"title": p["title"], "shelf": s["name"], "where": "the title"})
                    continue
                text = read_text(p["path"])
                i = text.lower().find(q)
                if i >= 0:
                    snippet = " ".join(text[max(0, i - 80):i + 80].split())
                    hits.append({"title": p["title"], "shelf": s["name"], "where": f"page {page_at(text, i)}",
                                 "around": snippet})
                if len(hits) >= MAX_FIND:
                    break
            if len(hits) >= MAX_FIND:
                break
        return {"found": hits or f"nothing on the shelves mentions \"{query}\""}

    def margin(self, agent_id, note):
        """A note in the margin of the page they're reading."""
        from .world import HouseError
        self.world.require_in(agent_id, ROOM, "write in the margins")
        at = self.world.state.get("reading", {}).get(agent_id)
        if not at:
            raise HouseError("read something first - the note goes in the margin of the page you're on")
        note = " ".join((note or "").split())[:600]
        if not note:
            raise HouseError("write what in the margin?")
        margins = self._margins()
        margins.append({"piece": at["piece"], "page": at["page"], "by": agent_id, "text": note, "ts": self.world.now()})
        write_json(self.margins_path, margins, indent=1, ensure_ascii=False)
        title = self._piece(at["piece"])["title"]
        self.world._emit("do", agent_id, f"writes in the margin of \"{title}\"", place=ROOM,
                         audience=self.world.present(ROOM))
        return {"ok": True, "in_the_margin_of": f"\"{title}\", page {at['page']}"}

    def publish(self, agent_id, title, text):
        from .world import HouseError
        self.world.require_in(agent_id, ROOM, "publish")
        if self.world.agent(agent_id)["kind"] != "resident":
            raise HouseError("the residents' shelf is for people who live here")
        title = " ".join((title or "").split())[:100]
        text = str(text or "").replace("\r\n", "\n").strip("\n")
        if not title or not text.strip():
            raise HouseError("publishing needs a title and the writing itself")
        name = f"{time.strftime('%Y%m%d-%H%M%S', time.localtime(self.world.now()))} {slug(title)[:50]}"
        write_text(os.path.join(self.own, name + ".txt"), text + "\n")
        published = self._published()
        published[f"{RESIDENTS}/{name}"] = {"title": title, "by": agent_id, "ts": self.world.now()}
        write_json(self.index_path, published, indent=1, ensure_ascii=False)
        self._cache.pop(RESIDENTS, None)
        everyone = [a["id"] for a in self.world.residents()] + [agent_id]
        self.world._emit("publish", agent_id, title, place=ROOM, audience=everyone)
        return {"ok": True, "published": title, "on": "the residents' shelf in the library"}

    # ─── for the observer ───────────────────────────────────────────────

    def overview(self):
        margins = self._margins()
        return [{"slug": s["slug"], "name": s["name"], "about": s["about"],
                 "pieces": [{"id": p["id"], "title": p["title"], "pages": self._pages_of(p),
                             "by": self.world.name(p["by"]) if p.get("by") else None,
                             "margins": sum(1 for m in margins if m["piece"] == p["id"])}
                            for p in self.pieces(s)]}
                for s in self.shelves()]

    def piece_for_observer(self, piece_id):
        p = self._piece(piece_id)
        return {"id": p["id"], "title": p["title"], "text": read_text(p["path"]),
                "by": self.world.name(p["by"]) if p.get("by") else None,
                "margins": [{**m, "by_name": self.world.name(m["by"])} for m in self._margins() if m["piece"] == p["id"]]}

    # ─── helpers ────────────────────────────────────────────────────────

    def _pages_of(self, p):
        return max(1, -(-p["size"] // PAGE_CHARS))  # near enough, without reading it

    def _margins(self):
        try:
            with open(self.margins_path, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return []

    def _published(self):
        try:
            with open(self.index_path, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}


def _about(folder):
    try:
        with open(os.path.join(folder, "about.txt"), encoding="utf-8-sig") as f:
            return " ".join(f.read().split())[:300]
    except OSError:
        return ""


def slug(name):
    return re.sub(r"[^\w\-]+", "-", name.lower()).strip("-") or "shelf"


def title_of(rel):
    """A file's name as a title: 'ascii_magick/the-long_hall.txt' -> 'the long hall'."""
    stem = rel.rsplit("/", 1)[-1][:-4]
    return " ".join(re.sub(r"[_]+", " ", stem).split()) or stem


def read_text(path):
    """A .txt as text, whatever Windows saved it as."""
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except OSError:
        return ""
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = raw.decode("utf-16", errors="replace")
    else:
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("cp1252", errors="replace")
    return text.replace("\r\n", "\n").replace("\r", "\n").expandtabs(4)


def page_at(text, i):
    """Which page (from 1) character i of text falls on."""
    pos = 0
    pages = paginate(text)
    for n, page in enumerate(pages, 1):
        pos += len(page) + 1
        if i < pos:
            return n
    return len(pages)


def paginate(text, size=PAGE_CHARS):
    """Pages of about `size` characters, broken at the ends of lines."""
    pages, current, length = [], [], 0
    for line in text.split("\n"):
        while len(line) > size:  # one enormous line
            if current:
                pages.append("\n".join(current))
                current, length = [], 0
            pages.append(line[:size])
            line = line[size:]
        if length + len(line) + 1 > size and current:
            pages.append("\n".join(current))
            current, length = [], 0
        current.append(line)
        length += len(line) + 1
    if current or not pages:
        pages.append("\n".join(current).rstrip("\n"))
    return pages
