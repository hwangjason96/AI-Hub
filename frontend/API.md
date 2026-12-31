# Stage 1 · LLM Chat API

Proposed contract for the [Stage 1 plan](PLAN.md). The browser and Python service share one private origin. The browser talks only to the hub. CLI sessions, invocation details and credentials stay server-side.

| Method and path | Success | Purpose |
| --- | --- | --- |
| `POST /api/turns` | `202` new or `200` replay | Submit one prompt to all three models and receive a receipt. |
| `GET /api/chats` | `200` | List Recents, newest activity first. |
| `GET /api/chats/{chat_id}` | `200` | Restore all three panels or check on pending answers. |

Use UTF-8 JSON with `Content-Type: application/json` and `Cache-Control: no-store` on responses. POST accepts JSON only. IDs are lowercase UUID strings. Times are UTC RFC 3339 strings ending in `Z`. All documented fields are required unless marked optional. A nullable field is present even when its value is `null`.

## Sending a prompt

`POST /api/turns` accepts these fields only. The browser creates one fresh UUID per intentional send and retains that ID and the exact request until the outcome is known.

| Field | Meaning |
| --- | --- |
| `turn_id` | Client-generated ID, unique across all chats. Also identifies retries. |
| `chat_id` | `null` for the first prompt, otherwise the chat ID returned by the server. |
| `prompt` | String containing at least one non-whitespace character. Preserve the original text and line breaks. |

Example first send

```json
{
  "turn_id": "9e829503-22e3-4d2a-a0ae-11a634a4ab99",
  "chat_id": null,
  "prompt": "Remember the word cedar."
}
```

Example receipt

```json
{
  "chat_id": "890ef351-6211-40e3-a7ec-24f639c996db",
  "turn_id": "9e829503-22e3-4d2a-a0ae-11a634a4ab99"
}
```

- **First acceptance (`202`).** In one transaction, create the chat if needed, append the turn, initialize all three results to pending and update Recents. Return the receipt after commit without waiting for answers. Only this acceptance can trigger calls, at most one each to Claude, GPT and Gemini.
- **Replay (`200`).** Check the turn ID before checking whether the chat is busy. The same original `chat_id` (including `null`) and identical prompt return the original receipt even after completion. A changed request with the same ID returns `409 turn_id_conflict`. Concurrent duplicates follow the same rules.
- **Follow-up.** Use the receipt’s `chat_id` and a new `turn_id`. While any result in that chat is pending, reject a new turn with `409 chat_busy`. Other chats are independent. A failed result counts as finished.
- **Uncertain delivery.** On a timeout, lost reply or server error, resend the unchanged request to recover the receipt. Never generate a replacement ID for a retry. A successful receipt always permits an immediate read of the saved turn.

## Recents

`GET /api/chats` returns an object with a `chats` array of summaries, empty for a new installation. Include all chats, including those still awaiting answers. Order by most recently accepted prompt first, breaking ties by ascending chat ID. Reading a chat or receiving an answer leaves its position unchanged.

| Summary field | Meaning |
| --- | --- |
| `chat_id` | Server-assigned ID, stable across restarts. |
| `title` | First 60 characters of the first prompt after trimming and collapsing whitespace to single spaces. |
| `updated_at` | Acceptance time of the latest turn. |

## Restoring and polling a chat

`GET /api/chats/{chat_id}` returns the summary fields at the top level plus `turns`, an array in acceptance order, oldest first. Each turn contains `turn_id`, the original `prompt`, its acceptance time `created_at` and a `results` object with exactly three keys (`claude`, `gpt`, `gemini`). Panel order is independent of JSON property order.

Example snapshot with one answer, one call in progress and one failure

```json
{
  "chat_id": "890ef351-6211-40e3-a7ec-24f639c996db",
  "title": "Remember the word cedar.",
  "updated_at": "2026-12-30T15:04:05Z",
  "turns": [
    {
      "turn_id": "9e829503-22e3-4d2a-a0ae-11a634a4ab99",
      "prompt": "Remember the word cedar.",
      "created_at": "2026-12-30T15:04:05Z",
      "results": {
        "claude": { "status": "answered", "text": "I’ll remember cedar." },
        "gpt": { "status": "pending" },
        "gemini": {
          "status": "failed",
          "code": "limit_reached",
          "message": "Gemini has reached its usage limit.",
          "reset_at": "2026-12-30T17:00:00Z"
        }
      }
    }
  ]
}
```

| Result status | Fields besides `status` | Meaning |
| --- | --- | --- |
| `pending` | None | Queued or running. |
| `answered` | `text` | Complete, nonempty plain text, including any source links returned by Gemini. |
| `failed` | `code`, `message`, `reset_at` | Safe display text and a reason. Reset time is nullable. |

Each result moves independently from `pending` to one immutable final state. Save it immediately. A turn is finished when no result is pending. Read the selected chat on open, return and send acknowledgment, then roughly once a second while pending. Keep at most one poll in flight for the selection. Reads never start or cancel work.

| Failure code | Panel behavior |
| --- | --- |
| `sign_in_required` | Ask Jason to sign in again using that provider’s CLI. |
| `limit_reached` | Show the limit and the reset time when known. |
| `timeout` | Indicate that this model took too long. |
| `interrupted` | Explain that the service restarted before this result was saved. |
| `model_error` | Show a short explanation for other failures, including an unavailable adapter. |

Use `reset_at: null` except for a known limit reset. A provider failure belongs in the saved result. The chat read still returns `200`, even if all three providers failed.

## HTTP errors

All API errors use the same JSON envelope, for example `{"error":{"code":"chat_busy","message":"Wait for this chat’s current answers to finish."}}`. Messages are safe plain text. Exclude raw CLI output, stack traces, local paths and account details. Clients branch on `code`.

| HTTP | Code | Meaning |
| --- | --- | --- |
| `400` | `invalid_request` | Malformed JSON, missing or unexpected fields, invalid ID or blank prompt. |
| `403` | `forbidden` | Request rejected by the hub’s access or origin checks. |
| `404` | `chat_not_found` | A valid chat ID on a read or follow-up does not exist. |
| `409` | `chat_busy` | Refresh that chat and keep the unsent draft. |
| `409` | `turn_id_conflict` | The turn ID already identifies a different submission. Stop and reconcile with saved history. |
| `415` | `unsupported_media_type` | POST requires `Content-Type: application/json`. |
| `500` | `internal_error` | Hub failure. Preserve the current view and recover uncertain delivery as described above. |
