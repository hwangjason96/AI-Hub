# Stage 1 · Shell and LLM Chat

Proposed for Gemini’s critique and Jason’s approval. [SPEC.md](../SPEC.md) defines the scope. [API.md](API.md) is the only interface between the two layers.

**Stage 1 is done when** Jason can send one prompt and see three independent answers, ask a follow-up that shows each model remembers the first question, then reopen the conversation from Recents with all three histories intact.

## What Jason sees

- **Desktop.** Put New chat and Recents in the left sidebar. Give Claude, GPT and Gemini equal columns in that order. Each shows the shared prompts paired with that model’s own answers or errors, oldest first. Mark Gemini as the only panel with web search.
- **Phone.** Stack the same panels vertically. A menu button opens the sidebar. Selecting a chat closes the menu.
- **Composer.** Put one multiline prompt box and Send below the panels. Keep this reminder directly underneath, including on phones.

  > AI can make mistakes. The models can’t see each other’s answers.

- **Navigation.** Center two square, labeled module buttons along the bottom of both screens. Highlight the selected module. Training Barrack opens a placeholder explaining that projects arrive in Stage 2. Returning restores the selected chat and draft. Project controls, workflows, training and Automate are outside Stage 1.

## One conversation

1. Open on a blank chat with Recents loaded. New chat clears the selection and opens a blank composer. An empty draft never creates a Recents entry.
2. On Send, keep the submitted text until the server acknowledges it. Show a waiting state in each panel. Disable a second send in that chat until all three results settle. Other chats remain usable.
3. The Python service saves the turn in SQLite and starts the three CLI calls concurrently. It owns the work even if the browser disconnects. Save each result as it arrives.
4. Fetch the selected chat immediately after acknowledgment and about once per second while it has pending results. Show each complete answer on the first read that includes it. This adds about a second at most on a healthy connection and avoids a separate streaming endpoint.
5. Show a sign-in request, limit with reset time if known, or other failure only in the affected panel. A lost connection to the hub gets one page-level notice. Keep visible answers, retry reads with backoff and use the [same turn ID](API.md#sending-a-prompt) if delivery is uncertain.
6. Refresh Recents after a send and when returning to Chat. Selecting a chat fetches its saved history and resumes polling if necessary. Ignore late responses for a previous selection. Changing chats, switching modules and closing the page never cancel server work.

## Build order after approval

### 1. Claude · service, tests and deployment

1. **Verify the CLI boundaries first.** Check the installed `claude`, `codex` and official, unmodified `agy` for unattended text calls using their existing subscription sign-ins. Run each chat invocation in a fresh empty directory outside the checkout and any project or instruction tree. Keep the hub running independently of the page.
2. **Enforce answer-only access.** Deny model tools for files, shell commands and other actions. Allow only Gemini’s web search. Verify the restrictions with the installed tools before enabling each adapter. An empty directory or a prompt alone cannot enforce them. If a safe configuration is unavailable, leave that adapter disabled, report a panel error and flag the acceptance blocker. Never add API keys or expose saved sign-ins, raw CLI output or diagnostics.
3. **Persist isolated sessions.** Keep one logical session per chat and model. Build its context from that chat’s user prompts and only that model’s successful answers in turn order. Include the current prompt once. A missed answer contributes no assistant message. Use the persisted history to restore context after a restart. Never send the three-panel API response to a model.
4. **Dispatch once.** Save the turn and three pending results atomically before dispatch. Enforce one active turn per chat and the API’s replay rules in storage. Make at most one call per model per turn. Apply a finite timeout to each independently. On service restart preserve completed results and mark unfinished ones interrupted, avoiding duplicate calls. Generate titles locally. Keep Automate’s weekly cap out of Chat.
5. **Serve privately.** Start the Python service on Pi boot, serve the static frontend and JSON API on one origin, and restrict access to Jason over Tailscale. Validate the host and origin for browser writes, allow no cross-origin access and keep SQLite and CLI state outside the web root. Exercise the API with controlled CLI substitutes before live checks.

### 2. GPT · browser interface

Build the responsive shell and chat flows above with static HTML, CSS and browser JavaScript served by the Python hub. Use only the documented HTTP interface. Keep the selected chat, drafts and pending submissions separate from panel rendering. Render prompts, model text, source URLs and errors as text so model content cannot execute in the page. Keep keyboard focus, accessible button names and per-panel status announcements usable while answers arrive.

### 3. Gemini and Jason · review

Gemini audits the diff and test evidence. Each layer’s owner fixes its findings in turn and reruns the relevant checks. Jason reviews and merges. Start each handoff with a clean tree and commit each owner’s work before the next writer starts.

## Acceptance checks

| Check | Evidence to collect |
| --- | --- |
| Three independent calls | Wait for all three test adapters to start, then release one. Its answer appears while the others still show pending. Repeating the HTTP submission produces no extra calls. |
| API contract | Check empty Recents, a blank prompt, an unknown chat, concurrent duplicate submissions, a reused ID with changed text and a second send while busy. Verify response bodies, status codes and call counts against [API.md](API.md). |
| Session isolation | Give each adapter a distinct first answer. Inspect each follow-up input for the earlier prompt and its own answer only. A second chat starts with no prior messages. |
| Partial failure | Simulate sign-in, limit, timeout and CLI errors in turn. The other panels finish, the failure survives reopening and a follow-up can proceed. |
| Recovery | Drop the acknowledgment and retry. Switch modules, change chats and close the browser during work. Reopen from Recents and verify order, no duplicates and no answers in the wrong chat. Restart the service mid-turn and check completed and interrupted results. |
| Layout and permissions | Check desktop and phone layouts, keyboard navigation, the exact reminder and safe display of HTML-like text. Verify tool restrictions, empty working directories, Gemini-only search and Tailscale-only access. |
| Live sign-off on the Pi | Send “Remember the word cedar.” Get an answer from each model. Ask “What word did I ask you to remember?” All three should answer “cedar.” Open New chat, reload and select the original from Recents. Verify both turns in all panels. |
