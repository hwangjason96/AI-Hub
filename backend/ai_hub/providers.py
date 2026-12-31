"""How to call each CLI and read what it prints. No I/O with the network here."""

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from .sandbox import login_folder, login_mounts

NAMES = {"claude": "Claude", "gpt": "GPT", "gemini": "Gemini"}

INSTRUCTIONS = (
    "You are {name}, answering questions in a private chat app. {tools} "
    "You cannot open or change files, run commands or use apps, and you should say so "
    "if asked to. Answer the user directly."
)
NO_TOOLS = "You have no tools and cannot search the web."
SEARCH = (
    "Your only tool is web search. Use it for current facts, and write out the full "
    "http(s) URL of each source you used."
)


@dataclass
class Role:
    """What a call is for. Only Gemini can be given a tool, and only web search."""

    instructions: str
    search: bool = False


def chat_role(model: str) -> Role:
    search = model == "gemini"
    tools = SEARCH if search else NO_TOOLS
    return Role(INSTRUCTIONS.format(name=NAMES[model], tools=tools), search)


@dataclass
class Outcome:
    text: str = ""
    session_id: str = ""
    code: str = ""  # empty when answered
    temporary: bool = False
    reset_at: str | None = None
    tools: tuple[str, ...] = ()
    worked: bool = False  # the model had begun, so the call counts even if it failed
    refused: bool = False


def utc(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def message(model: str, code: str) -> str:
    """Fixed wording, so raw CLI output never reaches the browser."""
    name = NAMES[model]
    return {
        "sign_in_required": f"{name} needs a new sign-in on the Pi.",
        "limit_reached": f"{name} has reached its usage limit.",
        "timeout": f"{name} took too long to answer.",
        "interrupted": f"The hub restarted before {name} answered.",
        "context_limit": f"This chat is too long for {name}. Start a new chat.",
        "model_error": f"{name} could not answer this prompt.",
    }[code]


# Checked in order against error output only, never against an answer.
ERRORS = [
    ("sign_in_required", False, r"not logged in|log ?in again|sign in again|please sign in"
     r"|authentication (required|failed)|authentication_error|invalid authentication"
     r"|token (has )?(expired|been revoked|was revoked)|no_credential|\b401\b|unauthorized"),
    ("context_limit", False, r"context window|context_length_exceeded|prompt is too long"
     r"|prompt_too_long|input token count|maximum context"),
    ("limit_reached", False, r"hit your .{0,30}limit|usage limit|limit reached|quota"
     r"|out of (credits|usage)|usage_limit_reached|usage not included"),
    ("limit_reached", False, r"\b429\b|too many requests|rate.?limit|resource_exhausted"),
    ("timeout", False, r"\b(408|504)\b|timed? ?-?out|deadline.?exceeded"),
    # Connection and server errors, the only ones worth a retry.
    ("model_error", True, r"\b(404|500|502|503|529)\b|overloaded|unavailable"
     r"|at capacity|no capacity|internal (server )?error|stream disconnected"
     r"|connection (error|reset|refused|closed)|network|name resolution"
     r"|error sending request|unexpected eof|dns"),
]  # fmt: skip


def classify(error: str) -> Outcome:
    # A model that does not exist also gives a 404, but will not appear on a retry.
    if re.search(r"issue with the selected model|not recognized as a known model", error):
        return Outcome(code="model_error")
    for code, temporary, pattern in ERRORS:
        if re.search(pattern, error, re.I):
            return Outcome(code=code, temporary=temporary)
    return Outcome(code="model_error")


def json_lines(stdout: str) -> list[dict]:
    out = []
    for line in stdout.splitlines():
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            out.append(value)
    return out


def finish(text, session_id: str, tools=()) -> Outcome:
    if not isinstance(text, str) or not text.strip() or not session_id:
        return Outcome(code="model_error", tools=tuple(tools))
    return Outcome(text=text, session_id=session_id, tools=tuple(tools))


def adopt_sessions(state: Path, folder: str):
    """Make a CLI's private folder, moving in sessions saved by the first version."""
    target = state / folder
    target.mkdir(parents=True, exist_ok=True)
    old = state / ".sessions"
    if old.is_dir():
        target.rmdir()  # only ever empty here
        old.rename(target)


class Claude:
    model = "claude"

    def env(self, home: Path) -> dict[str, str]:
        return {
            "DISABLE_AUTOUPDATER": "1",
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            # Only the login is read and written here. The rest stays in ~/.claude.
            "CLAUDE_SECURESTORAGE_CONFIG_DIR": str(login_folder(home, "claude")),
        }

    def logins(self, home: Path) -> list[Path]:
        return [home / ".claude/.credentials.json"]

    def mounts(self, home: Path, state: Path, data: Path, role: Role) -> list[str]:
        adopt_sessions(state, ".claude/projects")
        inside = login_folder(home, "claude")
        return login_mounts(home / ".claude", {".credentials.json"}, inside)

    def args(self, session_id: str | None, chosen: str | None, role: Role) -> list[str]:
        args = [
            "-p", "--safe-mode", "--tools", "", "--strict-mcp-config",
            "--disable-slash-commands", "--no-chrome", "--system-prompt",
            role.instructions,
            "--output-format", "stream-json", "--verbose",
            # Even with no tools, "@/path" in a prompt attaches that file unless denied.
            "--settings", '{"permissions": {"deny": ["Read"]}}',
        ]  # fmt: skip
        if chosen:
            args += ["--model", chosen]
        return args + (["--resume", session_id] if session_id else [])

    def parse(self, stdout: str, stderr: str) -> Outcome:
        events = json_lines(stdout)
        tools = [
            block.get("name", "?")
            for e in events
            if e.get("type") == "assistant"
            for block in e.get("message", {}).get("content", [])
            if "tool_use" in block.get("type", "")
        ]
        result = next((e for e in reversed(events) if e.get("type") == "result"), None)
        if result and not result.get("is_error"):
            return finish(result.get("result"), result.get("session_id", ""), tools)
        detail = stderr
        if result:
            keys = ("api_error_status", "api_error", "api_error_type", "terminal_reason",
                    "result", "errors")  # fmt: skip
            detail += " ".join(str(result.get(k) or "") for k in keys)
        outcome = classify(detail)
        for e in events:
            info = e.get("rate_limit_info") or {}
            if info.get("status") == "rejected":
                outcome = Outcome(code="limit_reached")
                if info.get("resetsAt"):
                    outcome.reset_at = utc(info["resetsAt"])
        return outcome


    def began(self, stdout: str) -> tuple[bool, bool]:
        """Whether the model did any work, and whether it refused."""
        # The CLI writes its own errors as messages from a "<synthetic>" model.
        said = [
            m for e in json_lines(stdout)
            if e.get("type") == "assistant" and (m := e.get("message") or {}).get("model")
            != "<synthetic>"
        ]  # fmt: skip
        return bool(said), any(m.get("stop_reason") == "refusal" for m in said)


class Codex:
    model = "gpt"
    # With the trimmed catalogue below these leave the model with no tools at all.
    disabled = (
        "shell_tool unified_exec apps plugins browser_use browser_use_external computer_use"
        " in_app_browser image_generation multi_agent goals hooks shell_snapshot view_image"
        " sleep_tool tool_suggest skill_mcp_dependency_install workspace_dependencies"
        " remote_plugin daemon_auto_start daemon_updates defer_async_user_messaging"
        " model_catalog_lookup model_catalog_in_context code_mode_host"
    ).split()
    settings = (
        'sandbox_mode="read-only"', 'approval_policy="never"',
        "skills.bundled.enabled=false", "skills.include_instructions=false",
        "include_permissions_instructions=false", "include_apps_instructions=false",
        "include_collaboration_mode_instructions=false", "include_environment_context=false",
        "project_doc_max_bytes=0", "tools.experimental_request_user_input.enabled=false",
        "agents.enabled=false", 'model_catalog_json="/opt/codex-models.json"',
        'model_instructions_file="/opt/instructions.md"',
    )  # fmt: skip

    def env(self, home: Path) -> dict[str, str]:
        return {"CODEX_SQLITE_HOME": str(home / ".sqlite")}

    def logins(self, home: Path) -> list[Path]:
        return [home / ".codex/auth.json"]

    def mounts(self, home: Path, state: Path, data: Path, role: Role) -> list[str]:
        adopt_sessions(state, ".codex/sessions")
        (state / ".sqlite").mkdir(exist_ok=True)
        # codex follows these links when it locks and replaces its login, so a refresh
        # reaches the real folder and everything else stays in this private one.
        inside = login_folder(home, "codex")
        for name in ("auth.json", "auth.lock"):
            link = state / ".codex" / name
            link.unlink(missing_ok=True)
            link.symlink_to(inside / name)
        instructions = state / ".instructions.md"
        instructions.write_text(role.instructions)
        return [
            *login_mounts(home / ".codex", {"auth.json"}, inside),
            # Missing only while the list itself is being fetched.
            "--ro-bind-try", str(data / "codex-models.json"), "/opt/codex-models.json",
            "--ro-bind", str(instructions), "/opt/instructions.md",
        ]  # fmt: skip

    def args(self, session_id: str | None, chosen: str | None, role: Role) -> list[str]:
        args = ["exec"] + (["resume"] if session_id else [])
        args += ["--json", "--skip-git-repo-check", "--ignore-user-config", "--ignore-rules",
                 "--web-search", "disabled"]  # fmt: skip
        for setting in self.settings:
            args += ["-c", setting]
        for feature in self.disabled:
            args += ["--disable", feature]
        if chosen:
            args += ["--model", chosen]
        return args + ([session_id] if session_id else []) + ["-"]

    def parse(self, stdout: str, stderr: str) -> Outcome:
        session_id, text, tools, errors, done = "", "", [], [], False
        for e in json_lines(stdout):
            kind = e.get("type")
            if kind == "thread.started":
                session_id = e.get("thread_id", "")
            elif kind == "turn.completed":
                done = True
            elif kind in ("error", "turn.failed"):
                errors.append(json.dumps(e))
            elif kind == "item.completed":
                item = e.get("item", {})
                if item.get("type") == "agent_message":
                    text = item.get("text", "")
                elif item.get("type") not in ("reasoning", "error"):
                    tools.append(item.get("type", "?"))
        if done:
            return finish(text, session_id, tools)
        return classify(" ".join(errors) or stderr)

    def began(self, stdout: str) -> tuple[bool, bool]:
        return any(e.get("type") == "item.completed" for e in json_lines(stdout)), False

    @staticmethod
    def trim_catalogue(raw: str) -> str:
        """The CLI's own model list, minus every tool a model would be offered."""
        models = json.loads(raw)["models"]
        if not models:
            raise ValueError("empty model list")
        for m in models:
            m.update(
                apply_patch_tool_type=None,
                experimental_supported_tools=[],
                tool_mode="direct",
                multi_agent_version=None,
                supports_search_tool=False,
            )
        return json.dumps({"models": models})


class Agy:
    model = "gemini"
    # agy uses the first file only when the second, an empty marker, exists.
    login = ("antigravity-oauth-token-unified", "antigravity-oauth-token-unified-session")

    def env(self, home: Path) -> dict[str, str]:
        return {}

    def logins(self, home: Path) -> list[Path]:
        return [home / ".gemini/antigravity-cli" / name for name in self.login]

    def mounts(self, home: Path, state: Path, data: Path, role: Role) -> list[str]:
        agents = state / ".gemini/config/agents"
        agents.mkdir(parents=True, exist_ok=True)
        # A custom agent gets only the tools it lists. Without this, agy runs shell
        # commands in print mode without asking.
        (agents / "hub-chat.md").write_text(
            "---\nname: hub-chat\ndescription: Answers questions, with web search.\n"
            f"mainAgent: true\nsubagent: false\ntools: [{'search_web' if role.search else ''}]\n---\n"
            + role.instructions
        )
        (state / ".gemini/config/config.json").write_text(
            '{"plugins": {"swarm": {"enabled": false}}}'
        )
        (state / ".gemini/antigravity-cli").mkdir(exist_ok=True)
        # Google logins are not replaced on refresh, so read-only is safe here.
        return [x for f in self.logins(home) for x in ("--ro-bind", str(f), str(f))]

    def args(self, session_id: str | None, chosen: str | None, role: Role) -> list[str]:
        args = ["--output-format", "stream-json", "--agent", "hub-chat",
                "--disable-slash-commands", "--no-server"]  # fmt: skip
        if chosen:
            args += ["--model", chosen]
        return args + (["--conversation", session_id] if session_id else [])

    def parse(self, stdout: str, stderr: str) -> Outcome:
        result, tools = None, []
        for e in json_lines(stdout):
            step = e.get("step_update") or {}
            if step.get("step_type") == "tool" and step.get("state") == "DONE":
                tools.append(step.get("tool_name", "?"))
            if e.get("event") == "result":
                result = e.get("result") or {}
            elif "status" in e and "response" in e:
                result = e  # start-up errors use the plain JSON shape
        if result and result.get("status") == "SUCCESS":
            return finish(result.get("response"), result.get("conversation_id", ""), tools)
        return classify(str((result or {}).get("error") or "") or stderr or stdout)

    def began(self, stdout: str) -> tuple[bool, bool]:
        return any(e.get("step_update") for e in json_lines(stdout)), False


PROVIDERS = {p.model: p for p in (Claude(), Codex(), Agy())}
