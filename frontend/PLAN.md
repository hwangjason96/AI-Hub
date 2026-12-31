# Stage 2 · Barrack projects

[Scope](../SPEC.md#build-order) · [Project API](API.md#stage-2--barrack-projects)

Done when the plus circle creates a Git repo and a unique circle that reopens the same project after a hub restart.

## Storage and recovery

Jason approved writes under `~/networks/`. Refuse symlinks at every step, including `~/networks` itself. Serialize creation and recovery.

1. Validate and handle retries first. Reject reserved names and existing directory entries ignoring case. Save the request and reserve its name and color in one pending SQLite row. Use a fixed palette first, then generate unused colors. Require at least 4.5:1 contrast with the white letter.
2. Exclusively create `~/networks/.staging/<project_id>/`. Initialize Git without a commit or global Git identity. Record `project_id` inside `.git`, verify the repo and atomically rename it to `~/networks/<name>/` with `RENAME_NOREPLACE` so nothing is overwritten.
3. In one transaction, create one build task and mark the project ready. If this fails, keep the pending row.

On failure before rename, delete the staging folder and pending row, freeing the name and color. On restart or identical retry, finish registration only if the final repo exists and matches the pending ID. Otherwise perform the same cleanup. Delete only the hub’s own unfinished folders inside `.staging/`. Never delete a finished repo.

## Barrack screen

Keep **+** first at top left, then circles sorted by name ignoring case, each with its full accessible name. Ask for name, goal, metric, direction and margin. Show errors with the form intact. Retry resends the original request. Open the new circle on success.

Show the goal, score settings and **Current task** with **Build · Not started**. Leave **Training results** and **Past runs** empty. Archive hides the circle and clears its selection. Switching modules preserves drafts and lets both project creation and running chats continue.

## Checks

Use a temporary directory for tests, never the real `~/networks/`. Cover validation, concurrent retries and conflicts, case collisions, symlinks, missing Git identity and module switches. Interrupt before and after rename. Verify cleanup or exactly one repo, task and circle. Restart and check distinct colors for matching initials, saved scores and hidden archives with files intact.
