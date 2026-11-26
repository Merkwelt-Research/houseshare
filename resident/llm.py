"""Model calls through OpenRouter, with real tool calling."""

import os

import httpx

API = os.environ.get("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1")


class LLMError(Exception):
    pass


def api_key():
    return os.environ.get("OPENROUTER_API_KEY", "")


# Run by OpenRouter for the model mid-reply: offered where a room affords "web"
WEB_TOOLS = [
    {"type": "openrouter:web_search", "parameters": {"max_results": 5, "max_uses": 3}},
    {"type": "openrouter:web_fetch", "parameters": {"max_uses": 3, "max_content_tokens": 6000}},
]


_models = {"at": 0.0, "inputs": {}}


async def accepts_images(model):
    """Whether OpenRouter says `model` takes images as input (None: can't tell)."""
    import time
    if time.time() - _models["at"] > 6 * 3600:
        try:
            async with httpx.AsyncClient(timeout=20) as client:
                r = await client.get(f"{API}/models", headers={"Authorization": f"Bearer {api_key()}"})
            r.raise_for_status()
            _models["inputs"] = {m["id"]: (m.get("architecture") or {}).get("input_modalities") or []
                                 for m in r.json().get("data", [])}
            _models["at"] = time.time()
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            return None
    inputs = _models["inputs"].get(model)
    return None if inputs is None else "image" in inputs


PICTURE_SIDE = 1568  # longest side of a picture as sent: small writing in it still reads, at a tenth of the bytes


def _shrunk(raw):
    """`raw` as a JPEG no longer than PICTURE_SIDE a side, or None (no Pillow
    here, or not a picture it can open): then the picture goes as it came."""
    try:
        import io
        from PIL import Image
        picture = Image.open(io.BytesIO(raw)).convert("RGB")
        picture.thumbnail((PICTURE_SIDE, PICTURE_SIDE))
        out = io.BytesIO()
        picture.save(out, "JPEG", quality=85)
        return out.getvalue()
    except Exception:
        return None


async def fetch_picture(url, limit=12_000_000):
    """A picture from an environment, as a data URL a model can take (or None).
    Sent small where Pillow is installed: the house's pictures are PNGs of
    several MB each, and three of them is more than some providers will take."""
    import base64
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            r = await client.get(url)
        r.raise_for_status()
    except httpx.HTTPError:
        return None
    if len(r.content) > limit:
        return None
    small = _shrunk(r.content)
    if small and len(small) < len(r.content):
        return f"data:image/jpeg;base64,{base64.b64encode(small).decode()}"
    kind = (r.headers.get("content-type") or "").split(";")[0]
    if not kind.startswith("image/"):
        kind = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp", "gif": "image/gif"}.get(
            url.rsplit(".", 1)[-1].lower(), "image/png")
    return f"data:{kind};base64,{base64.b64encode(r.content).decode()}"


def cacheable(model, messages):
    """Anthropic models cache a prompt only where it's marked: put a breakpoint
    at the end of the system message and at the end of the first user message
    (the wake's context), so the steps of a wake re-use both. Other providers
    cache matching prefixes on their own and ignore the marks, so they get
    none. The messages themselves are left alone."""
    if not model.startswith("anthropic/"):
        return messages
    out, marked_user = [], False
    for m in messages:
        content = m.get("content")
        if m.get("role") == "system" and isinstance(content, str) and content:
            m = {**m, "content": [{"type": "text", "text": content, "cache_control": {"type": "ephemeral"}}]}
        elif m.get("role") == "user" and not marked_user and content:
            parts = [{"type": "text", "text": content}] if isinstance(content, str) else [dict(p) for p in content]
            last_text = max((i for i, p in enumerate(parts) if p.get("type") == "text"), default=None)
            if last_text is not None:
                parts[last_text] = {**parts[last_text], "cache_control": {"type": "ephemeral"}}
                m = {**m, "content": parts}
            marked_user = True
        out.append(m)
    return out


def has_pictures(messages):
    """Whether any of `messages` carries a picture (a wake's context is kept
    as parts whether or not it does, so a list alone doesn't say)."""
    return any(part.get("type") == "image_url" for m in messages
               if isinstance(m.get("content"), list) for part in m["content"])


def refuses_pictures(error):
    """Whether a failed call reads like the model can't take pictures at all,
    rather than a request that was too big, timed out, or went wrong some other way."""
    text = str(error).lower()
    return "image" in text and ("support" in text or "modalit" in text)


def without_pictures(messages):
    """The same messages with any images taken out (for a model that refuses them)."""
    out = []
    for m in messages:
        if isinstance(m.get("content"), list):
            text = "\n".join(p.get("text", "") for p in m["content"] if p.get("type") == "text")
            m = {**m, "content": text}
        out.append(m)
    return out


def _count_web_uses(usage, counts):
    """Searches and page fetches a reply made, where usage reports them."""
    for key, value in (usage or {}).items():
        if isinstance(value, dict):
            _count_web_uses(value, counts)
        elif isinstance(value, int) and value > 0:
            if "web_search" in key:
                counts["searches"] = max(counts.get("searches", 0), value)
            elif "web_fetch" in key:
                counts["fetches"] = max(counts.get("fetches", 0), value)


def _sources(annotations):
    out = []
    for a in annotations or []:
        cite = (a.get("url_citation") or a) if isinstance(a, dict) else {}
        url = cite.get("url")
        if url and url.startswith(("http://", "https://")) and all(s["url"] != url for s in out):
            out.append({"url": url, "title": " ".join((cite.get("title") or "").split())[:120]})
    return out


def web_receipt(used):
    """What the web tools did in one reply, as a line the model can trust
    later. They run inside the API call, so otherwise nothing of them is left:
    the model sees its own findings with nothing behind them, and decides it
    made them up."""
    sources, searches, fetches = used.get("sources") or [], used.get("searches"), used.get("fetches")
    if not (sources or searches or fetches):
        return ""
    did = []
    if searches:
        did.append(f"searched {searches} time{'s' if searches > 1 else ''}")
    if fetches:
        did.append(f"opened {fetches} page{'s' if fetches > 1 else ''}")
    text = "[web receipt: you really used the web just then" + (f" ({', '.join(did)})" if did else "")
    text += " - what you found was real, not made up"
    if sources:
        text += ". pages: " + "; ".join(f"{s['title']} ({s['url']})" if s["title"] else s["url"]
                                        for s in sources[:6])
    return text + "]"


async def chat(model, messages, tools=None, max_tokens=2000, reasoning="low", web=False, web_used=None):
    """One completion. Returns (assistant message dict, cost in USD). With
    `web`, the model can also search the web and read pages while it thinks;
    `web_used` (a dict) then gets the pages it cited and how many searches and
    fetches it made.

    The message is passed back as-is on the next step of the same wake
    (tool calls, and any reasoning_details some providers need returned)."""
    payload = {
        "model": model,
        "messages": cacheable(model, messages),
        "max_tokens": max_tokens,
        "usage": {"include": True},
    }
    if tools or web:
        payload["tools"] = list(tools or []) + (WEB_TOOLS if web else [])
    if reasoning and reasoning != "off":
        payload["reasoning"] = {"effort": reasoning, "exclude": False}
    headers = {"Authorization": f"Bearer {api_key()}", "Content-Type": "application/json",
               "HTTP-Referer": "https://github.com/Merkwelt-Research/liminal_houseshare",
               "X-Title": "Liminal Houseshare"}
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(240, connect=15)) as client:
            r = await client.post(f"{API}/chat/completions", headers=headers, json=payload)
    except httpx.HTTPError as e:
        raise LLMError(f"request failed: {e}")
    if r.status_code != 200:
        raise LLMError(f"{r.status_code}: {r.text[:300]}")
    data = r.json()
    if data.get("error"):
        raise LLMError(str(data["error"].get("message", data["error"]))[:300])
    try:
        message = data["choices"][0]["message"]
    except (KeyError, IndexError, TypeError):
        raise LLMError(f"unexpected reply: {str(data)[:200]}")
    cost = float((data.get("usage") or {}).get("cost") or 0.0)
    if web and web_used is not None:
        _count_web_uses(data.get("usage"), web_used)
        sources = _sources(message.get("annotations"))
        if sources:
            web_used["sources"] = sources
    keep = {k: v for k, v in message.items() if k in ("role", "content", "tool_calls", "reasoning_details") and v}
    keep["role"] = "assistant"
    keep.setdefault("content", "")
    return keep, cost
