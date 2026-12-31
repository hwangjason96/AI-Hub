# Stage 1 · Shell and LLM Chat

[Scope](../SPEC.md) · [HTTP contract](API.md)

Done when one prompt gets three independent answers, each model remembers the first question on follow-up, and Recents restores all three histories.

## 1. Claude builds the Python service

- **Startup and access.** Start at boot with a user-level systemd service under `homelabglobal` using saved CLI logins. Jason runs any `sudo` commands. Listen only on localhost behind `tailscale serve` HTTPS. Enforce the [host and origin rules](API.md#access-and-routes). Tailscale access suffices without a user identity check.
- **Storage.** Serve only `frontend/public/`. The only hub storage outside the repo is `~/.local/share/ai-hub/` for SQLite and empty chat folders. Run every CLI call from an empty folder there. Keep credentials and raw diagnostics out of responses and logs. No API keys.
- **Isolation.** Disable all tools in `claude`. Sandbox `codex` and official, unmodified `agy`, exposing only each CLI’s required runtime, login, isolated session and service access. Enforce restrictions in the sandbox even when a CLI lacks per-tool switches. Models cannot change files or access personal files or apps. Only Gemini may search the web. Disable user-global tools, MCP servers, plugins and memory for all three.
- **Follow-ups.** Save each CLI’s native session ID per chat and model in SQLite. Resume that session across restarts. Prepend any prompts missing from it in order, then send the current prompt once. Never replay the transcript or share answers between models.
- **Execution.** After committing a turn, call all three models concurrently. Allow one retry per model only for a quick temporary error. Use stdin for prompts where supported. On timeout kill the entire process tree for that call. Save each result immediately. On restart mark only pending results interrupted. Browser activity never cancels work.

## 2. GPT builds the browser interface

Use static HTML, CSS and JavaScript with the HTTP contract above.

- Load Recents on the left beside a blank chat. New chat opens a blank composer. Only accepted turns create Recents entries. Show prompts and each model’s own answers or errors oldest first in equal Claude, GPT and Gemini columns. On phones stack them and close the menu after New chat or a Recents selection.
- Label Gemini’s web search. Render content as text except for [safe Gemini source links](API.md#results). Announce each panel’s status independently and support keyboard navigation.
- Below the panels put a multiline composer, Send and this reminder.

  > AI can make mistakes. The models can’t see each other’s answers.

- Keep the draft until acknowledgment. On timeout, lost reply or server failure show a **Retry** button that resends the exact saved request with the same `turn_id`. Sending edits creates a new turn. Block another send in that chat during submission and while answers are pending. Keep other chats usable.
- Refresh Recents on acknowledgment and return. Fetch the selected chat on open, acknowledgment and return. Poll once a second while pending, one request at a time. Show answers as they arrive. Ignore stale reads, retain visible results and back off on connection loss.
- Center two square module buttons at the bottom of both screens. Highlight the active one. Training Barrack shows a Stage 2 placeholder. Preserve selection and drafts across switches.

## 3. Verify and review

- **Controlled tests.** Cover [API](API.md) routes, error precedence, limits, concurrent retries, staggered answers, isolated session resumption, missed prompts, all panel failures, timeout cleanup and restart recovery. Check mobile navigation, keyboard use, safe links, failed sends and switching chats mid-turn.
- **Live on the Pi.** Verify private HTTPS access. Ask all three to remember “cedar,” ask for the word, then reload and reopen both turns from Recents. Request a current fact with sources and verify actual search activity only for Gemini. Ask each model to create a harmless test file in its empty folder. Verify directly that no file appeared.
- Gemini audits the diff and test results. Each owner fixes and retests their layer in turn. Jason reviews and merges.
