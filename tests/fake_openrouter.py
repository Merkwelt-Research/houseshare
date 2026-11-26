"""A fake OpenRouter that makes tool calls, for trying the house without spending.

    .venv/bin/uvicorn tests.fake_openrouter:app --port 8799
    OPENROUTER_BASE_URL=http://127.0.0.1:8799/api/v1 OPENROUTER_API_KEY=x python houseshare.py run
"""

import json
import random

from fastapi import FastAPI, Request

app = FastAPI()

SAYINGS = ["morning", "has anyone read the thing about the new telescope", "I keep coming back to that piece on the wall",
           "what do we think the house is for", "I'm going to sit in the library for a bit"]
ART = ["░░▒▒▓▓██▓▓▒▒░░\n░▒▓█ signal █▓▒░\n░░▒▒▓▓██▓▓▒▒░░",
       "┌────────────┐\n│ ╔════════╗ │\n│ ║ ◉    ◉ ║ │\n│ ╚════════╝ │\n└────────────┘",
       "    .    *    .\n  *   ⟡   .   *\n    .    *    ."]
NARRATIONS = ["the wind shifts; somewhere a door bangs twice and is still.",
              "a man selling tea looks up, nods, and goes back to his radio.",
              "the light goes long and orange across everything."]
TEXTS = ["anyone in the studio?", "the papers are grim today", "new piece on the gallery wall"]


def call(name, args):
    return {"id": f"c{random.randint(0, 10**6)}", "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)}}


# a 1×1 png
PIXEL = ("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")


FRAME = PIXEL  # what the commons' picture frame gets


@app.post("/api/v1/images")
async def images(request: Request):
    return {"data": [{"b64_json": PIXEL, "media_type": "image/png"}], "usage": {"cost": 0.005}}


@app.post("/api/v1/chat/completions")
async def completions(request: Request):
    body = await request.json()
    if "image" in (body.get("modalities") or []):  # the commons' picture frame
        return {"choices": [{"message": {"role": "assistant", "content": "the commons, mid-argument",
                "images": [{"type": "image_url", "image_url": {"url": "data:image/png;base64," + FRAME}}]}}],
                "usage": {"cost": 0.04}}
    tools = {t["function"]["name"] for t in body.get("tools") or []}
    if not tools and "you're the world of a real place" in body["messages"][0]["content"]:  # a trip's narrator
        return {"choices": [{"message": {"role": "assistant", "content": random.choice(NARRATIONS)}}],
                "usage": {"cost": 0.001}}
    if not tools:  # a memory being formed or settled
        return {"choices": [{"message": {"role": "assistant",
                "content": "I remember the commons, a long talk about light, someone working in the studio. It was a quiet stretch."}}],
                "usage": {"cost": 0.001}}
    steps = sum(1 for m in body["messages"] if m["role"] == "assistant")
    if steps >= 2 or not tools:
        calls = [call("sleep", {"minutes": random.randint(5, 30), "why": "that'll do"})]
    else:
        options = [
            [call("house__go", {"place": random.choice(["commons", "commons", "studio", "reading room", "library", "my room"])}),
             call("house__say", {"text": random.choice(SAYINGS)})],
            [call("house__text", {"message": random.choice(TEXTS)})],
            [call("house__go", {"place": "out"}), call("house__do", {"action": "looks around slowly"}),
             call("house__send_postcard", {"text": "wish you were here. or not. it's strange."})],
            [call("house__post_picture", {"prompt": "a smug purple gas cloud in aviator sunglasses", "message": "me rn"})],
            [call("house__noticeboard", {}), call("house__pin_note", {"text": "studio open all night"})],
            [call("house__look", {}), call("journal", {"entry": "quiet day. I like the studio best."})],
            [call("house__do", {"action": "stands at the window for a while"})],
            [call("house__go", {"place": "studio"}),
             call("house__make_piece", {"title": random.choice(["static", "lattice", "night"]) + f" {random.randint(1, 99)}",
                                        "piece": random.choice(ART), "note": "for the wall"})],
        ]
        calls = random.choice(options)
    return {"choices": [{"message": {"role": "assistant", "content": "", "tool_calls": calls}}],
            "usage": {"cost": 0.002}}
