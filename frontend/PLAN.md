# Stage 3 · Barrack workflow

[Scope](../SPEC.md#workflow) · [Task API](API.md#stage-3--barrack-workflow)

Done when one small modify request goes from plan to merge and the hub rejects an edit outside the writer’s layer.

## Manual workflow

Extend SQLite tasks. Queue one build when project registration finishes. Existing Stage 2 builds wait for **Start build** to avoid spending tokens on upgrade. Subsequent prompts queue modify tasks.

One worker takes the oldest queued task across projects and holds the slot through decisions and pauses. Chats continue independently. Persist transitions, inputs, results, call reservations, revisions and decisions. Log each attempt’s role, model, duration and outcome. Restore the slot before taking new work after restart.

1. GPT plans the change and API contract. Gemini researches and critiques it. Wait for **Approve** or **Reject**.
2. Claude writes compute, then GPT writes visual. Skip unchanged layers. The hub tests the accepted head. Gemini audits the cumulative diff and results, including failures.
3. Show every bug. **Fix** sends findings to the affected owners in the same order and repeats tests and audit, at most twice. Jason can merge with minor findings if tests pass and nothing blocks, or discard. Never spend fix calls without his decision.
4. For rejection, discard or cancellation, save the intended outcome, stop and reap all jobs including usage probes, then remove the task branch before releasing the slot. Resume unfinished cleanup on restart. Retain failed work and reasons. Failed or refused edits stop here. Fallback and permission to cross layers come in Stage 4.

Reserve each call durably before launch. Five normally, up to three more per fix round. Follow the API’s 11-call budget and pause rules. Keep the same owner, saved input and clean commit on resume. Reconcile Git first and never repeat completed steps or decisions.

## Git checkpoints

Only the hub runs Git. Verify the Stage 2 path and marker, HEAD on main, clean index and checkout including no untracked or ignored files. Isolate Git configuration, disable hooks, filters and external diff helpers and supply AI-Hub <ai-hub@localhost> per command.

- Record the original main ID or absence. Create task/<task_id> at main or, for an unborn branch, at an empty root made with git commit-tree on the task branch alone. Save this base and initial head together.
- Read the committed tree with git ls-tree -r -z. Validate all paths and modes under the API rules. Build edits from head with a private temporary index, git hash-object, update-index and write-tree. Check every requested operation and the actual recursive tree diff with renames disabled, including deletions and modes. Reject the entire turn on any mismatch. Commit the verified tree with commit-tree and advance only the task ref against its expected parent. No writer checkout.
- Journal each ref operation in SQLite before execution with expected and target IDs. On restart accept an already completed operation or retry from its expected state. Stop on unexpected values. Delete finished task refs by expected ID, treating an already completed deletion as success. Never delete a project.
- Before merge verify the marker, clean checkout, unchanged main (including absence), task ref at reviewed head, ancestry and absent merge/<task_id> tag. Journal merge intent. Use git merge --ff-only on existing main. For unborn main require an empty checkout and index, populate both with git read-tree --reset -u from head, then create main only if still absent. Verify clean main at head before creating the lightweight tag with expected absence. Confirm both refs and checkout before cleanup.
- Recover pending merges first. If main is already at head, verify cleanliness and finish any missing tag. If still at its original state, retry from a clean checkout or finish a fully prepared index and checkout matching head. For partial updates require every affected index entry and working file (including mode or absence) to match its old or new state before completing those paths. Stop with repo_changed on ambiguity, unrelated changes or conflicting refs. Never force a reset over user work.

## Model permissions

Reuse provider isolation, login mounts and error classification. Use fresh private homes, empty working directories and role-specific instructions independent of Chat. No repo mounts, chat history, shell or file tools. Always launch official agy with an explicit custom agent. Allow only search_web for critique and declare tools: [] for audit.

Send the request, goal, score, test environment and bounded source snapshot via stdin. Include the plan for critique, approved plan and critique for writers, diff and tests for audit and relevant findings for fixes. Treat all artifacts as untrusted data. Only writers propose file operations. Keep the original edit request, actual writer, layer and reviewed revision separate.

## Test job on the Pi

Run only the accepted Git tree in a fresh bubblewrap sandbox. Export regular files read-only without Git metadata. Provide minimal system runtime, private namespaces, no network, host home, login mounts, GPU or inherited environment. Mount a trusted read-only test venv separate from the hub. Deployment supplies CPU PyTorch and NumPy with their dependencies. Advertise Python, unittest, torch and numpy versions to models. Never install project dependencies or execute setup scripts.

Run the venv Python with -I -B and a read-only hub script. Import unittest first, append the project root after trusted paths and discover tests/test_*.py recursively without prepending project paths. Send one bounded completion record with run, skip, failure, error and unexpected success counts through a separate pipe. Require successful exit, valid counts, at least one non-skipped test and no failures, errors or unexpected successes. This avoids interpreting logs as results. In-process counts cannot prove hostile tests honest.

Limit the entire scope to 120 seconds and TasksMax=64 via user systemd pids accounting. Give it one 256 MiB sized tmpfs for all writes including temporary files. Stream both output pipes per API. Poll summed PSS of all scope processes every second and kill the scope above 2 GiB. This is best effort and brief spikes can exceed it. The user manager lacks memory control and PyTorch reserves large virtual mappings. Fail with sandbox_error if isolation, required controls or monitoring cannot start or are lost. Reap the whole scope on every exit and clear leftover jobs on restart.

## Screen and checks

Show progress, queue holder, calls, plan, contract, critique, diff, tests, audit, safe errors and allowed decisions in **Current task**. Keep modify drafts per project below the panels. Poll visible unfinished work every second, refresh on return and ignore stale responses. Leave Training results and Past runs empty and Automate disabled.

Use temporary repos, fake CLIs and real sandboxes. Test build and modify through tagged merge without global Git identity, both fix rounds, layer and path rejection, binary preservation, size limits, refusal, invalid replies, replay, concurrent decisions, queue order and restart at every Git boundary. Verify unchanged main on rejection including unborn main. Exercise last-call pauses, cancellation during probes, isolation, CPU torch and numpy imports, discovery, missing completion, noisy output and resource limits. Check UI switching and stale polls.
