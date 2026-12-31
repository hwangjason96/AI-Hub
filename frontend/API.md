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

# Stage 4 · Fallback and layer crossing

Extend Stage 3. Routes, request bodies, receipts, HTTP errors, task statuses, actions, polling, test results and merge conditions stay unchanged.

## Task snapshot

Extend Stage 3 **Task snapshot** with these required fields and revised `calls` range.

| Field | Value |
| --- | --- |
| `call_limit` | Current task allowance, integer 11–35. |
| `calls` | Charged invocations, integer 0–`call_limit`. |
| `steps[].crossing` | Crossing object below only on a writer attempt that entered voting, otherwise `null`. |
| `steps[].proposal` | Zero-based index in `steps` of the proposing writer for a vote attempt, otherwise `null`. |
| `steps[].vote` | Validated vote object below on a completed vote attempt, otherwise `null`. |

`steps[].model` is the actual caller, including replacement writers and auditors. Keep `compute` or `visual` as the writing step regardless of model. Add `vote` to task and record `step` values. Every vote record has `head` equal to its proposal’s `crossing.head`. No new step statuses.

A crossing has exactly these fields.

| Field | Value |
| --- | --- |
| `reason` | Writer’s nonblank explanation, at most 1,000 Unicode code points. |
| `paths` | Nonempty list of exact outside paths in proposal order. |
| `head` | Full clean commit ID the proposal applies to. |
| `status` | `pending`, `approved`, `denied` or `cancelled`. |

A vote has exactly the fields shown in `{"vote":"yes","reason":"The chart needs the new field."}`. `vote` is `yes` or `no`. Require a nonblank `reason` of at most 1,000 Unicode code points. Violations give `invalid_output`.

Keep attempt order and indices stable. Group handoffs by `round` and writing `step`. A failed writer’s `error` gives the reason for the next attempt. A repeated attempt by the same model after interruption or pause is not a handoff. Use the completed `audit` record for the reviewer of the current `audit.head`.

Show the snapshot’s `calls` and `call_limit`, each writer and failure, crossing paths and reason, each voter and reason or error, the decision and the auditor. Render all content literally. When all writers fail, show all three reasons together.

## Writing steps

The assigned layer determines path permissions for every writer.

| `step` | Model order | Permitted paths without a vote |
| --- | --- | --- |
| `compute` | `claude`, `gpt`, `gemini` | All valid paths outside `frontend/`. |
| `visual` | `gpt`, `claude`, `gemini` | Valid paths below `frontend/` only. |

Use this order afresh for each requested layer in rounds 0, 1 and 2. Keep Stage 3 skips. Only writing steps fall back.

Freeze the complete layer instruction, including the role instruction, source and any fix inputs, before the first launch. Save its clean `head`. Every writer gets the same instruction unchanged. Never append earlier answers, failures or votes. Use fresh sessions without tools, including an explicit `agy` agent with `tools: []` for Gemini.

Accept the Stage 3 `files` object or exactly this extended form.

```json
{
  "files": [
    {"path": "metrics.py", "text": "…"},
    {"path": "frontend/chart.js", "text": "…"}
  ],
  "crossing": "The chart must read the renamed metric in the same change."
}
```

If compute already committed an approved crossing into `frontend/` in this round, tell the requested visual step it may return exactly `{"files":[]}` when its work is already complete. Mark that attempt `completed` at the unchanged head, without a commit. Continue to tests and audit. In every other case require a net change.

Apply Stage 3 **Model replies and results** in this order, stopping at the first error.

1. Check reply size, JSON and schema. Optional `crossing` must be a nonblank string of at most 1,000 Unicode code points (`invalid_output`).
2. Check all paths, modes and file types (`unsafe_path`). Derive outside paths from all operations, including deletes and both sides of renames.
3. Outside paths without a reason give `layer_violation`. A reason without outside paths gives `invalid_output`.
4. Check operation and content limits, duplicates, deletes, collisions and net change. Each outside operation must itself change the path (`invalid_output`).
5. Check the proposed source, cumulative diff and, for crossings, the complete serialized vote instruction below against the Stage 3 limits of 256 KiB, 512 KiB and 1 MiB respectively (`context_limit`).
6. Allow one crossing per layer per round across all writers. A second valid request gives `layer_violation`. Only entry into voting uses the allowance and sets the writer’s `crossing`. Earlier rejections leave it null and grant no votes.

No operation reaches the task ref until the entire edit is accepted.

| Outcome | Result |
| --- | --- |
| Writer `refused`, `invalid_output`, `layer_violation`, `unsafe_path`, `timeout`, `model_error` | Fail that attempt and move on. |
| Writer `context_limit` from the provider or proposed source, diff or vote instruction | Fail that attempt and move on. |
| `context_limit` preparing the existing source or initial step instruction, unsafe existing tree | Fail the task. |
| `limit_reached`, `sign_in_required` | Pause the actual caller. |
| `repo_changed`, `repo_error`, `sandbox_error`, `internal_error`, `call_limit` | Fail the task. |
| Failed project tests, including test timeout | Continue to audit. |

A fault in one model’s CLI, catalogue or login file is a model failure (`model_error` unless a more specific provider outcome applies). Failure to start or enforce the shared sandbox, including missing `bwrap`, stops the task with `sandbox_error`. Unexpected hub failures give `internal_error`.

Use Stage 3 refusal detection. Only a valid final `{"refused":"reason"}` supplies custom error text, even with a provider refusal signal. Keep up to 500 Unicode code points of safe printable text. Otherwise use the standard refusal message for a provider refusal. Never infer refusal from prose or diagnostics.

On a failed edit close the writer record as `failed` with the actual model and safe error. Preserve its reason, including a safe refusal explanation when supplied. Drop the proposal’s authority and any private candidate tree. Keep `head` and `diff` unchanged. Save the failure before checking the repo for the next attempt.

If another writer remains, save the next model and allowance together. Keep `running` at the same layer with task `error: null`. After the third failure set `status: "failed"` with `all_writers_failed`. Keep all three attempt errors, accepted head, diff and task branch. Never start another round automatically.

## Crossing votes

`vote` runs inside the proposing writing step. No user approval or new action.

1. Save the complete validated proposal privately, including writer, layer, round, parent head and exact operations. Set the writer record to `waiting` with no error and `crossing.status: "pending"`. Set task `step: "vote"` and `status: "running"`. Freeze the validated vote instruction and grant the first voter one call.
2. Ask the other two models sequentially in `claude`, `gpt`, `gemini` order, excluding the proposer. Give both the same bounded instruction containing the request, plan, critique, source, the writer’s tests and layer findings in fix rounds, layer, proposer, complete proposed operations, outside paths and reason. Treat them as untrusted data. No tools, previous votes or file operations in a vote reply.
3. Append one record per vote attempt with `proposal` pointing to the writer. Keep the writer waiting while these records open and close. A valid yes or no completes the voter record with `vote`. Record a malformed answer as `failed` with `invalid_output`. Record refusal, timeout, model error or provider context failure as `failed` with its own code. Each such failure counts as a no. Never replace a voter or ask it to repair a reply. Stop at the first no or failed vote. Only a first yes schedules the second voter and grants one more call.
4. Pause for usage limits and sign-in under Stage 3 **Task errors and limits**. Keep the proposal and any completed vote. Resume only that voter. Local preparation, repo, sandbox, hub and budget failures stop the task.
5. Return `step` to the original layer. Only two valid yes votes set `crossing.status: "approved"`. Revalidate the saved edit against the saved head and allow exactly its listed outside operations, including their paths and contents or deletions. No directories, prefixes, other edits, changed content, later attempts or later rounds inherit permission. Check the actual tree diff and modes. Journal and advance once, completing the original writer record with the new head.
6. Otherwise set `crossing.status: "denied"`. Fail the original writer record with `crossing_denied` and follow the writing fallback order. Apply none of the proposal, including its in-layer files.

On voter retry mark only the prior voter attempt `interrupted`. Keep the writer waiting. On cancellation close all open attempts as `cancelled` with null errors. On terminal failure during pending voting cancel the waiting writer with null error and record the failure on the active voter or a hub attempt (`model: null`) if between calls, as well as on the task. Both exits change a pending crossing to `cancelled`.

Once approved, keep the decision even if application is cancelled or fails. Close the writer as `cancelled` with null error or `failed` with the application error respectively. Only a committed change establishes contribution.

Write one durable crossing decision to `task_log` with task ID, round, layer, writer, parent head, outside paths, reason, voter identities, votes and reasons or errors, and final crossing status. Include completed votes on abandonment and identify uncalled voters without creating attempts. Link the accepted commit through the existing commit log. Never expose private proposal contents through the snapshot.

## Audit

Use `gemini` until a completed `compute` or `visual` record for `gemini` has advanced this task’s head. From then on use `claude` for every audit in the task, including later fix rounds. Empty visual successes, votes, refusals and uncommitted proposals do not count as contributions.

This replaces the ordinary audit call. Send the complete cumulative diff and test results. Keep the same verdict, findings, validation, head and merge rules. Attribute errors to the actual auditor. Audit failure has no fallback.

## Calls and pauses

Use Stage 3 **Task errors and limits** with this dynamic allowance.

| Event | Change to `call_limit` |
| --- | --- |
| Task created | Start at 11. |
| Move to the next writer | Add 1 once per handoff, at most 2 per layer per round. |
| Schedule a voter | Add 1 on entering voting and 1 only on the first voter’s yes. |
| Retry, pause, review by Claude or any other event | None. |

At most two layers in three rounds give `11 + 6 × (2 + 2) = 35`. Never grant extras for skipped steps, unsuccessful third writers or rejected requests that never enter voting. A handoff or crossing can raise the allowance when `calls` already equals the previous limit. Save the event and increase atomically before checking the next launch.

Reserve one call durably before each launch. Retain Stage 3 charging and release rules, including charges for uncertain interruptions. No free model retries. Use the current `call_limit` for every launch, required retry and **Fix** eligibility check. Offer **Fix** only when the remaining allowance covers the affected owners and one audit, with the existing findings and round checks. Never count future extras in advance.

If a required call would exceed the current allowance, fail with `call_limit` before launching or offering wait or resume. A completed final call can still reach review and merge. Use the actual allowance in the error message.

Apply Stage 3 reset checks, **Wait**, **Resume** and cancellation to the actual writer, voter or auditor. A pause never changes caller, consumes a handoff or grants another allowance. Keep the whole worker slot. Clear prior wait consent when moving to another caller.

## Recovery and compatibility

Extend the existing worker and Git journal. Save frozen instructions, clean parent, current writer, crossing use, proposal, voter order, completed outcomes, pending reply and next operation as needed. Keep transient payloads private and discard them when their step ends or is abandoned. Advance `version` on every visible change.

- Before every writer or voter launch and before applying an edit, verify the project marker, original `main`, clean checkout and task ref at the saved head. Unexpected changes give `repo_changed`.
- Save each returned outcome with its attempt and call accounting before processing it. Resume saved replies locally. An interrupted launch without a saved outcome stays charged. Mark that attempt `interrupted` and retry the same caller and input if budget allows.
- Resume a saved handoff at the selected writer. Resolve a saved denial or two yes votes locally. Otherwise resume the first required unfinished voter. Resume an approved proposal locally. Never repeat a completed decision, grant, vote or writer call.
- Reconcile pending Git moves before more model work. For a journaled edit, if the ref is already at the new commit, record that head once before further checks. If still at the old parent, repeat all repo checks before moving it. Any other ref gives `repo_changed`. Preserve the actual writer and close its record even when vote records follow it. Stop on unexpected refs or checkout changes.
- An accepted cancel takes precedence over further calls and application. Ignore late replies and probe results, reap jobs and probes, then finish Stage 3 journal-aware branch cleanup. Recover `cancelling` before taking more work. Keep the merge cancellation restriction.
- Load Stage 2 `not_started` builds and all Stage 3 documents, including queued, active, interrupted, paused, awaiting decisions, cancelling, journaled and terminal tasks. Default missing `call_limit` to 11 and missing record fields to `null`. For unfinished legacy steps use the Stage 3 caller and reconstruct missing input once from the saved step and head. Preserve calls, versions, approvals, receipts, refs and history. Never restart terminal work or automatically start an old `not_started` build. Keep original create replays unchanged. Accept missing new fields on those snapshots with the same defaults.

## Task errors

Keep the existing error shape and safe text rules.

| New `code` | Where | `model` |
| --- | --- | --- |
| `crossing_denied` | Failed writer attempt after permission was denied. | Proposing writer. |
| `all_writers_failed` | Terminal task error after all three writers failed the same edit. | `null`. |

Use a short summary for `all_writers_failed`. The UI takes the three reasons in order from `failed` records matching the task’s `round` and writing `step` with non-null `model`. Never replace the third writer’s own error with the aggregate error. No new HTTP errors.

# Stage 5 · Training runs

Reuse Stage 1 access, JSON, ID, time and error conventions. Keep Stage 2 `score`, Stage 3 task routes and Stage 4 decisions. Project creation and its replay stay unchanged.

## Routes

| Request | Success |
| --- | --- |
| `GET /api/projects/{project_id}/runs` | `200` with training availability, active work and the first page of runs. |
| `GET /api/projects/{project_id}/runs?before={run_id}` | `200` with the next page. |
| `POST /api/projects/{project_id}/runs` | `202` for a new run, `200` on replay. |
| `GET /api/runs/{run_id}` | `200` with the run snapshot. |
| `POST /api/runs/{run_id}/final` | `202` for a new final evaluation, `200` on replay. |
| `POST /api/runs/{run_id}/stop` | `202` for an accepted stop, `200` on replay. |

Train requires exactly `{"run_id":"…"}`. Final requires exactly `{"action_id":"…","version":4}` with the positive integer version shown at confirmation. Stop requires exactly `{"action_id":"…","target":"training"}` with target `training` (including validation) or `final`. Generate a fresh browser UUIDv4 per intentional request.

Return `{"run_id":"…","version":1}` with the post-transition version, 1 for Train. Save the receipt and transition together. Replay the original receipt even after later changes or archive. Retry sends the identical request. Check the run ID and positive integer version, then use that version as a floor when fetching the snapshot.

## Project files

Require regular files `training.json` and `train.py` at the root of the selected commit. Apply Stage 3 **Model replies and results** path and source limits. Also cap all exported blobs together, including binaries, at 16 MiB. Check Git object sizes before reading contents for availability, Train or export. Never execute project code to inspect availability.

`training.json` is one UTF-8 JSON object of at most 16 KiB with exactly these fields.

```json
{
  "data": "dated_csv",
  "settings": {
    "seed": 42,
    "steps": 100,
    "batch_size": 64,
    "learning_rate": 0.001
  }
}
```

`data` is `dated_csv` or `synthetic`. `settings` is a project-defined object with a required integer `seed` from 0 through 2³²−1. Exclude booleans as seeds. Allow up to eight nested containers counting the settings object as one. Reject duplicate keys, nonfinite numbers and invalid Unicode. Save the whole object by value. Settings change through a project edit and merge. No command lines, environment overrides or dependency installation.

The trusted launcher uses the test environment’s Python with `-I -B`, adds the read-only export last on the import path after the gate and imports `train.py`. Require these functions.

```python
def train(settings, data, report, weights):
    ...

def score(settings, data, weights, eval_start):
    ...
```

- `settings` is a fresh copy of `training.json`’s `settings`. Use its seed for repeatable initialization and sampling.
- `data` is a `pathlib.Path` to `/data` with the read-only subdirectories in **Local data**. For `synthetic` it is empty. Generate independent training and evaluation examples from the seed. Synthetic runs have validation only and receive `eval_start=None`.
- `report(step, loss)` records training loss. `step` is a strictly increasing positive integer up to 2⁵³−1. `loss` is a finite JSON number. No booleans. Report at least once, including the last step. Space reports to stay within 10,000 points. On invalid input the launcher signals a fatal protocol violation immediately and raises `ValueError`. Latch `invalid_metrics` even if the project catches it.
- `weights` is a `pathlib.Path` to a single file. Training writes only the final model state including fitted scaling parameters to `/out/weights` (no sibling checkpoints) and returns `None`. Scoring gets the same bytes read-only and returns one finite number in the project’s `score.metric` units. Exclude booleans. Use inference mode and no fitting. For PyTorch save a state dictionary and load it on CPU with `weights_only=True`.
- Both calls must finish normally with exit code zero. No other return values, commands or files are results. The project gets no database, Git metadata, other runs or control over the next phase.

Use a separate pipe for UTF-8 JSON lines. The launcher sends exactly `{"step":1,"loss":0.5}` per report, then `{"export":true}` after a normal train return and file checks, then `{"trained":true}` after closing the weight stream, or just `{"score":0.42}` for scoring. Require newline termination, at most 256 bytes per line and 2 MiB total per phase. Validate in the parent as untrusted input, including order, exact fields, counts, numbers, completion and EOF. Reject trailing records. Drain stdout and stderr separately from results. Never parse them as metrics.

Give `plan`, `compute`, `visual` and `audit` this contract, project score, available data mode, training preview, CPU packages and limits in `agents.py`. Include the measured 2.7 seconds per step for one 3.16M-parameter transformer with four threads. Budget conservatively for contention and validation. Give web-enabled `critique` the contract and limits without a preview. Instruct models never to copy preview records into replies, code or search queries. Preserve Stage 4 **Recovery and compatibility** and fallback inputs. No extra calls.

Require support on new builds, preservation on modify and migration of older projects on request. Include a small offline `unittest` with invented fixtures covering both functions, reports and weight reload. For dated predictions test that changing observations unavailable at prediction time leaves the prediction unchanged. Ask audit to check horizons, scaling and leakage. Never substitute generated examples for missing market data.

## Local data

Use `AI_HUB_DATA/datasets/<project_id>/`, with `AI_HUB_DATA` defaulting to the existing hub data directory. Create an empty private folder for each project, including older projects. Document the location and preparation in the back-end README. Jason supplies the files locally. No upload, URL or fetch route.

For `dated_csv` accept flat regular files with ASCII names matching `[A-Za-z0-9._-]+\.csv` in full, for example `SPY.csv`. Open relative to verified directory descriptors without following links. Reject links, multiple hard links, special files, directories and unexpected entries. Limit input to 10,000 files, 64 MiB each and 2 GiB total. Check while reading. Require UTF-8 comma-separated CSV with standard quoting, first header field `date`, at least one observation per file and consistent field count within each file. Parse every first field as a real `YYYY-MM-DD` date. Malformed data or dates after the UTC day of capture give `invalid_data`.

Choose the latest calendar month containing at least ten distinct observation dates across all files. Set `final_start` to its first day, `validation_start` to the preceding month’s first day and exclusive `end` to the following month’s first day. Ignore later rows after validation of input. December qualifies on December 31 if it has ten dates, even without a December 31 row. Require a qualifying month and at least one row in each partition or fail with `data_missing`. Never skip a missing validation month.

| Directory under `/data` | Dates | Mounted for |
| --- | --- | --- |
| `train/` | Before `validation_start` | All phases |
| `validation/` | From `validation_start` up to but excluding `final_start` | Both scores |
| `final/` | From `final_start` up to but excluding `end` | Final score only |

The hub writes separate filtered CSVs preserving basename, header and row order. Omit files without rows in that partition. Mount only these directories read-only, never the source, snapshot parent or source descriptors. Scoring uses older partitions for history. Pass `eval_start` as the ISO start date of the scored month. Score only targets observed in that month with the entire prediction horizon available by its end in the supplied rows. At each prediction use only information available before the target becomes known. Fit scaling on training alone. Jason supplies correctly dated features without future information or held-out copies in the repo. Tests and review check semantics the hub cannot infer from dates.

Capture privately during preparation. Reject changes to the file set or inputs during capture with `data_changed`. Hash the split and disjoint filtered files in partition and filename order with SHA-256, framing each path and content with its length. Use the lowercase hex digest as `data_id`. Publish once by atomic rename into `snapshots/<data_id>/`, reusing a verified identical snapshot. Keep it immutable for every referencing run. Final always uses that run’s frozen inputs.

At task preparation apply the same filter even before a config exists. Preview only filtered training files in filename order with name, training row count, training date range, header and first two training rows. Omit raw sizes and all held-out metadata, rows and results. Bound serialized previews to 512 UTF-8 bytes per file and 8 KiB total, marking omissions. Treat as untrusted under Stage 3 instruction limits. Empty, invalid or unavailable data gives a notice without failing the task. Project tests get invented fixtures only.

## Queue and states

Train pins the full clean `main` commit, project score and settings at acceptance. Verify the project marker, checkout, ref and source as in Stage 3. Serialize Train and list availability checks with Git merge moves under the same per-project lock. Never take an unmerged task head. Use `Git.export` of the pinned commit for every phase. A later change to `main` does not invalidate it.

Keep at most one nonterminal training or final job per project. One global worker takes jobs by acceptance time, then job ID (`run_id` for Train, `action_id` for Final). Hold the slot through preparation, training, validation and cleanup. A final request joins the same queue. Keep the Barrack worker and its decisions independent. A manual merge starts no job.

| Job field | Normal progression |
| --- | --- |
| `status` | `queued` → `preparing` (export and capture) → `training` (loss and weight publication) → `validating` → `completed` |
| `final.status` | `queued` → `scoring_final` → `completed` |

Either job can fail as `failed` or stop via `stopping` → `stopped`. Only `completed`, `failed` and `stopped` are terminal. A run is active while either job exists in a nonterminal state.

A final job has its own state inside the run. It never changes the training job’s status, loss, validation score or weights. Allow one accepted final request per completed dated run. An interrupted request resumes as the same request. A stopped or failed final remains recorded. Never start another final automatically. Show earlier final requests for the same project and date range before confirmation, including unsuccessful ones.

Offer `stop` for queued, preparing, training, validating or scoring work. Match the specified run and target regardless of metric updates. Never redirect a training Stop to final scoring. A queued stop can go straight to `stopped`. Otherwise persist `stopping` before signalling the worker. An accepted stop wins over late results. Preserve accepted metrics and any already published weights. Discard partial output. Never begin the next phase after a stop.

## Sandbox and storage

Reuse `testbox.py` scope creation, startup handshake, memory watcher and cleanup. Use a distinct scope prefix per hub and job type. Keep the existing test profile.

| Limit | Training | Each score |
| --- | --- | --- |
| Wall time after gate | 90 minutes | 15 minutes |
| CPUWeight | 10 | 10 |
| Processes and threads combined | 64 | 64 |
| Summed PSS | 6 GiB | 6 GiB |
| Private `/tmp` | 512 MiB | 512 MiB |
| Weight output | 256 MiB | None |
| Combined stdout and stderr retained | 64 KiB | None |

Use bubblewrap with no network, real home, logins, GPU, host data tree or writable repo. Clear the environment. Set CPU thread counts to four. Use low scheduling weight so concurrent tests and the hub take priority under contention. Mount the system, environment, trusted launcher, exported source and selected data read-only. Keep only bounded scratch space writable. Give training a separate size-limited private output filesystem for the weight file. No writable host folder. Stream the file through a bounded pipe to private staging or use an equivalent bounded export. Never accept a path selected by project code.

Before releasing the gate verify scope membership, effective `pids.max`, `cpu.weight` against the requested value, writable mount bounds reported by the trusted launcher using `os.statvfs` and a successful positive PSS reading. No project import before release. Fail closed if setup or monitoring fails. Sample summed PSS every second and kill the scope above the limit. A short spike can pass this check. Drain stdout, stderr, protocol and weight pipes concurrently from launch through cleanup, independently of exit and monitoring. Bound cleanup even if descendants hold descriptors open. Do not persist scoring diagnostics, including in logs or model instructions.

After `train` returns `None`, require only one nonempty regular `/out/weights` within the limit. Open without following links and verify a single link. After the export record, stream through a dedicated pipe to private host staging. Drain pending protocol records before judging early bytes on the separate pipe. Kill on premature or oversized output. Require completion, zero exit, EOF and a valid byte count. Kill and reap remaining descendants and verify the scope is empty before publication. Hash and size the staged bytes in the hub, flush and atomically rename outside Git. Only verified read-only weights reach a scorer. Never deserialize them in the hub. No download or project file-serving route.

Reserve space for the bounded snapshot, staging and weights before launch. Keep at least 5 GiB free on the data filesystem. Fail on insufficient space or write failure. Keep accepted artifacts and records through archive. Remove scratch, exports, abandoned staging and unreferenced snapshots after recovery. Never delete a finished repo or another job’s files.

Persist the job, input identity, phase and artifact publication intent before relying on them. On startup sweep owned scopes and verify the owned unit listing is empty before taking work. Fail closed on listing or cleanup errors. Reconcile published files against saved sizes and digests. Finish `stopping` first. Keep queued order and terminal records. Restart an interrupted phase with its pinned commit, settings and frozen data. If capture was incomplete, repeat capture and derive the split anew before any project code runs. Never substitute a different completed snapshot or missing artifact.

On training restart increment `attempt` and start a fresh loss series. Retain earlier attempts privately. Resume interrupted validation or final scoring with the published weights. Never retrain an already published successful training phase. Keep a saved score exactly once. Never join points from different attempts.

## Run list

Return exactly these fields.

| Field | Value |
| --- | --- |
| `ready` | Boolean. The current clean `main` has a usable project contract. |
| `reason` | `null` when ready, otherwise `{code, message}` for the first repo or contract problem below. |
| `active` | Summary of the project’s queued or executing run, including final work, otherwise `null`. |
| `runs` | Up to 20 summaries, newest Train acceptance first, then ascending `run_id`. |
| `next` | Last returned `run_id` if another page exists, otherwise `null`. |

`before` continues strictly after that run in the same ordering. Include `active` independently of pagination. An empty project has `runs: []`. Availability does not launch code or scan the full dataset. Missing data can fail preparation.

A summary contains `run_id`, `project_id`, `version`, `created_at`, `head`, `status`, `validation`, `final` and `actions` from the snapshot. Keep history readable when the current repo cannot train.

## Run snapshot

All fields are required. Use `null` for unavailable values and `[]` for empty lists.

| Field | Value |
| --- | --- |
| `run_id`, `project_id` | IDs. |
| `version` | Positive integer. Advance on every visible change, including final work and metric batches. |
| `created_at`, `updated_at` | Train acceptance and latest visible change. |
| `started_at`, `finished_at` | First worker start and end of the training job. |
| `status` | Training job state. |
| `head` | Full pinned Git commit ID. |
| `config` | Saved `training.json` object. |
| `score` | Saved Stage 2 `{metric, direction, margin}`. |
| `device` | `cpu`. |
| `split` | For dated data, `{validation_start, final_start, end}` as `YYYY-MM-DD` strings, otherwise `null`. |
| `data_id` | Digest of the frozen partition manifest, `null` before capture or for synthetic data. |
| `attempt` | Training launches so far, initially 0. |
| `metrics` | Ordered `{step, loss}` points for the current training attempt. |
| `metrics_count` | Total accepted points in this attempt, initially 0. |
| `output`, `truncated` | Current attempt’s training diagnostics using Stage 3 `tests.output` and `tests.truncated` rules, initially `null` and `false`. Never include scoring diagnostics. |
| `weights` | `{bytes, sha256}` after publication, otherwise `null`. Digest is 64 lowercase hex digits. |
| `validation` | Finite validation score or `null`. |
| `final` | Final job below, otherwise `null`. |
| `prior_finals` | Count all accepted finals on other runs in this project with the same `(final_start, end)`, regardless of order, outcome or digest. Zero without a split. |
| `error` | Training job failure below, otherwise `null`. |
| `actions` | Currently allowed names from `stop`, `final`. |

`final` contains `action_id`, `status`, `created_at`, `started_at`, `finished_at`, `value` and `error`. Use the final job’s times, finite score on success and the same nullable error shape. Only `queued`, `scoring_final`, `stopping`, `completed`, `stopped` and `failed` apply.

List `stop` for a stoppable job and `final` for a completed dated run with saved weights and no previous final request. These reflect run eligibility. Disable Train and Final while list `active` is non-null. Enforce this separately with `run_busy`. Busy changes alone never advance historical versions. On Final acceptance update counts and versions of other runs with that same range atomically.

Save all accepted points up to 10,000 per attempt. Commit pending points at least once a second and at phase end. Return at most 1,000 points in `metrics`. For longer series keep first and last, divide the interior in order into 499 consecutive buckets of as nearly equal size as possible and return the minimum and maximum loss in each in step order. Break ties by earliest step and omit duplicate points. Never average scores or derive validation from the last loss.

## Failures

Use `{"code":"invalid_metrics","message":"Training reported an invalid loss."}`. Return short safe plain text. No raw exceptions, private paths, file contents or scoring output. A failed phase ends its job as `failed`.

| `code` | Cause |
| --- | --- |
| `repo_changed`, `repo_error`, `unsafe_path` | Unexpected repo identity, unavailable commit, Git failure or unsafe source. |
| `data_missing`, `invalid_data`, `data_changed` | Missing partition, invalid input or changed capture. |
| `sandbox_error` | Isolation, gate, monitoring or cleanup failure. |
| `timeout`, `resource_limit`, `disk_full` | Time, memory, process, scratch or storage limit. |
| `invalid_metrics` | Invalid, missing, excessive or out-of-order loss reports. |
| `invalid_weights` | Missing, unsafe, oversized or changed artifact. |
| `invalid_score` | Missing, malformed or nonfinite score. |
| `training_failed`, `scoring_failed` | Import, call or process failure without a more specific cause. |
| `internal_error` | Unexpected hub failure. |

Prefer an accepted stop, then a detected sandbox or resource failure, then a detected protocol violation, then process failure. Check missing results after normal exit. Retain earlier valid metrics and published artifacts. Never publish a partial score.

## HTTP errors

Apply the first matching check in order. Serialize acceptance, replay, archive and worker transitions. Keep reads free of side effects.

1. Follow Stage 1 access, route and media type checks (`403`, `404`, `415`).
2. Return `400 invalid_request` for malformed JSON, duplicate, missing or extra fields, wrong types, invalid path or body IDs, invalid versions or targets or unsupported, repeated or invalid query parameters.
3. Replay a known Train ID for the same project, otherwise `409 run_id_conflict`. Replay a known training action ID for the same run, operation and exact body, otherwise `409 action_id_conflict`.
4. Missing, pending or archived projects give `404 project_not_found` on list or Train. Unknown runs, runs of archived projects and a cursor outside the specified project give `404 run_not_found`.
5. For Final alone reject a different version with `409 stale_run`. For Train or Final reject a nonterminal project job with `409 run_busy`. For archive extend Stage 3 `409 project_busy` to include queued and executing training or final work. Keep successful archive repeats.
6. Reject an unavailable Final or Stop with `409 action_not_allowed`.
7. For Train check the project marker and clean checkout (`409 repo_changed`), existing `main` and both required files (`409 training_missing`), safe source and size (`409 unsafe_path` or `409 context_limit`), then the configuration (`409 invalid_training_config`). A Git operation failure gives `500 repo_error`. Use the same order for list `reason`. For `training_missing` say “Merge a project with train.py and training.json first. Ask Modify to add training support.”

Unexpected request failures return `500 internal_error`. Once accepted, report background failures in the run. Keep the original POST for uncertain delivery. Refresh on stale decisions. Never transfer a Stop to a later final job.

## Screen and polling

Open Training results with the active job or newest run. Show training diagnostics as literal text with a truncation notice when applicable. Explain that a task or run can block archive. Show **Train**, availability or failure text, state, **Stop**, step and loss, validation and final scores separately, metric and which direction is better. Show the date ranges, CPU, attempt, full commit, saved settings and weight size in details. Use **Past runs** with acceptance time, short commit, state and scores. Load older pages on demand. Selecting a past run never hides the active job’s Stop.

Draw loss against actual step in responsive inline SVG without libraries. Label both axes. Handle no points, one point, equal losses, negative values and very large finite values. Give the chart a text alternative with first, latest and lowest loss and a table of returned points. Label sampled series when `metrics_count > metrics.length`. Use text alongside color, native keyboard controls and polite status announcements for state changes. Preserve focus, open details and scroll position while polling. Stack below Current task at the existing phone breakpoint.

**Score final month** requires confirmation naming the run, dates and `prior_finals`. Explain that repeated use to choose a model makes the month less useful as an independent check. Never trigger it from opening a project, validation, merge or retry of Train.

Refresh the list on open, return to the module, page visibility, merge and accepted actions. Poll active work every two seconds while the project is visible, including final work while top-level `status` stays `completed`. Refresh the list when it ends. Fetch a selected historical snapshot on demand. Keep the latest version per run and ignore stale responses, earlier selections and snapshots older than a receipt. Preserve uncertain requests across navigation. Follow Stage 3 **HTTP errors** for backoff, literal rendering and `403`. Switching projects, closing the page or losing the connection never stops a job.

# Stage 6 · Automate

## Routes

Under `/api/projects/{project_id}`. Stage 1 conventions. Required fields, null if absent, [] for lists. IDs are UUIDv4, heads full commit IDs.

| Request | Exact body | Result |
| --- | --- | --- |
| GET `/automation` optionally `?before={cycle_id}` | — | 200 snapshot below |
| POST `/automation` | {action_id,version,action} | {project_id,session_id,version} |
| POST `/automation/analysis` | {action_id,session_id,action} | {project_id,session_id} |
| POST `/return` | {action_id,head,task_id} | {task_id,version} for new return task, version 1 |

Send on/off/resume with displayed version, analyze/decline or confirmed main head and target merged task ID. Fresh browser action_id per decision. 202 with resulting receipt saved atomically. Exact replay 200 even after archive. Reads never trigger work or usage queries.

## Snapshot

Return {setting,usage,current,session,sessions,cycles,next,versions}. Global setting and usage. Newest starts first (versions by merge time), ties by ID ascending.

- setting {version,server_at,owner,status,actions,reason,next_at,waiting_on,pauses}. Version starts at 1, advances on owner, state, pause, deadline or action changes. owner {project_id,name,session_id} through stopping. Project-specific actions and reason. reason is first On error {code,message} when unavailable while off or owned elsewhere.
- off allows on if eligible. On reserves one project and opens a session. waiting (clock or workers), checking (preflight), running and paused allow owner off. paused adds resume for manual blockers below. stopping and other owners allow nothing.
- While waiting next_at = max(now,last actual start + 1h), even across Off/On and restart. First due now. Never overlap or catch up. waiting_on {project_id,name,kind,status} identifies first blocker (task then run, active before queued, FIFO). Wait without preflight or calls until both workers idle and queues empty, including approval waits and Final. Recheck before dispatch. Respect FIFO once started.
- current is unfinished cycle. cycles lists up to 20 finished after cursor (exclusive). next is last cycle_id if more.
- session is latest. sessions lists latest 10. versions {head,items} gives main and all merged tasks as {task_id,cycle_id,head,tag,merged_at,kind}, kind merge/undo/return.

## Cycle

{cycle_id,session_id,project_id,number,started_at,finished_at,phase,task_id,run_id,undo_task_id,base,head,tag,score,baseline,validation,comparison,outcome,summary,pending,calls,error}

Number from 1 per session at dispatch. phase baseline → done or task → train → compare → optional undo → done. IDs link modify, training and automatic return. base and head are original and merged commits, tag is merge/<task_id>. Stage 2 score, baseline {run_id,head,validation}, numeric validation, short text summary, pending Stage 3 findings, charged call counts by model, safe error {code,message}. Terminal outcome baseline/kept/undone/discarded/failed/stopped/handed_off. Freeze finished cycles.

Before usage checks find latest completed validation excluding undos for this project, main Git tree, exact score and today’s comparison ID. Include manual runs. Synthetic uses seed. Dated hashes validation start and training and validation partitions only (names and bytes). Derive legacy values from verified snapshots. If absent run a baseline-only cycle on main without usage checks. Failure pauses baseline_failed.

Otherwise check usage then start automatic modify. Train the exact tagged merge once under Stage 5. Changed comparison ID mid-cycle gives changed and keep. Else take validation minus baseline validation, reversed for lower-is-better. Below negative margin gives worse and undo, above margin better, else within_margin, including equality. Never round. Keep both. Undo project training or validation failures too, pass reason to next plan. No repair run. Explicit Stop keeps main, ends stopped and pauses run_stopped.

## Tasks and safety

Add cycle_id to task snapshots and run summaries/snapshots, automatic boolean to tasks (old defaults null/false). Automatic actions []. Keep Stage 4 budgets, fallback, votes and independent fallback audit. Auto-approve after critique. Plan from goal, last result, unresolved bugs, risks and remedies. Review surviving Gemini fallback and minor diffs first, retaining until a later plan succeeds. Pause context_limit if they cannot fit. Forbid changes to score meaning or evaluation generation in planning and audit.

At tests enforce Stage 5 contract and export limits, unchanged mode and seed. Require first valid loss within five minutes and instruct writers accordingly. Stop check at first report. Use separate sandbox scope prefix, training partition only, never concurrent with training jobs. Project failure goes to audit with output as blocking. Data or sandbox trouble pauses instead. Fix only blocking findings with affected owners, two rounds max. Discard if blockers remain without Fix or no blockers but Merge unavailable. Failed model workflow ends failed.

On passing Gemini audit allow one minor edit to the finding’s existing regular text file in its layer under normal edit limits. Hub applies privately at step minor and repeats all tests and training checks. Success permits merge with original audit, no extra call. Otherwise retain audited head and log pending finding. Keep normal merge checks elsewhere.

Type return restores selected verified merge tree (undo uses base atop exact bad merge). queued → running at merge → merged/failed. Manual cancel only while queued. Run ahead of queues and independently of another project waiting for user input. No preview, models or training. New single-parent commit atop confirmed main via ordinary branch, journal, recovery and merge/<new task_id>. Preserve history. Never overwrite hand edits or unexpected refs.

Save IDs before dispatch. Complete all sweeps and recovery before any worker starts. Reconcile once by ID. Allowlist model inputs and cycle history using permitted Stage 5 context and structured fields above only. Run inputs limited to run_id, head, tree, validation, comparison and sanitized training/validation errors. Never copy run snapshots, raw logs, data_id, final rows, filenames from Final, final boundaries, counts, errors or scores. Final stays manual.

## Usage and pauses

usage keyed claude/gpt/gemini, each {observed_at,weekly,five_hour,status,message}. Windows {used_percent,reset_at}, unrounded account totals 0–100. Status known/unknown/sign_in_required/limit_reached/overage. Keep paid extras disabled.

Save usage after every call. Parse Claude rate_limit_event even on successful chat and manual tasks. Before cycle model work and every automatic launch including retries, fallback and votes check saved readings and refresh GPT and Gemini free. Reuse Claude only under five minutes old and before reset. Otherwise one tiny isolated probe only after free checks pass and no cap, limit or manual blocker applies. Count separately even on failure.

pauses lists {code,model,message,reset_at,check_at} in this order then model order above. Save deadlines across restart.

- overage (isUsingOverage true), sign_in_required require correction and Resume. Off cannot clear overage.
- weekly_cap at ≥80%, limit_reached at ≥100% five-hour or provider rejection. Wait until reset then recheck. Without reset check every 30 minutes until renewed. Resume cannot bypass.
- usage_unknown on missing/invalid weekly or failed probe. Recheck after 30 minutes, no earlier probe.
- repo_changed, repo_error, sandbox_error, data_missing, invalid_data, data_changed, disk_full, context_limit, internal_error require correction and Resume.
- baseline_failed, repeated_failures, run_stopped require Resume for next eligible cycle. Three consecutive failed, discarded or project-failure undone cycles trigger repeated_failures. Show reasons. Valid worse scores break streak. Resume resets count.

Finish current step, hold chain until all clear. Task status paused releases slot. Requeue at saved step with same input and votes, no fallback for quota or login, no repeated answered calls. Manual use unaffected.

## Off and analysis

Persist stopping immediately. No new automatic step or decision. Finish started merge or undo. Cancel never-started tasks. Finish any other running step then clear automatic, retain cycle_id and ordinary gate actions if reached, otherwise leave unfinished work paused (including already paused). Manual paused actions resume → queued at saved step or cancel. Clean up branches and pending votes even on requeued cancellation. Stop queued training. Finish running job including validation and keep without undo. Record handed_off for transferred work, stopped for interrupted sequences. Close session, release owner and offer analysis together.

Session {session_id,project_id,started_at,finished_at,elapsed_seconds,cycles,calls,probes,analysis}. Whole seconds through Off including downtime, cycles started, charges by model excluding probes, integer Claude probes. analysis {status,actions,requested_at,finished_at,text,error}. offered allows analyze/decline, declined allows analyze. unavailable while active, queued/running/completed/failed allow nothing. Same error shape as cycle.

Ask “Automation ran for x hours and y minutes. Do you want an analysis of the workflow?” Whole hours and remaining minutes. Yes queues one manual tool-free GPT report from frozen safe session counts and recent details covering cycles, changes, outcomes, validation, handoffs, errors and calls. No declines. Keep logs either way. Recover queued reports, publish saved answers, fail interrupted launches with interrupted. Never repeat.

## HTTP errors

First match, serialized. Default 409.

1. Stage 1 access, route, media checks. 400 invalid_request for malformed JSON, duplicate/missing/extra fields, invalid types, IDs, heads, actions, nonpositive/noninteger versions or invalid/repeated/unknown query parameters.
2. Replay same Stage 6 action_id, path and body else action_id_conflict for reuse.
3. 404 project_not_found for missing/pending/archived, then 404 session_not_found, cycle_not_found or version_not_found for unknown or foreign session, cursor or merged task respectively.
4. Setting stale_automation on version mismatch, then automation_busy for different owner. Return automation_busy if reserved here. Setting or analysis wrong state gives action_not_allowed.
5. On and return reject unfinished project task (project_busy), then training or Final (run_busy). On follows Stage 5 Train check 7.
6. Return checks marker and clean checkout (repo_changed), confirmed head (stale_head), tag identity (repo_changed), safe target (unsafe_path), identical tree (no_change). Git failures 500 repo_error, unexpected failures 500 internal_error.
7. Existing routes after replay, existence and stale checks before busy checks, reservation blocks Modify/archive with project_busy and Train/Final with automation_busy. Unfinished return blocks all four with project_busy. Keep Stop available.

## Screen and polling

Top-right Automate shows off/on/paused/stopping, disabled without selection. Show other owner with Open project, reason, step, next start, blocker, pauses, usage and resets. Follow actions. Show cycles with comparisons, errors, tags and task/run links, older pages, versions and session offers/reports. Confirm return showing both commits and new commit effect.

Refresh on selection, visibility, module return and acceptance. Poll visible active work including stopping, return and reports every 2s, otherwise or on error every 30s. For hourly/reset waits use 30s and deadline from server_at. Follow new IDs with existing polls. Ignore stale selections, responses and versions below receipts. Refresh conflicts, preserve uncertain requests for exact Retry. Keep Stage 1 403 handling and Stage 5 accessible phone layout.

# Stage 7 · GPU training

Extend Stages 5–6. Keep routes, requests, replay and polling.

## Project files

Keep Stage 5 `training.json` (CPU, no base) and limits or add exactly both fields.

```json
{"data":"synthetic","settings":{"seed":42},"device":"cuda","base_model":"Qwen3-8B-4bit"}
```

`device` is `cpu` or `cuda`. `base_model` is null for standalone training (required for CPU) or a case-sensitive name matching `[A-Za-z0-9][A-Za-z0-9._-]{0,63}` in full. Other forms give `invalid_training_config`. Change via Modify and merge.

CPU calls unchanged. CUDA adds keywords `device="cuda:0"` and `base_model=Path("/model")` or `None` to both `train(settings, data, report, weights)` and `score(settings, data, weights, eval_start)`. Seed CUDA. Put network and batches there. Report real losses after updates. Score there in inference mode.

Load local safetensors and tokenizer with `local_files_only=True`, `trust_remote_code=False`. Use stored quantization or 4-bit NF4. Use `device_map={"": device}`, never auto. Freeze the base. Call `model.train()` to activate gradient checkpointing. Pin adapter and quantization settings in code. Save only adapter tensors and fitted state in Stage 5 weights. Rebuild base and adapters for each score, load state on CPU with `weights_only=True` and apply before evaluation. Never merge or export the base.

## Local bases

Jason supplies immutable versions under `<data>/models/<name>/`. Keep referenced versions. No downloads, uploads or installs. Require `config.json`, at least one .safetensors and `released.txt` (public release YYYY-MM-DD through today). Allow only suffixes .safetensors, .json, .txt, .jinja, .md, .model, .tiktoken or exact LICENSE, .gitattributes. At most 64 files and 40 GiB total. Flat regular single-link files, plain ASCII basenames, no execute bits or symlinks anywhere. Open relative to verified directory descriptors.

Pin date, folder device/inode, listing and file stamps (device, inode, size, ns mtime and ctime) at Train acceptance. Serialize registration per name. On first use before execution hash all files including released.txt in name order with Stage 5 length framing and SHA-256 in a thread. Verify pins before and after hashing. Store one SQLite row per name with digest, date, folder identity and stamps. Pin digest to run. Check registration on reuse and pins around every phase, check, recovery and Final. Never replace pins or rehash unchanged inputs. Discard affected results on change.

For dated bases require `released < validation_start` during preparation, Automate preflight and training checks. Keep split details out of check inputs and errors.

## GPU safety

Keep Stage 5 isolation, FIFO, times and limits except GPU summed PSS 8 GiB and VRAM 14 GiB above prelaunch idle (context and caches included). Share Training.lock through cleanup with checks. Trusted launcher raises its own OOM score.

GPU only, bind read-only `<data>/gpu-venv` at /opt/venv, selected base at /model, required driver libraries and only /sys/module/nvidia and /sys/module/nvidia_uvm from sysfs. Device-bind only nvidia0, nvidiactl and nvidia-uvm under /dev before remounting it read-only. Set CUDA_VISIBLE_DEVICES=0, HF_HUB_OFFLINE=1, TRANSFORMERS_OFFLINE=1, HF_HOME=/tmp/hf, TOKENIZERS_PARALLELISM=false and USE_HUB_KERNELS=0. Keep caches in scratch.

Use a trusted per-job NVML helper process outside the hub. Require bounded readings of GPU 0 identity, used/free memory and compute PIDs before launch, every second and through cleanup. Foreign means a live compute PID never in this scope. Check devices and environment again, require no foreign client and ≥14 GiB free. Never fall back to CPU. Probe CUDA in a trusted sandbox only after abnormal exit.

Kill and reap the owned scope on every exit. Allow 20 s for all its GPU clients to disappear. Sweep train and check scopes before recovery. No idle-memory cleanup test or persistent block. Never reset the card or signal foreign clients.

## Errors and waiting

Reads, ready and On eligibility use the merged contract without probing. GPU Train and Final POST then check only registered or registrable local base, devices and gpu-venv Python (409 below). No hashing, split scan or contention check at POST.

- `model_missing` absent base or required files, `invalid_model` unsafe or unsuitable base including bad dates, `model_changed` mismatch with an existing pin.
- `gpu_unavailable` missing devices, environment, driver, lost GPU or failed CUDA probe.
- `gpu_busy` foreign client or insufficient free VRAM at dispatch. Stay `queued` without error, retry every 30 s. Automate waits likewise at the saved step. A foreign client during execution stops the job with this code.
- `sandbox_error` isolation, monitoring (including missed reading) or cleanup failure.
- `resource_limit` either sampled memory strictly over limit or uncaught CUDA OOM.

After acceptance failures give `failed` with safe {code,message} in `error` or `final.error`. Stop wins, then detected infrastructure faults, then Stage 5 precedence. Automate waits 30 s before retrying interrupted busy work without undo (new run ID for training).

## Automate and tests

Check before cycle calls. Add gpu_unavailable, model_missing, invalid_model, model_changed in that order after sandbox_error in setting.pauses. Hold for Resume even at baseline, minor retest or post-merge, without fixes or undo. Keep baseline_failed for project baseline failure.

Include device and base digest or null in current and saved comparison IDs. Rebaseline on change. Forbid automatic device or base name changes and pin the cycle base. Name device and base for each score told to models.

Test both calls and reload in CPU test-venv with lazy GPU imports and tiny substitutes. Then check real train on selected device and training partition only. Five minutes from gate release includes loading. Stop at first valid loss, publish nothing. Limits and monitor failures override loss.

Tell Stage 5 agents both contracts, versions in both venvs, bases, dates, quantization and limits. Require small batches, bounded sequences, model.train(), offline reload tests and audit of device use, updates, state and leakage.

## Runs and screen

Require device (cpu or cuda) and base_model (name or null) on summaries and snapshots and for current main at list root (both null if unavailable). Snapshots add model_id (64 lowercase SHA-256 hex digits), released (YYYY-MM-DD) and peak_vram_mib (highest sampled increase rounded up across training and validation only). Null until known or inapplicable. Old runs use CPU and nulls. Advance versions on visible changes.

Show device and base beside Train, active work and Past runs. Show digest, date, sampled peak and limits in details. Label adapter weights. In dated base details and Final confirmation warn that release cannot establish training provenance. Check prediction horizons and retain prior_finals and final-month warnings. Always allow eligible Stop.
