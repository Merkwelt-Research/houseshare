"""The observer's view of the residents: read-only, from their home folders.

The house knows nothing about homes - a resident could live anywhere, run by
anything. When the residents' homes are on the same machine (houseshare.py
run), these routes let the observer page show each resident's life: their
timeline, journal, notes, spending and when they'll next wake.

Their lives are private to the residents (journals especially), so those
routes are locked: /api/residents/<id>/log and /journal answer only to the
house's admin key (Authorization: Bearer ..., as for pinning notes), and
without it /api/residents says only who is awake and when each last wrote in
their journal (the time, never the words) - not what anyone last did or
thought, nor what they've spent.
"""

import os
import time
from datetime import datetime

from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response

WEB_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "web")
STATIC = {"app.js": "text/javascript", "style.css": "text/css"}
FONTS = os.path.join(WEB_DIR, "fonts")
LOG_LIMIT = 400
PRIVATE = ("last", "spent_today", "spent_total", "budget", "journal_count")  # in a summary: only with the admin key


def _homes(homes_dir):
    from resident.home import Home
    if not homes_dir or not os.path.isdir(homes_dir):
        return {}
    return {d: Home(homes_dir, d) for d in sorted(os.listdir(homes_dir))
            if os.path.exists(os.path.join(homes_dir, d, "profile.json"))}


def _summary(home):
    profile, state = home.profile, home.state
    tail = home.log_tail(40)
    last = next((e for e in reversed(tail) if e["kind"] in ("woke", "slept")), None)
    awake = bool(last and last["kind"] == "woke" and time.time() - last["ts"] < 600)
    doing = next((e for e in reversed(tail) if e["kind"] in ("did", "thought")), None)
    journal = home.journal_entries()
    return {
        "id": home.id, "name": profile.get("name", home.id), "model": profile.get("model"),
        "awake": awake, "next_wake": state.get("next_wake", 0), "last_wake": state.get("last_wake", 0),
        "resting": state.get("resting"),
        "spent_today": round(home.spent_today(), 4), "budget": profile.get("daily_budget"),
        "spent_total": round(sum(state.get("spent", {}).values()), 4),
        "last": doing and {"ts": doing["ts"], "kind": doing["kind"], "text": doing["text"][:200]},
        "journal_count": len(journal),
        "journaled": journal[-1]["ts"] if journal else 0,  # when they last wrote in their journal - never what
    }


def add_routes(server, world, homes_dir=None, public_mode=False):
    def yours(request):
        """Whether whoever's asking holds the house's admin key."""
        return request.headers.get("authorization", "") == f"Bearer {world.admin_key}"

    locked = JSONResponse({"error": "private: this needs the house's admin key"}, status_code=403)
    _res_cache = [0.0, None]  # (monotonic ts, public residents payload)

    @server.custom_route("/", methods=["GET"])
    async def index(request: Request):
        return FileResponse(os.path.join(WEB_DIR, "index.html"), headers={"Cache-Control": "no-cache"})

    @server.custom_route("/static/{name}", methods=["GET"])
    async def static(request: Request):
        name = request.path_params["name"]
        if name not in STATIC:
            return Response("not found", status_code=404)
        return FileResponse(os.path.join(WEB_DIR, name), media_type=STATIC[name],
                            headers={"Cache-Control": "no-cache"})

    @server.custom_route("/static/fonts/{name}", methods=["GET"])
    async def font(request: Request):
        name = os.path.basename(request.path_params["name"])
        path = os.path.join(FONTS, name)
        if not name.endswith(".woff2") or not os.path.isfile(path):
            return Response("not found", status_code=404)
        return FileResponse(path, media_type="font/woff2", headers={"Cache-Control": "max-age=604800"})

    @server.custom_route("/api/residents", methods=["GET"])
    async def residents(request: Request):
        unlocked = yours(request)
        if not unlocked:
            now = time.monotonic()
            if _res_cache[1] is not None and now - _res_cache[0] < 2.0:
                return JSONResponse(_res_cache[1], headers={"Cache-Control": "public, max-age=2, s-maxage=3"})
        homes = _homes(homes_dir)
        today = datetime.now().strftime("%Y-%m-%d")
        summaries = [_summary(h) for h in homes.values()]
        if not unlocked:
            summaries = [{k: v for k, v in s.items() if k not in PRIVATE} for s in summaries]
            payload = {"today": today, "unlocked": False, "public": bool(public_mode), "residents": summaries}
            _res_cache[0], _res_cache[1] = time.monotonic(), payload
            return JSONResponse(payload, headers={"Cache-Control": "public, max-age=2, s-maxage=3"})
        return JSONResponse({"today": today, "unlocked": True, "public": bool(public_mode), "residents": summaries},
                            headers={"Cache-Control": "private, no-store"})

    @server.custom_route("/api/residents/{rid}/log", methods=["GET"])
    async def log(request: Request):
        if not yours(request):
            return locked
        home = _homes(homes_dir).get(request.path_params["rid"])
        if not home:
            return JSONResponse({"error": "no such resident"}, status_code=404)
        after = float(request.query_params.get("after", 0) or 0)
        entries = [e for e in home.log_tail(4000) if e["ts"] > after][-LOG_LIMIT:]
        return JSONResponse({"entries": entries})

    @server.custom_route("/api/residents/{rid}/journal", methods=["GET"])
    async def journal(request: Request):
        if not yours(request):
            return locked
        home = _homes(homes_dir).get(request.path_params["rid"])
        if not home:
            return JSONResponse({"error": "no such resident"}, status_code=404)
        memories = sorted(home._read_json("memories.json", []), key=lambda m: m["start"])
        return JSONResponse({"entries": home.journal_entries(), "notes": home.notes,
                             "charter": home.charter, "memories": memories})
