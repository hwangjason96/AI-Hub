"""The HTTP contract in frontend/API.md, and the static front end."""

import asyncio
import json
import logging
import math
import re

from aiohttp import web

from .automate import Automate
from .config import Config
from .datasets import Datasets
from .gitwork import Git
from .projects import Projects
from .repos import Repos
from .runner import Runner
from .store import Rejected, Store
from .training import Training
from .workflow import ACTIONS, Workflow

log = logging.getLogger("ai_hub")
RETRY = 5  # seconds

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
    "project_busy": (409, "Finish or stop this project's current task or training run first."),
    "stale_task": (409, "The task has changed. Look at it again before deciding."),
    "action_not_allowed": (409, "That is not possible at this point."),
    "run_id_conflict": (409, "This run ID was already used for a different request."),
    "run_not_found": (404, "This training run does not exist."),
    "stale_run": (409, "The run has changed. Look at it again before deciding."),
    "run_busy": (409, "Wait for this project's current run, or stop it first."),
    "training_missing": (
        409,
        "Merge a project with train.py and training.json first. Ask Modify to add training support.",
    ),
    "repo_changed": (409, "The project's repo was changed outside the hub."),
    "unsafe_path": (
        409,
        "The project holds a link, an unsupported file type or a path the hub cannot use.",
    ),
    "context_limit": (409, "The project's files are too large to train."),
    "invalid_training_config": (409, "The project's training.json is not valid. Ask Modify to fix it."),
    "gpu_unavailable": (409, "The graphics card or its environment on the Pi cannot be used."),
    "model_missing": (409, "The base model is not in the hub's models folder."),
    "invalid_model": (409, "The base model's folder cannot be used. The back-end README says what it needs."),
    "model_changed": (409, "The base model's files were changed after their first use."),
    "repo_error": (500, "A Git operation on the project's repo failed."),
    "stale_automation": (409, "Automate has changed. Look at it again before deciding."),
    "automation_busy": (409, "Automate is on for a project. Turn it off first."),
    "session_not_found": (404, "This automation session does not exist."),
    "cycle_not_found": (404, "This cycle does not exist."),
    "version_not_found": (404, "This version does not exist."),
    "stale_head": (409, "The project has a newer version. Look at it again before deciding."),
    "no_change": (409, "The project already has the content of this version."),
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


async def read_run(request: web.Request) -> dict:
    body = await read_json(request, {"run_id"}, "invalid_request")
    if not is_id(body["run_id"]):
        raise Rejected("invalid_request")
    return body


async def read_final(request: web.Request) -> dict:
    body = await read_json(request, {"action_id", "version"}, "invalid_request")
    version = body["version"]
    if not is_id(body["action_id"]) or type(version) is not int or not 0 < version < 2**53:
        raise Rejected("invalid_request")
    return body


async def read_stop(request: web.Request) -> dict:
    body = await read_json(request, {"action_id", "target"}, "invalid_request")
    if not is_id(body["action_id"]) or body["target"] not in ("training", "final"):
        raise Rejected("invalid_request")
    return body


async def read_automation(request: web.Request) -> dict:
    body = await read_json(request, {"action_id", "version", "action"}, "invalid_request")
    version = body["version"]
    if (
        not is_id(body["action_id"])
        or type(version) is not int
        or not 0 < version < 2**53
        or body["action"] not in ("on", "off", "resume")
    ):
        raise Rejected("invalid_request")
    return body


async def read_analysis(request: web.Request) -> dict:
    body = await read_json(request, {"action_id", "session_id", "action"}, "invalid_request")
    ids = is_id(body["action_id"]) and is_id(body["session_id"])
    if not ids or body["action"] not in ("analyze", "decline"):
        raise Rejected("invalid_request")
    return body


async def read_return(request: web.Request) -> dict:
    body = await read_json(request, {"action_id", "head", "task_id"}, "invalid_request")
    head = body["head"]
    if (
        not is_id(body["action_id"])
        or not is_id(body["task_id"])
        or not isinstance(head, str)
        or not re.fullmatch(r"[0-9a-f]{40}", head)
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
        git, self.datasets = Git(repos, config.data), Datasets(config.data)
        self.workflow = Workflow(config, self.store, self.runner, git, self.datasets)
        self.training = Training(config, self.store, git, self.datasets)
        self.automate = Automate(self.store, self.runner, git, self.workflow, self.training)
        self.projects = Projects(self.store, repos, self.project_ready)
        self.projects.recover()
        self.project_ready()

    def project_ready(self):
        """At startup and after a project is created."""
        try:
            self.datasets.prepare([p["project_id"] for p in self.store.projects()])
        except OSError as problem:
            log.error("data folders: %s", problem.strerror)
        self.workflow.wake()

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
        if (match := re.fullmatch(r"/api/projects/([^/]+)/runs", path)) and (
            reading or request.method == "POST"
        ):
            if reading:
                query = list(request.query.items())
                if not is_id(match[1]) or len(query) > 1 or not all(
                    name == "before" and is_id(value) for name, value in query
                ):
                    raise Rejected("invalid_request")
                found = await self.training.listing(match[1], request.query.get("before"))
                if code := found["reason"]:
                    found["reason"] = {"code": code, "message": ERRORS[code][1]}
                return reply(found)
            body = await read_run(request)
            if not is_id(match[1]) or request.query:
                raise Rejected("invalid_request")
            receipt, new = await self.training.train(match[1], body["run_id"])
            return reply(receipt, 202 if new else 200)
        if match := re.fullmatch(r"/api/runs/([^/]+)(/final|/stop)?", path):
            if reading if not match[2] else request.method == "POST":
                read = {"/final": read_final, "/stop": read_stop}.get(match[2])
                body = await read(request) if read else {}
                if not is_id(match[1]) or request.query:
                    raise Rejected("invalid_request")
                if not read:
                    return reply(self.training.read(match[1]))
                act = self.training.final if match[2] == "/final" else self.training.stop_run
                receipt, new = act(match[1], **body)
                return reply(receipt, 202 if new else 200)
        if (match := re.fullmatch(r"/api/projects/([^/]+)/automation", path)) and reading:
            query = list(request.query.items())
            if not is_id(match[1]) or len(query) > 1 or not all(
                name == "before" and is_id(value) for name, value in query
            ):
                raise Rejected("invalid_request")
            found = await self.automate.snapshot(match[1], request.query.get("before"))
            if code := found["setting"]["reason"]:
                found["setting"]["reason"] = {"code": code, "message": ERRORS[code][1]}
            return reply(found)
        if match := re.fullmatch(r"/api/projects/([^/]+)/(automation|automation/analysis|return)", path):
            if request.method == "POST":
                read, act = {
                    "automation": (read_automation, self.automate.act),
                    "automation/analysis": (read_analysis, self.automate.analysis),
                    "return": (read_return, self.automate.go_back),
                }[match[2]]
                body = await read(request)
                if not is_id(match[1]) or request.query:
                    raise Rejected("invalid_request")
                done = act(match[1], **body)
                receipt, new = done if isinstance(done, tuple) else await done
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
        self.starting = asyncio.create_task(self._start())

    async def _start(self):
        """No worker starts before the jobs of an earlier hub are seen to be gone."""
        while True:
            try:
                await asyncio.to_thread(self.workflow.box.sweep)
                await self.training.recover()
                break
            except Exception as problem:
                log.error("old jobs: %s", type(problem).__name__)
                await asyncio.sleep(RETRY)
        self.workflow.start()
        self.training.start()
        self.automate.start()

    async def close(self, _app=None):
        self.starting.cancel()
        await asyncio.gather(self.starting, return_exceptions=True)
        await self.automate.stop()
        await asyncio.gather(self.workflow.stop(), self.training.stop())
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
