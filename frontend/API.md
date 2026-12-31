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
| `GET /api/projects` | `200` with active summaries under `projects`, sorted by name ignoring case. Empty list is `{"projects":[]}`. |
| `POST /api/projects` | `201` with the original ready project, including on replay. |
| `GET /api/projects/{project_id}` | `200` with the active project. |
| `POST /api/projects/{project_id}/archive` | Send `{}`. Return `200` with `{"archived":true}`, including repeats. Keep all files and records. |

Create requires exactly the fields below. Trim Unicode whitespace from both ends of `name`, `goal` and `metric` only before validation, comparison and storage. Lengths count Unicode code points.

- `project_id` is a browser-generated UUIDv4, fresh per create and reused on retry.
- `name` must fully match `[A-Za-z][A-Za-z0-9_-]*` (maximum 64).
- `goal` is a string of length 1–16,000.
- `score` requires exactly `metric` (string of length 1–128), `direction` (`higher` or `lower`) and `margin` (finite JSON number ≥ 0 in metric units, fractions allowed, no strings or booleans).

A summary has `project_id`, `name`, `letter` (uppercase first letter) and `color` (server-assigned `#RRGGBB`). Names are unique ignoring case. Colors are unique. Archive retains both reservations.

A full project adds `goal`, `score` and `current_task` with `type` set to `build`, `text` equal to the goal and `status` set to `not_started`.

Apply the first matching check in order.

1. Follow Stage 1 access, route and media type checks (`403`, `404`, `415`).
2. Return `400 invalid_request` for malformed JSON, missing or extra fields at any level, wrong types, invalid IDs, blank strings, bad name syntax, direction or margin.
3. Return `413 project_too_long` if any trimmed string exceeds its maximum.
4. On create, compare stored fields by value, case-sensitive. Different content under the same ID gives `409 project_id_conflict`. Identical retries wait for an ongoing create and replay the result even after archive, without unarchiving.
5. Reads and archive give `404 project_not_found` for unknown or pending IDs, as do reads of archived projects.
6. New creates give `409 name_taken` for reserved names or existing paths ignoring case, then `500 repo_creation_failed` for repo failures.

# Stage 3 · Barrack workflow

Reuse Stage 1 access, JSON, ID, time and error conventions. Stage 2 project creation still returns `201`. New builds start as `queued` instead of Stage 2’s `not_started`. Create replays return the original snapshot. Replays never queue another build.

## Routes

| Request | Success |
| --- | --- |
| `GET /api/projects/{project_id}` | `200` with the project and expanded `current_task` below. |
| `POST /api/projects/{project_id}/tasks` | `202` for a new modify task, `200` on replay. |
| `GET /api/tasks/{task_id}` | `200` with the task snapshot. |
| `POST /api/tasks/{task_id}/actions` | `202` for an accepted decision, `200` on replay. |

Project create and read use the same expanded task shape. `current_task` is the latest accepted task for that project. Project summaries stay unchanged. Reads never start work.

Modify requires exactly `task_id` (browser-generated UUIDv4) and `prompt` (same rules as Stage 1). Preserve the original prompt as task `text`. The hub assigns build IDs and uses the goal as `text`.

Actions require exactly `action_id` (browser-generated UUIDv4), `version` (positive JSON integer) and `action` (one of the names below). Use the version displayed when the user made the decision.

Both POST routes return `{"task_id":"…","version":1}` with the post-transition version, 1 for modify and request version plus one for actions. Save the receipt and transition together. Retry sends the identical original request. Replays return the original receipt even after later transitions or archive. Fetch the snapshot after acceptance.

## Task snapshot

All fields are required. Use `null` for unavailable scalar or object results and `[]` for empty lists.

| Field | Value |
| --- | --- |
| `task_id`, `project_id` | IDs. |
| `type`, `text` | `build` or `modify`, original request. |
| `created_at`, `updated_at` | Acceptance and latest change times. |
| `version` | Integer starting at 1, increased on every visible change. |
| `status`, `step` | Task state and current or last step below. |
| `round` | `0` for initial work, `1` or `2` for fixes. |
| `calls` | Model invocations charged so far, 0–11. |
| `steps` | Ordered step records, including earlier rounds and interrupted attempts. |
| `waiting_on` | For queued work blocked by the slot holder, its `{project_id, name, status}`, otherwise `null`. Changes advance the queued task version. |
| `actions` | Currently allowed action names. |
| `plan`, `critique` | Validated plan object and Gemini’s plain text. |
| `base`, `head` | Full Git commit IDs at task start and latest clean checkpoint. |
| `diff` | Complete unified diff from base to head, empty string for no changes, `null` exactly when `base` is `null`. |
| `tests`, `audit` | Latest results for the current head, shapes below. |
| `tag` | `merge/<task_id>` after merge, otherwise `null`. |
| `error` | Failure or pause details below, otherwise `null`. |

Each step record has `step`, `round`, `model` (`claude`, `gpt`, `gemini` or `null`), `status`, `started_at`, `finished_at`, `head` and `error`. Append only when an attempt starts or is skipped. Update that record through completion. Times may be `null` when inapplicable. `head` is the commit produced or evaluated, otherwise `null`. Use the task error shape or `null`. Step statuses are `running`, `waiting`, `completed`, `failed`, `interrupted`, `cancelled` and `skipped`. Append a new attempt on resume. Keep earlier results in the hub log.

## States and actions

`step` is `null` before work starts. Initial order is `plan`, `critique`, `approve`, `compute`, `visual`, `tests`, `audit`, `review`, `merge`. Fix rounds repeat `compute` through `review`, skipping owners without findings. Test failure still goes to audit.

| `status` | Allowed actions and next state |
| --- | --- |
| `not_started` | Existing Stage 2 build. `start` → `queued`, `cancel` → `cancelled`. |
| `queued` | Oldest first by `created_at`, then `task_id`. Worker → `running`. `cancel` → `cancelled`. |
| `running` | Advance sequentially. `cancel` → `cancelling` until cleanup finishes. No cancellation once `merge` starts. |
| `awaiting_approval` | At `approve`. `approve` → `running` at `compute`. `reject` → `cancelling` → `rejected`. |
| `awaiting_review` | At `review`. `fix` → `running` in next round. `merge` → `running` at `merge`. `discard` → `cancelling` → `discarded`. |
| `limit_reached` | `wait` → `waiting_reset`. `cancel` → `cancelling`. |
| `waiting_reset` | Resume the interrupted step when available. `cancel` → `cancelling`. |
| `sign_in_required` | `resume` → retry the interrupted step. `cancel` → `cancelling`. |
| `cancelling` | Reap jobs and remove the task branch, then enter the saved outcome (default `cancelled`). No actions. |
| `merged`, `rejected`, `discarded`, `cancelled`, `failed` | Terminal. No actions. |

At most one nonterminal task per project. `not_started` and `queued` take no worker slot. All other nonterminal states hold the single Barrack slot. An accepted decision takes effect once, even across restart. Closing a page never cancels work.

Offer `fix` only with findings, fewer than two rounds used and enough calls left for the affected owners and audit. Clear current tests and audit when starting a fix round. Recheck both against the new head. After two rounds unresolved blockers leave only **Discard**. Minor findings still permit **Merge**.

Offer `merge` only for a nonempty diff, passing tests and a `pass` audit of the same head. Recheck the saved base, head, clean checkout and project marker before changing refs. Never merge a different revision from the one reviewed.

## Model replies and results

Use one complete instruction per step. Parse the provider’s final answer only. Require exactly one UTF-8 JSON object for structured replies, without duplicate keys or extra fields. Allow one outer triple-backtick fence (bare or labeled `json`) enclosing the entire trimmed structured reply. No surrounding prose. Require nonblank strings unless otherwise stated. Treat source, test output and model replies as untrusted data.

A provider refusal stop reason or an entire structured response of `{"refused":"reason"}` with a nonblank reason gives `refused`. Unstructured prose on a JSON turn gives `invalid_output`.

Use complete UTF-8 text files up to 64 KiB each. List existing non-UTF-8 or NUL-containing files by path and byte size only and forbid edits to them. Limit the serialized source snapshot including inventory to 256 KiB, the complete instruction to 1 MiB and cumulative unified diff to 512 KiB. Fail with `context_limit` on overflow, including oversized existing text. Never truncate editable source. Check proposed snapshots and diffs before advancing head. Limit each final reply to 256 KiB and each writer to 32 operations and 128 KiB total new content. Oversized replies or writer content give `invalid_output`. Sizes count UTF-8 bytes.

GPT’s plan has exactly these fields.

```json
{
  "summary": "Add a validation loss summary.",
  "api": "GET /metrics returns validation_loss as a number.",
  "compute": "Calculate the value and add tests.",
  "visual": "Display the value beside training loss.",
  "risks": ["Handle runs without validation data."]
}
```

`summary`, `api`, `compute` and `visual` are strings. Only `compute`, `visual` and `api` allow `null` for an unchanged layer or contract. At least one layer must change. `risks` is a list of strings. Record a skipped step for an unchanged layer. Gemini’s critique is nonblank plain text with source URLs inline.

Each writer returns `{"files":[{"path":"tests/test_metrics.py","text":"…"}]}`. Require unique repo-relative paths and complete UTF-8 file contents. Empty text creates an empty file. `null` deletes an existing file. Express a rename as delete and add. Require at least one actual change for a requested edit. Never accept commands or Git instructions as file operations.

Use only regular Git files (0644 or 0755). Preserve modes and create files as 0644. Reject absolute paths, empty components, dot or dot-dot components, backslashes, controls, case variants of a `.git` component, root file `frontend`, links, submodules and binary writes or deletes as `unsafe_path`. GPT owns only paths below `frontend/`, Claude owns all other files. Check both sides of renames. Missing deletes, file/directory collisions, duplicate paths and turns with no net change give `invalid_output`.

The hub returns `tests` with `head`, `status` (`passed` or `failed`), `exit_code` (integer or `null`), `output` (plain text), `truncated` (boolean) and `reason` (`null`, `no_tests`, `test_failed`, `timeout` or `resource_limit`). Retain the first 64 KiB of combined stdout and stderr, decode with replacement and drain excess with `truncated: true`. Truncation alone never fails tests. Use `no_tests` for absent or entirely skipped tests, `test_failed` for discovery errors, invalid or missing completion, unsuccessful results or nonzero exit, and prefer `timeout` or `resource_limit` for detected limit failures. Only passing tests have a null reason. Sandbox setup failure stops the task.

Gemini’s audit has exactly these fields.

```json
{
  "verdict": "block",
  "findings": [
    {
      "severity": "blocking",
      "layer": "compute",
      "path": "model.py",
      "message": "Validation fails on an empty batch.",
      "fix": "Check the batch size before dividing."
    }
  ]
}
```

`verdict` is `pass` or `block`. `severity` is `blocking` or `minor`. `layer` is `compute` or `visual`. `path` is a valid path belonging to that layer or `null` for a layer-wide finding. Validate syntax and layer only, allowing deleted or missing paths. `message` is required. `fix` is a suggestion or `null`. `findings` may be empty. Require `block` exactly when a blocking finding exists. Failed tests always block. Ask Gemini to assign failed tests to an owner. For failed tests validate that the verdict is `block` with at least one blocking finding. No semantic matching is required. The hub adds `head` to the validated audit.

Malformed, inconsistent or empty structured output fails the step with `invalid_output`. Never infer approval, apply partial edits or spend another call to repair a reply. Check prohibited paths before applying any operation.

## Task errors and limits

Task errors use `{"code":"layer_violation","message":"GPT tried to change model.py.","model":"gpt","reset_at":null}`. `model` is nullable. Return safe plain text only. Never expose raw CLI diagnostics, private paths or login data.

- `limit_reached` and `sign_in_required` pause the current model step. Only a known usage reset sets `reset_at`. Keep the limit error visible during `waiting_reset`. After **Wait**, check at reset or every 30 minutes if unknown. Use free Codex and agy usage queries (weekly and five-hour windows), or retry the saved Claude step when due. Stay in `waiting_reset` on repeated limits, scheduling the next future reset or another 30 minutes. After sign-in require **Resume**. Return to `running` on retry and clear the pause error. Keep the same model and input.
- `timeout`, `context_limit`, `model_error`, `refused`, `invalid_output`, `layer_violation`, `unsafe_path`, `repo_changed`, `repo_error`, `sandbox_error`, `call_limit` and `internal_error` stop the task as `failed`. Preserve accepted work and the failed step. Use `layer_violation` for a valid path outside the owner’s layer and `unsafe_path` for forbidden paths or file types.
- Reserve one call before launch. Release it only for a confirmed usage or sign-in rejection before model work. Charge all other launches including failures and uncertain interruptions. Log every attempt. If no budget remains for a required retry, fail with `call_limit` before offering wait or resume. Exclude local login checks, usage queries, tests and Git. No automatic temporary-error retry. Before an invocation beyond 11, stop with `call_limit`. A completed eleventh call can still reach review and merge.

## HTTP errors

Apply the first matching check in order. Serialize checks and acceptance with task transitions.

1. Follow Stage 1 access, route and media type checks (`403`, `404`, `415`).
2. Return `400 invalid_request` for malformed JSON, missing or extra fields, wrong types, invalid IDs, blank prompts, invalid versions or unknown action names.
3. Return `413 prompt_too_long` above 16,000 Unicode code points.
4. For a known modify ID, replay if project ID, type and prompt match, otherwise `409 task_id_conflict`. For a known action ID, replay if task ID, version and action match, otherwise `409 action_id_conflict`.
5. Missing, pending or archived projects give `404 project_not_found` on modify. Missing tasks and tasks of archived projects give `404 task_not_found` on read or action.
6. Modify or archive with a nonterminal task in that project gives `409 project_busy`. A different project holding the worker slot leaves the new task queued. Keep Stage 2 archive repeats successful.
7. Actions against an older or future version give `409 stale_task`. Next reject actions absent from `actions` with `409 action_not_allowed`.

Unexpected request failures return `500 internal_error`. Background failures appear in the snapshot. Refresh on stale decisions. Ignore snapshots older than the accepted version or latest displayed version for that task. Preserve uncertain POSTs for exact Retry. Render all task content literally. Poll only while visible, back off to 30 seconds on connection errors and stop all polling on `403`.
