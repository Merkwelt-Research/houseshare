"""A resident's connections to environments, over MCP.

Any MCP server can be an environment: its tools become the resident's tools,
named `<environment>__<tool>`. An environment that can *reach* the resident
(speech, messages, a doorbell) also offers `check(since)`, returning
{"latest": id, "events": [{"id", "line", "for_you", "mine"}]}. The runtime
polls it without calling the model, and wakes the resident when something's
for them. The house works this way; so can a Discord adapter, or anyone
else's world.
"""

import json

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

SEP = "__"


class Connection:
    """Each call opens its own short-lived MCP session: the house is stateless
    over HTTP, so this costs little, and a resident survives the house (or any
    environment) restarting, or calls coming from different tasks."""

    def __init__(self, name, url, key=None):
        self.name, self.url, self.key = name, url, key
        self.tools = []

    def _client(self):
        http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {self.key}"} if self.key else {},
                                  timeout=180)  # pictures take a while
        return Client(streamable_http_client(self.url, http_client=http))

    async def open(self):
        async with self._client() as client:
            self.tools = (await client.list_tools()).tools
        return self

    async def close(self):
        pass

    @property
    def can_reach_you(self):
        return any(t.name == "check" for t in self.tools)

    def tool_specs(self):
        """The environment's tools in OpenAI function-calling form (minus check:
        the runtime does the checking)."""
        specs = []
        for t in self.tools:
            if t.name == "check":
                continue
            schema = dict(t.input_schema or {"type": "object", "properties": {}})
            schema.pop("title", None)
            specs.append({"type": "function", "function": {
                "name": f"{self.name}{SEP}{t.name}",
                "description": f"[{self.name}] {t.description or t.name}",
                "parameters": schema}})
        return specs

    async def call(self, tool, args):
        async with self._client() as client:
            result = await client.call_tool(tool, args or {})
        text = "\n".join(c.text for c in result.content if getattr(c, "text", None))
        return f"(error: {text})" if result.is_error else text

    async def check(self, since):
        raw = await self.call("check", {"since": since})
        try:
            return json.loads(raw)
        except ValueError:
            return {"latest": since, "events": []}
