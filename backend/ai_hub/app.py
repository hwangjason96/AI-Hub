"""The HTTP contract in frontend/API.md, and the static front end."""

import json
import logging
import math
import re

from aiohttp import web

from .config import Config
from .gitwork import Git
from .projects import Projects
from .repos import Repos
from .runner import Runner
from .store import Rejected, Store
from .workflow import ACTIONS, Workflow

log = logging.getLogger("ai_hub")

MAX_PROMPT = 16_000
MAX_NAME, MAX_GOAL, MAX_METRIC = 64, 16_000, 128
# Only protects memory. It is far above any real request, because a body that is not read
# in full cannot be validated, and invalid_request comes before prompt_too_long.
MAX_BODY = 16 << 20
UUID4 = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
NAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]*")
# Unicode's White_Space characters. str.strip() alone also takes four control characters.
SPACE = (
    "\t\n\v\f\r \x85\xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009"
    "\u200a\u2028\u2029\u202f\u205f\u3000"
)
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
    "project_too_long": (413, "The name, goal or metric is too long."),
    "project_id_conflict": (409, "This project ID was already used for a different request."),
    "project_not_found": (404, "This project does not exist."),
    "name_taken": (409, "This name is already in use. Choose another."),
    "repo_creation_failed": (500, "The project's repo could not be created. Try again."),
    "task_id_conflict": (409, "This task ID was already used for a different request."),
    "action_id_conflict": (409, "This action ID was already used for a different decision."),
    "task_not_found": (404, "This task does not exist."),
    "project_busy": (409, "Finish or cancel this project's current task first."),
    "stale_task": (409, "The task has changed. Look at it again before deciding."),
    "action_not_allowed": (409, "That is not possible at this point."),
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


async def read_json(request: web.Request, fields: set[str], too_long: str) -> dict:
    types = request.headers.getall("Content-Type", [])
    if len(types) != 1 or not JSON_TYPE.fullmatch(types[0].strip()):
        raise Rejected("unsupported_media_type")
    raw = bytearray()
    async for chunk in request.content.iter_chunked(65536):
        raw += chunk
        if len(raw) > MAX_BODY:
            raise Rejected(too_long)
    try:
        body = json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
    except (ValueError, RecursionError):
        raise Rejected("invalid_request") from None
    if not isinstance(body, dict) or set(body) != fields:
        raise Rejected("invalid_request")
    return body


def is_text(value) -> bool:
    if not isinstance(value, str):
        return False
    try:
        value.encode("utf-8")  # refuses unpaired surrogates
    except UnicodeEncodeError:
        return False
    return True


async def read_turn(request: web.Request) -> dict:
    body = await read_json(request, {"turn_id", "chat_id", "prompt"}, "prompt_too_long")
    prompt = body["prompt"]
    if (
        not is_text(prompt)
        or not prompt.strip()
        or not is_id(body["turn_id"])
        or not (body["chat_id"] is None or is_id(body["chat_id"]))
    ):
        raise Rejected("invalid_request")
    if len(prompt) > MAX_PROMPT:
        raise Rejected("prompt_too_long")
    return body


async def read_modify(request: web.Request) -> dict:
    body = await read_json(request, {"task_id", "prompt"}, "prompt_too_long")
    if not is_id(body["task_id"]) or not is_text(body["prompt"]) or not body["prompt"].strip():
        raise Rejected("invalid_request")
    return body


async def read_action(request: web.Request) -> dict:
    body = await read_json(request, {"action_id", "version", "action"}, "invalid_request")
    if (
        not is_id(body["action_id"])
        or type(body["version"]) is not int
        or not 0 < body["version"] < 2**53
        or body["action"] not in ACTIONS
    ):
        raise Rejected("invalid_request")
    return body


def read_margin(value) -> float:
    if type(value) not in (int, float):
        raise Rejected("invalid_request")
    try:
        margin = float(value)
    except OverflowError:
        raise Rejected("invalid_request") from None
    if not math.isfinite(margin) or margin < 0:
        raise Rejected("invalid_request")
    return margin + 0.0  # turns -0.0 into 0.0


async def read_project(request: web.Request) -> dict:
    body = await read_json(request, {"project_id", "name", "goal", "score"}, "project_too_long")
    score = body["score"]
    if not isinstance(score, dict) or set(score) != {"metric", "direction", "margin"}:
        raise Rejected("invalid_request")
    texts = body["name"], body["goal"], score["metric"]
    if not all(is_text(text) for text in texts):
        raise Rejected("invalid_request")
    name, goal, metric = (text.strip(SPACE) for text in texts)
    if (
        not is_id(body["project_id"])
        or not NAME.fullmatch(name)
        or not goal
        or not metric
        or score["direction"] not in ("higher", "lower")
    ):
        raise Rejected("invalid_request")
    margin = read_margin(score["margin"])
    if len(name) > MAX_NAME or len(goal) > MAX_GOAL or len(metric) > MAX_METRIC:
        raise Rejected("project_too_long")
    return {
        "project_id": body["project_id"],
        "name": name,
        "goal": goal,
        "score": {"metric": metric, "direction": score["direction"], "margin": margin},
    }


class Hub:
    def __init__(self, config: Config):
        self.config = config
        config.data.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.store = Store(config.data / "hub.db")
        self.runner = Runner(config, self.store)
        self.runner.recover()
        repos = Repos(config.networks, config.git)
        self.workflow = Workflow(config, self.store, self.runner, Git(repos, config.data))
        self.projects = Projects(self.store, repos, self.workflow.wake)
        self.projects.recover()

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
        if path == "/api/projects":
            if reading:
                return reply({"projects": self.store.projects()})
            if request.method == "POST":
                return reply(await self.projects.create(await read_project(request)), 201)
        if (match := re.fullmatch(r"/api/projects/([^/]+)", path)) and reading:
            if not is_id(match[1]):
                raise Rejected("invalid_request")
            return reply(self.store.active_project(match[1]))
        if (match := re.fullmatch(r"/api/projects/([^/]+)/tasks", path)) and (
            request.method == "POST"
        ):
            body = await read_modify(request)
            if not is_id(match[1]):
                raise Rejected("invalid_request")
            if len(body["prompt"]) > MAX_PROMPT:
                raise Rejected("prompt_too_long")
            receipt, new = self.workflow.modify(match[1], body["task_id"], body["prompt"])
            return reply(receipt, 202 if new else 200)
        if (match := re.fullmatch(r"/api/tasks/([^/]+)", path)) and reading:
            if not is_id(match[1]):
                raise Rejected("invalid_request")
            return reply(self.workflow.read(match[1]))
        if (match := re.fullmatch(r"/api/tasks/([^/]+)/actions", path)) and (
            request.method == "POST"
        ):
            body = await read_action(request)
            if not is_id(match[1]):
                raise Rejected("invalid_request")
            receipt, new = self.workflow.act(match[1], **body)
            return reply(receipt, 202 if new else 200)
        if match := re.fullmatch(r"/api/projects/([^/]+)/archive", path):
            if request.method == "POST":
                await read_json(request, set(), "invalid_request")
                if not is_id(match[1]):
                    raise Rejected("invalid_request")
                self.store.archive_project(match[1])
                return reply({"archived": True})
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

    async def start(self, _app=None):
        self.workflow.start()

    async def close(self, _app=None):
        await self.workflow.stop()
        await self.projects.stop()
        await self.runner.stop()
        self.store.close()


HUB = web.AppKey("hub", Hub)


def make_app(config: Config) -> web.Application:
    hub = Hub(config)
    app = web.Application()
    app[HUB] = hub
    app.router.add_route("*", "/{path:.*}", hub.handle)
    app.on_startup.append(hub.start)
    app.on_cleanup.append(hub.close)
    return app
