# AI-Hub back end

Python service for Stage 1 (LLM Chat). The contract is [`frontend/API.md`](../frontend/API.md).

## Run

```sh
backend/deploy/install.sh                 # install or update the user service
sudo tailscale serve --bg 8787            # once: private HTTPS in front of it
systemctl --user status ai-hub
journalctl --user-unit ai-hub -f
```

The service starts at boot if lingering is on (`loginctl enable-linger`). Settings live in
`~/.local/share/ai-hub/config.env`:

| Variable | Meaning |
| --- | --- |
| `AI_HUB_HOST` | Exact `.ts.net` name. Any other host is refused. |
| `AI_HUB_PORT` | Localhost port, 8787 by default. |
| `AI_HUB_TIMEOUT` | Seconds per answer, 300 by default, retry included. |
| `AI_HUB_CLAUDE_MODEL`, `AI_HUB_GPT_MODEL`, `AI_HUB_GEMINI_MODEL` | Optional. Otherwise each CLI's default. |
| `AI_HUB_ALLOW_LOCALHOST=1` | Also accept `http://localhost:PORT`. For tests only. |
| `AI_HUB_DATA` | Data folder. For tests only. |

## Test

```sh
cd backend && .venv/bin/python -m unittest
```

The tests use a fake CLI inside the real sandbox, so they cost no tokens.

## How it works

| File | Job |
| --- | --- |
| `app.py` | HTTP: access rules, validation, error order, static files |
| `store.py` | SQLite |
| `runner.py` | Runs the three calls, retry, timeout, saved sessions, restart recovery |
| `providers.py` | Each CLI's flags, output format and error wording |
| `sandbox.py` | The bubblewrap command line |

**Sandbox.** All three CLIs run in bubblewrap with a read-only system, an empty read-only
working folder and a home that holds only this chat's session and that CLI's login. The
system `bwrap` is used if installed, otherwise the one bundled with codex. The network stays
open because the CLIs need it.

**Tools.** Each CLI is also stripped of its tools. Claude gets `--tools ""`, and a deny rule
that stops `@file` in a prompt from attaching a file. GPT gets a copy of codex's model list
with the tool entries removed (`codex-models.json`, refreshed daily). Gemini runs as a custom
agent whose only tool is `search_web`; without it, agy runs shell commands unasked.

**Sessions.** Each call works on a copy of the chat's last good session. The copy replaces the
original only when the answer is saved, in the same transaction. A failed, retried or
interrupted call therefore leaves nothing behind, and its prompt is sent with the next one.

**Retry.** A temporary error (404, 429, 5xx, network) is retried once. Limits, sign-in problems,
full contexts, timeouts and empty answers are not.
