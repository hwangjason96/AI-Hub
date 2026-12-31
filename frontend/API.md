# Stage 1 · LLM Chat API

[Plan](PLAN.md) · One origin for browser and hub. CLI sessions stay server-side.

## Access and routes

Bind to localhost only. Accept only the exact configured `.ts.net` host over HTTPS via `tailscale serve`, or `localhost` on the configured HTTP port in tests. Require a matching Origin (scheme, host and port) on POST and check it whenever present on GET. No CORS or Tailscale user check.

Reject a disallowed Host, missing required Origin or mismatched Origin with `403 forbidden` before routing or doing work. Return JSON even for blocked page requests. On API 403 show a page-level access error, preserve drafts and stop polling and automatic retries.

| Request | Success |
| --- | --- |
| `GET /` | `200` HTML from `frontend/public/index.html`. Serve static files only within `frontend/public/`. |
| `POST /api/turns` | `202` accepted or `200` replay with the same receipt. |
| `GET /api/chats` | `200` Recents. |
| `GET /api/chats/{chat_id}` | `200` chat snapshot, even if every model failed. |

API responses use UTF-8 `application/json` and `Cache-Control: no-store`. Fields are required, including nullable ones. IDs are lowercase UUIDv4 strings with hyphens (8-4-4-4-12 hex digits). Times are RFC 3339 UTC ending in `Z`, with optional fractional seconds.

## Sending a prompt

POST exactly three fields in a UTF-8 JSON object.

| Field | Value |
| --- | --- |
| `turn_id` | Globally unique browser-generated ID per intentional send. |
| `chat_id` | `null` for a new chat, otherwise the server-assigned ID. |
| `prompt` | String with non-whitespace content, at most 16,000 Unicode code points. Preserve whitespace and line breaks. |

Atomically create the chat if needed, append the turn with three pending results and update Recents. After commit return a receipt object containing the assigned `chat_id` and submitted `turn_id`. The chat is immediately readable. Only first acceptance starts calls.

**Retry** resends the exact original request, including an initial `null`. Identical retries return the original receipt even concurrently, while busy or after completion. Edited text needs a fresh ID. A retry never reruns a model.

## Reading chats

Recents returns `{"chats":[]}` when empty. Sort summaries by latest accepted turn first, then ascending `chat_id`. Each contains `chat_id`, `updated_at` (that acceptance time) and `title` (first 60 code points of the first prompt after trimming and collapsing whitespace to single spaces).

A snapshot adds `turns` to the summary, oldest first. Each turn has `turn_id`, original `prompt`, acceptance time `created_at` and `results` keyed by `claude`, `gpt` and `gemini`. Reads never change state.

## Results

Each result goes from `pending` to one immutable final state.

| `status` | Other fields |
| --- | --- |
| `pending` | None. The chat stays busy while any result is pending. |
| `answered` | `text` with non-whitespace content. Keep Gemini source URLs inline. |
| `failed` | `code`, safe plain-text `message` and `reset_at` (null unless a limit reset is known). |

Show failures only in their panel. Codes are `sign_in_required`, `limit_reached`, `timeout`, `interrupted` (restart), `context_limit` (suggest New chat) and `model_error` (including empty or whitespace-only answers).

Render text literally. Link only validated absolute HTTP or HTTPS source URLs in Gemini answers. Open them in a new tab with `target="_blank"` and `rel="noopener noreferrer"`.

## HTTP errors

Use `{"error":{"code":"chat_busy","message":"Wait for this chat to finish."}}` with safe plain text. Apply the first matching check in order, including for concurrent submissions.

1. Check access as above.
2. Return JSON `404 not_found` for unknown API routes under `/api/`. Never serve HTML there.
3. POST accepts only `application/json` with no parameters or just `charset=utf-8` (case-insensitive). Otherwise return `415 unsupported_media_type`.
4. Return `400 invalid_request` for malformed JSON, wrong fields or types, invalid IDs (including path IDs) or blank prompts. Next reject oversized prompts with `413 prompt_too_long`.
5. For a known turn ID, return the receipt if original chat ID and prompt match, otherwise `409 turn_id_conflict`.
6. Missing chat on read or follow-up gives `404 chat_not_found`. For new turns check `409 chat_busy` before `409 chat_full` at 100 accepted turns. Keep full chats readable and offer New chat with the unsent draft.

Unexpected hub failures return `500 internal_error`. Preserve the request for Retry if delivery is uncertain.

# Stage 2 · Barrack projects

Reuse Stage 1 access, JSON, ID and error conventions.

| Request | Success |
| --- | --- |
| `GET /api/projects` | `200` with active summaries in name order under `projects`. Empty list is `{"projects":[]}`. |
| `POST /api/projects` | `201` with the ready project. |
| `GET /api/projects/{project_id}` | `200` with the active project. |
| `POST /api/projects/{project_id}/archive` | Send `{}`. Return `200` with `{"archived":true}`, including repeats. Keep all files and records. |

Create accepts exactly these fields.

- `name` must fully match `[A-Za-z][A-Za-z0-9_-]{0,63}`.
- `goal` is a nonblank string.
- `score` contains `metric` (nonblank string), `direction` (`higher` or `lower`) and `margin` (finite number ≥ 0 in metric units).

A summary has `project_id`, `name`, `letter` (uppercase first letter) and `color` (server-assigned `#RRGGBB`). Names are unique ignoring case. Letter/color pairs are unique. Both reservations survive archiving.

A full project adds `goal`, `score` and `current_task` with `type` set to `build`, `text` equal to the goal and `status` set to `not_started`. Empty panels need no data.

Invalid input gives `400 invalid_request`. Unknown IDs and reads of archived projects give `404 project_not_found`. Duplicate names or occupied paths give `409 name_taken`. Only an identical create may resume a pending project. Repo failure gives `500 repo_creation_failed`. Keep unfinished projects hidden. If a reply is lost, refresh the list before retrying.
