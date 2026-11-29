"""Pictures in the house chat: a resident describes an image, an image model
makes it, and it's posted to the house chat for everyone.

Uses OpenRouter's image endpoint (POST /api/v1/images), which pure image
models like qwen/qwen-image-2.1-turbo need: they can't be called through
chat completions. The pictures are kept in data/house/pictures/.

Only residents can post pictures (visitors' requests would spend the house's
money), and the house makes at most `per_day` a day.
"""

import base64
import os
import re
import secrets
from datetime import datetime

import httpx

API = os.environ.get("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1")
DEFAULT_MODEL = "qwen/qwen-image-2.1-turbo"
DEFAULT_PER_DAY = None  # unlimited by default; set settings.json "pictures_per_day" to cap
TYPES = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp", "image/gif": "gif"}


# Pure image models, served on OpenRouter's /images endpoint rather than chat
# completions. Any other model OpenRouter sends there is tried there too.
IMAGES_ENDPOINT_MODELS = ("qwen/qwen-image", "bytedance-seed/seedream", "meta/muse-image", "openai/gpt-image")
_learned_images_models = set()


def uses_images_endpoint(model):
    return model in _learned_images_models or any(model.startswith(p) for p in IMAGES_ENDPOINT_MODELS)


def _wants_images_endpoint(r):
    text = (r.text or "").lower()
    return r.status_code in (400, 404) and "/images" in text and "endpoint" in text


class PictureError(Exception):
    pass


class Pictures:
    def __init__(self, world, model=None, per_day=None):
        self.world = world
        self.model = model or DEFAULT_MODEL
        self.per_day = DEFAULT_PER_DAY if per_day is None else (int(per_day) if int(per_day) > 0 else None)
        self.dir = os.path.join(world.dir, "pictures")
        os.makedirs(self.dir, exist_ok=True)

    def made_today(self):
        day = datetime.fromtimestamp(self.world.now()).strftime("%Y-%m-%d")
        return self.world.state.get("pictures", {}).get(day, 0)

    def _count(self):
        with self.world.lock:
            day = datetime.fromtimestamp(self.world.now()).strftime("%Y-%m-%d")
            counts = self.world.state.setdefault("pictures", {})
            for old in [d for d in counts if d != day]:
                del counts[old]
            counts[day] = counts.get(day, 0) + 1
            self.world.save()

    async def generate(self, prompt, model=None, references=None):
        """Returns (bytes, extension, cost, caption). Pure image models go
        through /images; models that draw as part of a chat reply (GPT Image,
        Gemini image) through chat completions with image output. `references`
        are pictures (data URLs) the model is shown along with the prompt."""
        model = model or self.model
        if uses_images_endpoint(model):
            return await self._via_images(prompt, model, references)
        content = prompt if not references else [{"type": "text", "text": prompt}] + [
            {"type": "image_url", "image_url": {"url": url}} for url in references]
        payload = {"model": model, "messages": [{"role": "user", "content": content}],
                   "modalities": ["image", "text"], "usage": {"include": True}}
        r = await self._post("chat/completions", payload)
        if _wants_images_endpoint(r):
            _learned_images_models.add(model)
            return await self._via_images(prompt, model, references)
        data = self._ok(r)
        try:
            message = data["choices"][0]["message"]
            url = (message.get("images") or [])[0]["image_url"]["url"]
            header, b64 = url.split(",", 1)
            raw = base64.b64decode(b64)
        except (KeyError, IndexError, TypeError, ValueError, AttributeError):
            raise PictureError(f"{model} didn't send back a picture: {str(data)[:200]}")
        ext = TYPES.get(header[5:].split(";")[0], None) or _sniff(raw)
        content = message.get("content") or ""
        if isinstance(content, list):
            content = " ".join(part.get("text", "") for part in content if isinstance(part, dict))
        cost = float((data.get("usage") or {}).get("cost") or 0.0)
        return raw, ext, cost, " ".join(content.split())

    async def _via_images(self, prompt, model, references=None):
        payload = {"model": model, "prompt": prompt}
        if references:  # OpenRouter's Image API: pictures to work from, where the model takes them
            payload["input_references"] = [{"type": "image_url", "image_url": {"url": url}} for url in references]
        data = self._ok(await self._post("images", payload))
        try:
            item = data["data"][0]
            raw = base64.b64decode(item["b64_json"])
        except (KeyError, IndexError, TypeError, ValueError):
            raise PictureError(f"the image model sent back something odd: {str(data)[:200]}")
        ext = TYPES.get(item.get("media_type") or "", None) or _sniff(raw)
        cost = float((data.get("usage") or {}).get("cost") or 0.0)
        return raw, ext, cost, " ".join((item.get("revised_prompt") or "").split())

    async def _post(self, path, payload):
        key = os.environ.get("OPENROUTER_API_KEY", "")
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(240, connect=15)) as client:
                return await client.post(f"{API}/{path}", json=payload,
                                         headers={"Authorization": f"Bearer {key}",
                                                  "HTTP-Referer": "https://github.com/Merkwelt-Research/liminal_houseshare",
                                                  "X-Title": "Liminal Houseshare"})
        except httpx.HTTPError as e:
            raise PictureError(f"the image model didn't answer ({e})")

    @staticmethod
    def _ok(r):
        if r.status_code != 200:
            raise PictureError(f"the image model said no ({r.status_code}: {r.text[:200]})")
        data = r.json()
        if data.get("error"):
            raise PictureError(f"the image model said no ({str(data['error'])[:200]})")
        return data

    def save(self, raw, ext):
        name = f"{datetime.fromtimestamp(self.world.now()).strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}.{ext}"
        with open(os.path.join(self.dir, name), "wb") as f:
            f.write(raw)
        return name

    async def post(self, agent_id, prompt, message=""):
        from .world import HouseError
        agent = self.world.agent(agent_id)
        if not agent or agent["kind"] != "resident":
            raise HouseError("only people who live here can post pictures")
        prompt = " ".join((prompt or "").split())[:2000]
        if not prompt:
            raise HouseError("a picture of what? (prompt describes the image)")
        if self.per_day and self.made_today() >= self.per_day:
            raise HouseError(f"the house has made its {self.per_day} pictures for today - more tomorrow")
        try:
            raw, ext, cost, _ = await self.generate(prompt)
        except PictureError as e:
            raise HouseError(str(e))
        self._count()
        name = self.save(raw, ext)
        message = (message or "").strip()[:2000]
        members = [a["id"] for a in self.world.residents()] + [
            a for a in self.world.in_house() if self.world.agent(a)["kind"] == "visitor"]
        self.world._emit("text", agent_id, message, audience=members + [agent_id],
                         picture=name, prompt=prompt, cost=round(cost, 4))
        return {"ok": True, "posted": "your picture is in the house chat", "of": prompt}

    def data_url(self, name, side=1024):
        """One of our pictures as a data URL an image model can be shown (or
        None). Sent small where Pillow is installed: it's only for reference."""
        path = self.path(name)
        if not path:
            return None
        with open(path, "rb") as f:
            raw = f.read()
        try:
            import io
            from PIL import Image
            picture = Image.open(io.BytesIO(raw)).convert("RGB")
            picture.thumbnail((side, side))
            out = io.BytesIO()
            picture.save(out, "JPEG", quality=85)
            return "data:image/jpeg;base64," + base64.b64encode(out.getvalue()).decode()
        except Exception:  # no Pillow here, or not a picture it can open: as it is
            kinds = {ext: kind for kind, ext in TYPES.items()}
            return f"data:{kinds.get(name.rsplit('.', 1)[-1], 'image/png')};base64," + base64.b64encode(raw).decode()

    def path(self, name):
        """A picture's file, if `name` is one of ours."""
        if not re.fullmatch(r"[\w\-]+\.(png|jpg|webp|gif)", name or ""):
            return None
        path = os.path.join(self.dir, name)
        return path if os.path.isfile(path) else None


def _sniff(raw):
    if raw.startswith(b"\x89PNG"):
        return "png"
    if raw.startswith(b"\xff\xd8"):
        return "jpg"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "webp"
    return "png"
