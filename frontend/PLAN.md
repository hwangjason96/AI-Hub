# Stage 2 · Barrack projects

[Scope](../SPEC.md#build-order) · [Project API](API.md#stage-2--barrack-projects)

Done when the plus circle creates a Git repo and a unique circle that reopens the same project after a hub restart.

## Storage and recovery

Jason approved repo writes under `~/networks/`, outside AI-Hub. Never follow symlinks or delete a repo. Serialize creation and recovery.

1. Validate the form and reject occupied paths. Save the request and reserve the name and circle together in SQLite as a hidden pending project.
2. Initialize Git in a private staging directory under `~/networks/`. Record the project ID inside `.git`, verify the repo and rename it to `~/networks/<name>/` without replacing anything.
3. Save one build task and mark the project ready in one transaction. After a failure, show the error and keep the form. On restart or identical retry, resume staging or finish registration if the renamed repo matches the pending ID.

## Barrack screen

Keep **+** first in the top-left row. Ask for the name, goal, metric, whether higher or lower is better, and a margin for random variation. Open the new circle on success. Give each circle the full name as its accessible label.

Show the goal, score settings and **Current task** with **Build · Not started**. Leave **Training results** and **Past runs** empty. Archive hides the circle and clears its selection. Preserve chat and drafts across module switches.

## Checks

Create two projects with the same initial. Verify distinct colors and unchanged circles, scores and tasks after restart. Archive one and check its files remain and its circle stays hidden after restart. Test invalid scores, unsafe names, concurrent duplicates, occupied paths and interruptions before and after rename. Verify one repo, task and circle on recovery.
