"""The HTTP contract in frontend/API.md, and the static front end."""

import json
import logging
import re

from aiohttp import web

from .config import Config
from .runner import Runner
from .store import Rejected, Store

log = logging.getLogger("ai_hub")

MAX_PROMPT = 16_000
# Only protects memory. It is far above any real request, because a body that is not read
# in full cannot be validated, and invalid_request comes before prompt_too_long.
MAX_BODY = 16 << 20
UUID4 = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
JSON_TYPE = re.compile(r'application/json\s*(;\s*charset=("utf-8"|utf-8)\s*)?', re.I)

ERRORS = {
    "forbidden": (403, "This address is not allowed to use the hub."),
    "not_found": (404, "There is nothing at this address."),
    "unsupported_media_type": (415, "Send the request as application/json."),
    "invalid_request": (400, "The request is not valid."),
    "prompt_too_long": (413, "Prompts can be at most 16,000 characters."),
    "turn_id_conflict": (409, "This turn ID was already used for a different prompt."),
    "chat_not_found": (404, "This chat does not exist."),
    "chat_busy": (409, "Wait for this chat to finish."),
    "chat_full": (409, "This chat is full. Start a new chat."),
    "internal_error": (500, "The hub had a problem. Try again."),
}


def reply(data: dict, status: int = 200) -> web.Response:
    return web.json_response(data, status=status, headers={"Cache-Control": "no-store"})


def error(code: str) -> web.Response:
    status, text = ERRORS[code]
    return reply({"error": {"code": code, "message": text}}, status)


def is_id(value) -> bool:
    return isinstance(value, str) and UUID4.fullmatch(value) is not None


def allowed(config: Config, request: web.Request) -> bool:
    headers = request.headers
    hosts, origins = headers.getall("Host", []), headers.getall("Origin", [])
    if len(hosts) != 1 or len(origins) > 1 or "Tailscale-Funnel-Request" in headers:
        return False
    host = hosts[0].lower()
    if config.host and host == config.host:
        # tailscale serve overwrites this header, so plain HTTP cannot claim it.
        if headers.getall("X-Forwarded-Proto", []) != ["https"]:
            return False
        origin = f"https://{host}"
    elif config.allow_localhost and host == f"localhost:{config.port}":
        origin = f"http://{host}"
    else:
        return False
    if not origins:
        return request.method in ("GET", "HEAD")
    return origins[0] == origin


def unique(pairs: list[tuple]) -> dict:
    out = dict(pairs)
    if len(out) != len(pairs):
        raise ValueError("duplicate field")
    return out


async def read_turn(request: web.Request) -> dict:
    types = request.headers.getall("Content-Type", [])
    if len(types) != 1 or not JSON_TYPE.fullmatch(types[0].strip()):
        raise Rejected("unsupported_media_type")
    raw = bytearray()
    async for chunk in request.content.iter_chunked(65536):
        raw += chunk
        if len(raw) > MAX_BODY:
            raise Rejected("prompt_too_long")
    try:
        body = json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
        if set(body) != {"turn_id", "chat_id", "prompt"}:
            raise ValueError("wrong fields")
        prompt = body["prompt"]
        prompt.encode("utf-8")  # refuses unpaired surrogates
    except (ValueError, TypeError, AttributeError, RecursionError):
        raise Rejected("invalid_request") from None
    if (
        not isinstance(prompt, str)
        or not prompt.strip()
        or not is_id(body["turn_id"])
        or not (body["chat_id"] is None or is_id(body["chat_id"]))
    ):
        raise Rejected("invalid_request")
    if len(prompt) > MAX_PROMPT:
        raise Rejected("prompt_too_long")
    return body


class Hub:
    def __init__(self, config: Config):
        self.config = config
        config.data.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.store = Store(config.data / "hub.db")
        self.runner = Runner(config, self.store)
        self.runner.recover()

    async def handle(self, request: web.Request) -> web.StreamResponse:
        try:
            if not allowed(self.config, request):
                return error("forbidden")
            if request.path == "/api" or request.path.startswith("/api/"):
                return await self.api(request)
            return self.static(request)
        except Rejected as refused:
            return error(refused.code)
        except Exception as problem:
            log.error("internal error: %s", type(problem).__name__)
            return error("internal_error")

    async def api(self, request: web.Request) -> web.Response:
        path = request.path
        reading = request.method in ("GET", "HEAD")
        if path == "/api/turns" and request.method == "POST":
            body = await read_turn(request)
            turn_id = body["turn_id"]
            chat_id, new = self.store.accept(turn_id, body["chat_id"], body["prompt"])
            if new:
                self.runner.start(chat_id, turn_id)
            return reply({"chat_id": chat_id, "turn_id": turn_id}, 202 if new else 200)
        if path == "/api/chats" and reading:
            return reply({"chats": self.store.chats()})
        if match := re.fullmatch(r"/api/chats/([^/]+)", path):
            if reading:
                if not is_id(match[1]):
                    raise Rejected("invalid_request")
                return reply(self.store.snapshot(match[1]))
        raise Rejected("not_found")

    def static(self, request: web.Request) -> web.StreamResponse:
        root = self.config.public.resolve()
        path = "index.html" if request.path == "/" else request.path.lstrip("/")
        if request.method not in ("GET", "HEAD") or "\0" in path:
            raise Rejected("not_found")
        file = (root / path).resolve()
        if not file.is_relative_to(root) or not file.is_file():
            raise Rejected("not_found")
        return web.FileResponse(
            file,
            headers={
                "Cache-Control": "no-cache",
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
                "Content-Security-Policy": "frame-ancestors 'none'",
            },
        )

    async def close(self, _app=None):
        await self.runner.stop()
        self.store.close()


HUB = web.AppKey("hub", Hub)


def make_app(config: Config) -> web.Application:
    hub = Hub(config)
    app = web.Application()
    app[HUB] = hub
    app.router.add_route("*", "/{path:.*}", hub.handle)
    app.on_cleanup.append(hub.close)
    return app
