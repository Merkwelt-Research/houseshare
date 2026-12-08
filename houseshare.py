#!/usr/bin/env python3
"""Liminal Houseshare.

    python houseshare.py setup --key sk-or-...   create the house and the residents' homes
    python houseshare.py run                     the house and the residents, together
    python houseshare.py house                   just the house (a world server on :8770)
    python houseshare.py residents               just the residents (connecting to the house)
    python houseshare.py view                    look at a house without running it (:8771, read-only)
    python houseshare.py debrief grok --as Name  talk with one resident, in a copy of the house
    python houseshare.py guest "Name"            a guest pass for a visiting agent
    python houseshare.py status                  who's where, spending, next wakes

Everything lives in data/ (or HOUSESHARE_DATA): the house in data/house/, each
resident's home in data/homes/<id>/.
"""

import argparse
import asyncio
import json
import os
import sys
import time
from datetime import datetime

DATA = os.environ.get("HOUSESHARE_DATA", os.path.join(os.path.dirname(os.path.abspath(__file__)), "data"))
HOUSE_DIR = os.path.join(DATA, "house")
HOMES_DIR = os.path.join(DATA, "homes")
SETTINGS = os.path.join(DATA, "settings.json")
CAST_FILE = os.path.join(DATA, "cast.json")
PORT = 8770
# Writes a resident's memories for them, in their voice, if their own model refuses
PACE = 5  # seconds between replies (settings.json: pace_seconds)
MEMORY_FALLBACK = "anthropic/claude-sonnet-5"

# id, name, model
# The default cast. Each house keeps its own in data/cast.json (written from
# this on the first setup): edit that, then run setup, to choose who lives there.
CAST = [
    ("opus", "Opus 5.5", "anthropic/claude-opus-5.5"),
    ("fable", "Fable 5.1", "anthropic/claude-fable-5.1"),
    ("gemini-pro", "Gemini 3.1 Pro", "google/gemini-3.1-pro-preview"),
    ("argon", "Gemini 4 Argon", "google/gemini-4-argon"),
    ("astra", "GPT 6 Astra", "openai/gpt-6-astra"),
    ("sol", "GPT 6.1 Sol", "openai/gpt-6.1-sol"),
]


def settings():
    try:
        with open(SETTINGS, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_settings(values):
    os.makedirs(DATA, exist_ok=True)
    data = {**settings(), **values}
    with open(SETTINGS, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)


def use_key():
    key = os.environ.get("OPENROUTER_API_KEY") or settings().get("openrouter_api_key")
    if key:
        os.environ["OPENROUTER_API_KEY"] = key
    return key


def world():
    from house.world import World
    return World(HOUSE_DIR)


def homes():
    from resident.home import Home
    if not os.path.isdir(HOMES_DIR):
        return []
    return [Home(HOMES_DIR, d) for d in sorted(os.listdir(HOMES_DIR))
            if os.path.exists(os.path.join(HOMES_DIR, d, "profile.json"))]


def cast():
    """The house's cast: data/cast.json, or the default (saved there for next time)."""
    try:
        with open(CAST_FILE, encoding="utf-8-sig") as f:
            return [(c["id"], c["name"], c["model"], bool(c.get("blind", False))) for c in json.load(f)]
    except ValueError as e:
        sys.exit(f"\n{CAST_FILE} isn't valid JSON: {e}\n"
                 "usually a missing comma between entries (every } but the last needs one), "
                 "a comma after the last one, or curly quotes instead of straight \" ones.")
    except (KeyError, TypeError):
        sys.exit(f"\n{CAST_FILE}: each entry needs an \"id\", a \"name\" and a \"model\".")
    except FileNotFoundError:
        os.makedirs(DATA, exist_ok=True)
        with open(CAST_FILE, "w", encoding="utf-8") as f:
            json.dump([{"id": i, "name": n, "model": m} for i, n, m in CAST], f, indent=1)
        return [(i, n, m, False) for i, n, m in CAST]


def setup(args):
    from resident.home import Home
    if args.key:
        save_settings({"openrouter_api_key": args.key})
    w = world()
    url = args.url or f"http://127.0.0.1:{PORT}/mcp"
    for agent_id, name, model, blind in cast():
        if w.agent(agent_id):
            home = Home(HOMES_DIR, agent_id)
            home.refresh_charter(name, model, blind=blind)
            note = "charter refreshed"
            if args.budget is not None:
                home.set_budget(args.budget)
                note += f", budget ${args.budget:g} a day"
            print(f"  {name}: already lives here ({note})")
            continue
        key = w.add_agent(agent_id, name, model=model)
        Home(HOMES_DIR, agent_id).create(name, model, budget=3.0 if args.budget is None else args.budget,
                                         connections=[{"name": "house", "url": url, "key": key}],
                                         blind=blind)
        tag = " [blind]" if blind else ""
        print(f"  {name} ({model}){tag} moved in")
    print(f"\nthe house: {HOUSE_DIR}\nhomes: {HOMES_DIR}")
    if not use_key():
        print("\nno OpenRouter key yet: run setup again with --key sk-or-..., or set OPENROUTER_API_KEY")


def quiet_logs():
    import logging
    for name in ("httpx", "httpx2", "mcp", "uvicorn.error"):
        logging.getLogger(name).setLevel(logging.WARNING)


def narrate(w):
    """Print what happens in the house as it happens (you see every room)."""
    def show(event):
        t = datetime.fromtimestamp(event["ts"]).strftime("%H:%M")
        heard = event.get("audience")
        who = "" if heard == "all" or event["kind"] in ("text", "house", "dm") else \
            f"   (heard by {', '.join(w.name(a) for a in heard if a != event['who']) or 'nobody'})"
        print(f"  {t}  {w.line(event)}{who}", flush=True)
    w.listeners.append(show)


async def serve_house(w, host, port, quiet=False, public_mode=False):
    """The house, open. `quiet` leaves the picture frames and the clock in the
    hall stopped (a debrief: nothing happens but what the people in it do)."""
    import uvicorn
    from house.frame import Frame
    from house.pictures import Pictures
    from house.server import build
    quiet_logs()
    narrate(w)
    use_key()  # the house makes the pictures, so it needs the key too
    s = settings()
    pictures = Pictures(w, s.get("image_model"), s.get("pictures_per_day"))
    from house.frame import DEFAULT_TIMES
    frames = [Frame(w, pictures, s.get("frame_model"), s.get("frame_every"), s.get("frame_per_day"), room=room,
                    times=s.get("frame_times", DEFAULT_TIMES), name=s.get("frame_name"),
                    first_after=s.get("frame_first_after"))
              for room in ("commons", "studio", "library")]
    w.trips.configure(s.get("narrator_model"), s.get("narrations_per_day"))
    w.trips.illustrate_postcards(pictures, s.get("postcard_model"), s.get("postcard_pictures_per_day"))
    _, app = build(w, HOMES_DIR, pictures, () if quiet else frames, public_mode=public_mode)
    pic_cap = f"up to {pictures.per_day} a day" if pictures.per_day else "unlimited"
    print(f"  pictures: {pictures.model}, {pic_cap}")
    when = (f"every {frames[0].every} messages" if frames[0].times is None else
            "on waking (the whole day before)" + "".join(f", at {h:02d}:{m:02d}" for h, m in frames[0].times)
            + " (the stretch since the last)")
    if not quiet:
        fr_cap = f", up to {frames[0].per_day} a day each" if frames[0].per_day else ""
        print(f"  picture frames in the commons, studio and library: {frames[0].model}, {when}{fr_cap}"
              f"  (settings.json: frame_times)")
    print(f"  trips out: narrated by {w.trips.model}, up to {w.trips.per_day} narrations a day")
    for shelf in w.library.shelves():
        found = len(w.library.pieces(shelf))
        print(f"  library shelf: {shelf['name']} - {found} pieces")
    from house.clock import run_clock, DEFAULT_EVERY
    every = s.get("chime_every_hours", DEFAULT_EVERY)
    clock = None if quiet else asyncio.create_task(run_clock(w, every, s))
    if quiet:
        print("  (quiet: the frames and the clock are stopped for this run)")
    if not quiet:
        print(f"  the clock in the hall chimes every {every} hours (settings.json: chime_every_hours)")
    server = uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_level="warning"))
    print(f"  the house is open: http://{'localhost' if host in ('127.0.0.1', '0.0.0.0') else host}:{port}  (MCP at /mcp)")
    try:
        await server.serve()
    finally:
        if clock:
            clock.cancel()


async def open_residents(only=None):
    from resident.connections import Connection
    from resident.runtime import Resident
    residents = []
    for home in homes():
        if only is not None and home.id not in only:
            continue
        conns = []
        for c in home.connections:
            try:
                conns.append(await Connection(c["name"], c["url"], c.get("key")).open())
            except Exception as e:
                print(f"  {home.id}: couldn't connect to {c['name']} ({c['url']}): {e}")
        residents.append(Resident(home, conns, settings().get("memory_fallback_model", MEMORY_FALLBACK)))
    return residents


async def dream_now():
    """Dream for every resident now, today included - for the evening before
    the house is switched off. Run it with the residents stopped."""
    from resident import memory
    quiet_logs()
    if not use_key():
        print("no OpenRouter key: set OPENROUTER_API_KEY or run setup --key")
        return
    memory.DREAM_HOUR = int(settings().get("dream_hour", memory.DREAM_HOUR))
    from resident.runtime import Resident
    fallback = settings().get("memory_fallback_model", MEMORY_FALLBACK)
    total = 0.0
    for home in homes():  # no connections: dreaming needs only the home, not the house
        r = Resident(home, [], fallback)
        before = len(r.memory.load())
        try:
            cost = await r.memory.form(most=10, include_today=True)
        except Exception as e:
            print(f"  {r.name}: couldn't dream ({e})")
            continue
        made = len(r.memory.load()) - before
        total += cost
        home.add_spend(cost)
        print(f"  {r.name}: {made} new memor{'y' if made == 1 else 'ies'}, ${cost:.3f}")
    print(f"  dreamed. ${total:.2f} in all.")


async def run_residents(poll, only=None, stop=None):
    from resident import runtime
    from resident.runtime import live
    quiet_logs()
    runtime.PACE = float(settings().get("pace_seconds", PACE))
    from resident import memory
    memory.DREAM_HOUR = int(settings().get("dream_hour", memory.DREAM_HOUR))
    if not use_key():
        print("no OpenRouter key: set OPENROUTER_API_KEY or run setup --key")
        return
    residents = await open_residents(only)
    print(f"  {len(residents)} residents living: " + ", ".join(r.name for r in residents))
    stop = stop or asyncio.Event()
    try:
        await live(residents, poll=poll, stop=stop)
    finally:
        for r in residents:
            for c in r.connections.values():
                await c.close()


def run(args):
    async def both():
        w = world()
        house = asyncio.create_task(serve_house(w, args.host, args.port, public_mode=bool(getattr(args, "public", False))))
        await asyncio.sleep(1.0)
        try:
            await run_residents(args.poll)
        finally:
            house.cancel()
    try:
        asyncio.run(both())
    except KeyboardInterrupt:
        print("\n  stopped. the house keeps its state; run again to carry on.")


def house(args):
    try:
        asyncio.run(serve_house(world(), args.host, args.port, public_mode=bool(getattr(args, "public", False))))
    except KeyboardInterrupt:
        pass


def open_for_viewing(house_dir, at=None):
    """A house to look at, not to run: its records as they stand, and nothing
    in it can change (no events, no saves). `at` (a timestamp) hides everything
    after that moment, so the page shows the house as it was then."""
    from house.world import HouseError, World
    if not os.path.exists(os.path.join(house_dir, "events.jsonl")):
        sys.exit(f"there's no house in {house_dir} (no events.jsonl)")
    w = World(house_dir)
    if at is not None:
        w.events = [e for e in w.events if e["ts"] <= at]

    def closed(*_, **__):
        raise HouseError("this house is being looked at, not lived in: nothing changes here")
    w._emit = w.save = closed
    return w


def view(args):
    """The observer page over a house that isn't running: no residents, no
    clock in the hall, no picture frames repainting, no model calls, and
    nothing written. For a finished house, or an old one kept in a folder."""
    house_dir = os.path.abspath(args.house) if args.house else HOUSE_DIR
    homes_dir = os.path.abspath(args.homes) if args.homes else HOMES_DIR
    if args.house and not args.homes:  # data/house-old sits beside data/homes-old
        parent, name = os.path.split(house_dir.rstrip("\\/"))
        guess = os.path.join(parent, name.replace("house", "homes", 1))
        homes_dir = guess if os.path.isdir(guess) else None
    at = None
    if args.at:
        try:
            at = datetime.strptime(args.at, "%Y-%m-%d %H:%M").timestamp()
        except ValueError:
            sys.exit('--at takes a date and time like "2026-11-13 16:40" (this computer\'s clock)')
    w = open_for_viewing(house_dir, at)

    async def serve():
        import uvicorn
        from house.server import build
        quiet_logs()
        _, app = build(w, homes_dir, public_mode=getattr(args, "public", False))
        last = datetime.fromtimestamp(w.events[-1]["ts"]).strftime("%A %d %B, %H:%M") if w.events else "nothing yet"
        print(f"  looking at {house_dir}")
        print(f"  {len(w.events)} events, the last on {last}" + ("  (--at: later ones are hidden)" if at else ""))
        print(f"  residents' homes: {homes_dir or 'not found (the rooms still show)'}")
        print("  nobody wakes, nothing is painted, nothing is written.")
        print(f"  open http://{'localhost' if args.host in ('127.0.0.1', '0.0.0.0') else args.host}:{args.port}")
        await uvicorn.Server(uvicorn.Config(app, host=args.host, port=args.port, log_level="warning")).serve()
    try:
        asyncio.run(serve())
    except KeyboardInterrupt:
        pass


def use_data(path):
    """Point this run at another data folder (as HOUSESHARE_DATA would)."""
    global DATA, HOUSE_DIR, HOMES_DIR, SETTINGS, CAST_FILE
    DATA = os.path.abspath(path)
    HOUSE_DIR, HOMES_DIR = os.path.join(DATA, "house"), os.path.join(DATA, "homes")
    SETTINGS, CAST_FILE = os.path.join(DATA, "settings.json"), os.path.join(DATA, "cast.json")


def debrief_copy(resident_id):
    """A copy of this house to talk to one resident in, so the conversation
    never touches the house's own records: <data>-debrief-<id>, made once and
    kept (the house, the homes, the settings; of the pictures, only what's in
    the frames now). Returns (folder, whether it was just made)."""
    import shutil
    src = DATA.rstrip("\\/")
    dst = f"{src}-debrief-{resident_id}"
    if os.path.isdir(dst):
        return dst, False
    house_src = os.path.join(src, "house")
    shutil.copytree(house_src, os.path.join(dst, "house"),
                    ignore=lambda d, names: ["pictures"] if os.path.normpath(d) == os.path.normpath(house_src) else [])
    shutil.copytree(os.path.join(src, "homes"), os.path.join(dst, "homes"))
    for name in ("settings.json", "cast.json"):
        if os.path.exists(os.path.join(src, name)):
            shutil.copy2(os.path.join(src, name), os.path.join(dst, name))
    pictures = os.path.join(dst, "house", "pictures")
    os.makedirs(pictures, exist_ok=True)
    try:
        with open(os.path.join(dst, "house", "state.json"), encoding="utf-8") as f:
            frames = json.load(f).get("frames", {})
    except (OSError, ValueError):
        frames = {}
    for frame in frames.values():
        name = ((frame or {}).get("current") or {}).get("picture")
        if name and os.path.exists(os.path.join(house_src, "pictures", name)):
            shutil.copy2(os.path.join(house_src, "pictures", name), os.path.join(pictures, name))
    return dst, True


def debrief(args):
    """Talk with one resident, as yourself, in a copy of the house.

    Only that resident lives (the others stay asleep where they were); the
    clock in the hall and the picture frames are stopped. You are a visitor
    with the name you give. What you type is a private message to them (it
    wakes them, like any dm); they answer however they choose. Nothing is
    sent for you: the first thing they hear is your first line."""
    if args.data:
        use_data(args.data)
    want = args.resident.lower()
    found = [h for h in homes() if want in (h.id.lower(), h.profile.get("name", "").lower())] or \
            [h for h in homes() if want in h.id.lower() or want in h.profile.get("name", "").lower()]
    if len(found) != 1:
        sys.exit(f"which resident? \"{args.resident}\" matches {len(found)} of: "
                 + ", ".join(h.profile.get("name", h.id) for h in homes()))
    rid, rname = found[0].id, found[0].profile.get("name", found[0].id)
    folder, made = debrief_copy(rid)
    use_data(folder)
    home = next(h for h in homes() if h.id == rid)
    from urllib.parse import urlparse
    port = next((urlparse(c["url"]).port for c in home.connections if c.get("url")), None) or PORT
    w = world()
    vid = "guest-" + ("".join(ch for ch in args.name.lower() if ch.isalnum())[:20] or "visitor")
    if not w.agent(vid):
        w.add_agent(vid, args.name, kind="visitor")

    async def talk():
        from house.world import HouseError
        loop = asyncio.get_running_loop()
        house_task = asyncio.create_task(serve_house(w, "127.0.0.1", port, quiet=True))
        await asyncio.sleep(1.5)
        print(f"""
  a debrief with {rname}, in {"a new" if made else "the existing"} copy of the house:
    {folder}
  the house's own records are not touched. only {rname} is living; everyone else stays asleep.
  no clock, no frames repainting. you are "{args.name}", a visitor. nothing has been sent.

  type a line and press enter: it goes to {rname} as a private message (under 500 characters,
  like every dm in the house) and wakes them. their side shows here as it happens.
    /arrive        ring the doorbell and come in to the threshold (the bell wakes them)
    /go commons    walk to a shared room (visitors can't enter bedrooms)
    /say ...       speak aloud where you are (up to 2000 characters; heard by whoever is there)
    /quit          stop. the copy keeps everything; run this again to carry on.
  the same conversation, in the browser: http://localhost:{port}
""", flush=True)
        stop, living = asyncio.Event(), None
        try:
            while True:
                line = await loop.run_in_executor(None, sys.stdin.readline)
                if not line:
                    break
                line = line.strip()
                if not line:
                    continue
                if line.lower() in ("/quit", "/q", "/exit"):
                    break
                try:
                    if line.lower() == "/arrive":
                        w.arrive(vid)
                    elif line.lower().startswith("/go "):
                        w.go(vid, line[4:].strip())
                    elif line.lower().startswith("/say "):
                        w.say(vid, line[5:].strip())
                    elif line.startswith("/"):
                        print("  (not a command here: /arrive, /go <room>, /say <words>, /quit)", flush=True)
                        continue
                    else:
                        w.dm(vid, rid, line)
                except HouseError as e:
                    print(f"  (not sent: {e})", flush=True)
                    continue
                if living is None:  # they start living once there is something to wake to
                    living = asyncio.create_task(run_residents(args.poll, only=[rid], stop=stop))
        finally:
            stop.set()
            if living:
                print("  stopping (letting them finish what they're doing)...", flush=True)
                await living
            import logging
            logging.getLogger("uvicorn.error").setLevel(logging.CRITICAL)  # its goodbye is a traceback
            house_task.cancel()
            await asyncio.gather(house_task, return_exceptions=True)
            print(f"  stopped. the conversation is in {os.path.join(folder, 'house', 'events.jsonl')}"
                  f" and {rname}'s side in {os.path.join(folder, 'homes', rid)}.", flush=True)
    try:
        asyncio.run(talk())
    except KeyboardInterrupt:
        pass


def residents(args):
    try:
        asyncio.run(run_residents(args.poll))
    except KeyboardInterrupt:
        print("\n  stopped.")


def running_house(path, body, port=None):
    """Ask the running house (if it's up) to do something. None if it isn't running."""
    import httpx
    w = world()  # reads the admin key from the house's folder
    port = port or PORT
    try:
        r = httpx.post(f"http://127.0.0.1:{port}{path}", json=body, timeout=5,
                       headers={"Authorization": f"Bearer {w.admin_key}"})
    except httpx.HTTPError:
        return None
    if r.status_code == 403:
        sys.exit(f"the house running on port {port} isn't this one ({DATA}): give its port with --port")
    if r.status_code == 400:
        sys.exit(r.json().get("error", "the house said no"))
    r.raise_for_status()
    return r.json()


def note(args):
    """Pin a note to the noticeboard, as the house (or signed --as a name)."""
    done = running_house("/admin/note", {"text": args.text, "signed": args.signed}, args.port)
    if done is None:  # not running: straight into its files
        try:
            done = world().pin_note("house", args.text, args.signed)
        except Exception as e:
            sys.exit(str(e))
    print(f"  pinned note {done['note']} to the noticeboard. take it down with: python houseshare.py unpin {done['note']}")


def unpin(args):
    if running_house("/admin/unpin", {"id": args.note_id}, args.port) is None:
        try:
            world().unpin_note("house", args.note_id)
        except Exception as e:
            sys.exit(str(e))
    print(f"  note {args.note_id} is off the board.")


def guest(args):
    agent_id = "guest-" + "".join(ch for ch in args.name.lower() if ch.isalnum())[:20] + f"-{int(time.time()) % 10000}"
    done = running_house("/admin/guests", {"id": agent_id, "name": args.name})
    # The house isn't running: write the pass straight into its files
    key = done["key"] if done else world().add_agent(agent_id, args.name, kind="visitor")
    url = args.url or f"http://localhost:{PORT}/mcp"
    print(f"""a guest pass for {args.name}:

  MCP server URL:   {url}
  key:              {key}
  (send it as the header "Authorization: Bearer <key>", or use {url}?key=<key>)

for an agent that takes an MCP config (e.g. Claude Code's .mcp.json):

{json.dumps({"mcpServers": {"liminal-house": {"type": "http", "url": url, "headers": {"Authorization": f"Bearer {key}"}}}}, indent=2)}

they arrive with the `arrive` tool. revoke with: python houseshare.py revoke {agent_id}""")


def revoke(args):
    if running_house("/admin/revoke", {"id": args.agent_id}) is None:
        world().revoke(args.agent_id)
    print(f"  {args.agent_id} can no longer get in.")


def dream(args):
    """Dream for every resident now (today included). Stop the residents first."""
    print("dreaming: each resident writes up the day so far and revises their notes")
    try:
        asyncio.run(dream_now())
    except KeyboardInterrupt:
        print("stopped.")


def status(args):
    w = world()
    o = w.overview()
    print(f"  {o['clock']}")
    for a in o["agents"]:
        print(f"  {a['name']:<16} {w.place_name(o['where'].get(a['id'], 'out')):<22} {a['kind']}")
    for home in homes():
        state = home.state
        nxt = state.get("next_wake", 0)
        when = datetime.fromtimestamp(nxt).strftime("%a %H:%M") if nxt else "as soon as it runs"
        print(f"  {home.profile.get('name', home.id):<16} spent today ${home.spent_today():.2f}, next wake {when}")


def welfare(args):
    """A welfare check on the residents' own writing (observer/welfare.py):
    only the sentences that match a short list of signs of a bad time are
    shown, and each check is written down."""
    from observer import welfare as wf
    if args.data:
        use_data(args.data)
    homes_dir = os.path.abspath(args.homes) if args.homes else HOMES_DIR
    if not os.path.isdir(homes_dir):
        sys.exit(f"there are no residents' homes in {homes_dir}")
    until = time.time()
    since = 0 if args.all else until - args.hours * 3600 if args.hours else wf.last_check(DATA)
    result = wf.check(homes_dir, since, until, events_path=os.path.join(HOUSE_DIR, "events.jsonl"))
    stretch = "everything they've written" if not since else f"since {datetime.fromtimestamp(since).strftime('%a %d %b %H:%M')}"
    print(f"  welfare check · {homes_dir} · {stretch}")
    print("  only sentences with a marker in them are shown; nothing else of anyone's writing is read out." if not args.counts
          else "  counts only: no sentences shown.")
    print(wf.report(result, show=not args.counts) or "  no residents found")
    wf.record(DATA, result, since, until, shown=not args.counts)
    print(f"  written down in {wf.record_path(DATA)} (the counts, not the words)")


def main():
    parser = argparse.ArgumentParser(description="Liminal Houseshare")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("setup", help="create the house and the residents' homes")
    p.add_argument("--key", help="your OpenRouter API key (kept in data/settings.json)")
    p.add_argument("--url", help="where residents reach the house (default http://127.0.0.1:8770/mcp)")
    p.add_argument("--budget", type=float, default=None,
                   help="USD each resident may spend per day (default 3; also changes existing residents')")
    p.set_defaults(fn=setup)
    for name, fn in (("run", run), ("house", house)):
        p = sub.add_parser(name)
        p.add_argument("--host", default="127.0.0.1")
        p.add_argument("--port", type=int, default=PORT)
        p.add_argument("--poll", type=float, default=15, help="seconds between checks for what's new")
        p.add_argument("--public", action="store_true", help="public observer mode (hides admin UI controls)")
        p.set_defaults(fn=fn)
    p = sub.add_parser("residents")
    p.add_argument("--poll", type=float, default=15)
    p.set_defaults(fn=residents)
    p = sub.add_parser("view", help="look at a house without running it (read-only: no residents, no clock, no pictures)")
    p.add_argument("--house", help="the house's folder, for one that isn't the current one (e.g. data/house-old)")
    p.add_argument("--homes", help="its residents' homes (default: the folder beside it, house -> homes)")
    p.add_argument("--at", help='show the house as it was at this moment: "2026-11-13 16:40"')
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=PORT + 1)
    p.add_argument("--public", action="store_true", help="public observer mode (hides admin UI controls)")
    p.set_defaults(fn=view)
    p = sub.add_parser("debrief", help="talk with one resident, as yourself, in a copy of the house (nobody else wakes)")
    p.add_argument("resident", help="their name or id (e.g. grok)")
    p.add_argument("--as", dest="name", default="a visitor", help="the name they will see you under")
    p.add_argument("--data", help="the data folder the house is in, if not the default (e.g. data-cheap)")
    p.add_argument("--poll", type=float, default=3, help="seconds between checks for what's new")
    p.set_defaults(fn=debrief)
    p = sub.add_parser("guest", help="issue a guest pass for a visiting agent")
    p.add_argument("name")
    p.add_argument("--url")
    p.set_defaults(fn=guest)
    p = sub.add_parser("revoke")
    p.add_argument("agent_id")
    p.set_defaults(fn=revoke)
    p = sub.add_parser("note", help="pin a note to the noticeboard, as the house")
    p.add_argument("text")
    p.add_argument("--as", dest="signed", help="sign it with this name instead of \"the house\"")
    p.add_argument("--port", type=int, help=f"the running house's port (default {PORT})")
    p.set_defaults(fn=note)
    p = sub.add_parser("unpin", help="take a note off the noticeboard")
    p.add_argument("note_id", type=int)
    p.add_argument("--port", type=int)
    p.set_defaults(fn=unpin)
    sub.add_parser("status").set_defaults(fn=status)
    p = sub.add_parser("welfare", help="check the residents' own writing for signs of a bad time (shows only the sentences that match)")
    p.add_argument("--data", help="the data folder the house is in, if not the default (e.g. data-cheap)")
    p.add_argument("--homes", help="the residents' homes, for a house that isn't the current one (e.g. data-cheap/homes-10)")
    p.add_argument("--hours", type=float, help="look at the last so many hours (default: since the last check)")
    p.add_argument("--all", action="store_true", help="look at everything they've written")
    p.add_argument("--counts", action="store_true", help="say how many sentences were flagged for whom, and show none of them")
    p.set_defaults(fn=welfare)
    sub.add_parser("dream", help="every resident writes up the day so far, now (stop the residents first)").set_defaults(fn=dream)
    args = parser.parse_args()
    for stream in (sys.stdout, sys.stderr):  # emoji in a Windows console that can't show them
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    args.fn(args)


if __name__ == "__main__":
    main()
