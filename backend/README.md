# AI-Hub back end

Python service for LLM Chat and the Training Barrack. The contract is [`frontend/API.md`](../frontend/API.md).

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
| `AI_HUB_TEST_VENV` | Python environment for project tests, `test-venv` in the data folder by default. |
| `AI_HUB_GPU_VENV` | The same for training on the graphics card, `gpu-venv` by default. |
| `AI_HUB_DATA` | Data folder. For tests only. |
| `AI_HUB_NETWORKS` | Folder for the project repos, `~/networks` by default. For tests only. |

## Test

```sh
cd backend && .venv/bin/python -m unittest
```

The test modules are independent, so they can also run side by side, for example
`.venv/bin/python -m unittest tests.test_workflow.RestartTest`.

The tests use a fake CLI inside the real sandbox, so they cost no tokens. Projects are created in a temporary home, never in `~/networks`.

## How it works

| File | Job |
| --- | --- |
| `app.py` | HTTP: access rules, validation, error order, static files |
| `store.py` | SQLite |
| `runner.py` | Runs the three calls, retry, timeout, saved sessions, restart recovery |
| `projects.py` | Creates a project, finishes or undoes an interrupted one, picks colors |
| `repos.py` | Git repos and every file operation under `~/networks` |
| `tasks.py` | Barrack tasks in SQLite, and which decisions each state allows |
| `workflow.py` | The Barrack worker: one step per turn, pauses, decisions, recovery |
| `agents.py` | Instructions for each Barrack step, and strict checks of every reply |
| `gitwork.py` | Every Git operation on a project during a task |
| `training.py` | The training worker and its requests: queue, phases, stop, recovery |
| `runs.py` | Training runs, loss points and sampling in SQLite |
| `datasets.py` | Checks, splits and freezes a project's CSV files, and previews training rows |
| `trainbox.py`, `run_training.py` | Runs `train()` and `score()` in a sandbox and takes out the loss and weights |
| `gpu.py`, `gpu_watch.py`, `gpu_probe.py` | The graphics card: free or not, readings during a job, a test after a failure |
| `models.py` | Base models: checks, fixed versions |
| `automate.py` | Automate: the hourly coordinator, comparison, undo, pauses, Off and the report |
| `cycles.py` | Automate's setting, sessions and cycles in SQLite |
| `usage.py` | What the three services say about their limits, in one form |
| `testbox.py`, `run_tests.py` | Runs a project's tests in a sandbox. Project code waits at a gate until the limits are seen to work |
| `providers.py` | Each CLI's flags, output format and error wording |
| `sandbox.py` | The bubblewrap command line |

**Sandbox.** Every CLI call, including codex's model list and usage checks, runs in the
system's `/usr/bin/bwrap` (`sudo apt install bubblewrap`) with a read-only system, an empty
read-only working folder and a private home. The network stays open because the CLIs need it.

**Logins.** Each chat has its own `~/.claude`, `~/.codex` and `~/.gemini`, so nothing is shared
between chats or left in the real folders. The real Claude and codex folders are mounted
separately with everything but the login masked, because a refreshed login must replace the
real file. Claude finds its login through `CLAUDE_SECURESTORAGE_CONFIG_DIR`, codex through a
link. Swapping these methods would lose refreshed logins. The Gemini login is read-only.

**Tools.** Each CLI is also stripped of its tools. Claude gets `--tools ""`, and a deny rule
that stops `@file` in a prompt from attaching a file. GPT gets a copy of codex's model list
with the tool entries removed (`codex-models.json`, refreshed daily). Gemini runs as a custom
agent whose only tool is `search_web`; without it, agy runs shell commands unasked.

**Sessions.** Each call works on a copy of the chat's last good session. The copy replaces the
original only when the answer is saved, in the same transaction. A failed, retried or
interrupted call therefore leaves nothing behind, and its prompt is sent with the next one.

**Retry.** A connection or server error (such as 404, 500 or 503) within 15 seconds is retried
once. Rate limits, timeouts, sign-in problems, full contexts and empty answers are not.

**Projects.** Creation runs one at a time: a pending row reserves the name and color, the repo is
built in `~/networks/.staging/<project_id>`, renamed into place, then registered. After a failure,
a retry or a restart the hub looks at the disk. A finished repo carrying the right ID in
`.git/ai-hub-project-id` is registered, anything else in that staging folder is deleted. If it
can't tell, for example because a folder became a symlink, it changes nothing, logs an error and
keeps the name reserved until the next retry or restart.

**Tasks.** One worker takes the oldest queued task and holds the slot until it ends. Models get one
complete instruction with the source in it and no files or tools, except web search for Gemini's
critique. Writers reply with whole files as JSON. The hub checks every path against the layer rule
and builds the commit itself, so nothing is written to a checkout before a merge.

**Git moves** are saved as a journal in SQLite first, then made with the expected old value. After a
restart the hub looks where each ref is and finishes. If anything in the repo was changed by hand
during a task, the task stops and your files stay as they are. A failed task keeps its
`task/<id>` branch. Remove one with `git branch -D`.

**Project tests** run in bubblewrap without network, logins, GPU or your files. systemd limits them
to 64 processes. This Pi's kernel has memory control switched off, so the hub adds up memory every
second and stops a job above 2 GiB. A short spike can pass that.

**Fallback.** A writing step freezes its instruction, then tries its owner, the other writer and
Gemini until one edit is accepted. A failed edit never moved a ref, so the next model starts from
the same clean commit. Only what a model did or returned moves on: limits and sign-ins pause, and
trouble with the repo, the sandbox or the hub stops the task. When a call fails before any work,
the hub runs an empty sandbox to tell a broken CLI from a broken sandbox. Once Gemini has written a
commit, Claude does that task's audits.

**Layer crossing.** A writer may add a reason and files of the other layer. The hub checks the
whole edit, then asks the other two models. Two yes votes allow that saved edit and nothing else.
The instruction, the ballot and an unhandled reply are kept in the `payloads` table until the step
ends, so a restart repeats no answered call.

**Training** has a worker of its own beside the Barrack, one job at a time. A run pins the merged
commit, its settings and a frozen copy of the data. Each phase (prepare, train, validate, final score)
exports the commit again, starts a new sandbox and saves its result, so a restart repeats only the
phase that was cut off. Loss points arrive on one pipe and the final weights on another. They are
hashed, then renamed into `weights/<run_id>`, and the hub never loads them. A CPU weight of 10 lets
the hub and tests go first. Limits are 90 minutes to train, 15 to score, 6 GiB, 64 threads.

**Training data.** Put CSV files in `~/.local/share/ai-hub/datasets/<project_id>/`. The hub creates
that folder but never downloads anything. To see which ID belongs to which project:

```sh
grep -H . ~/networks/*/.git/ai-hub-project-id
```

- Plain files such as `SPY.csv`, UTF-8, with a header whose first column is `date` (`YYYY-MM-DD`).
  Nothing else may be in the folder. At most 64 MiB each and 2 GiB together.
- The latest calendar month with at least 10 different dates is the final month, the month before
  it is for validation, and everything earlier is for training. Later rows are ignored.
- The hub writes a separate file per part and mounts only what a phase may read. Models see at most
  the first two training rows of each file. It cannot see whether a column already contains
  knowledge of the future, so leave such columns out.
- **Train** always validates. The final month is used only when you ask for it.

**Graphics card.** A project asks for it in its `training.json` with `"device":"cuda"`. Such a run uses
`~/.local/share/ai-hub/gpu-venv` instead of `test-venv`. Only it sees the card: three device files and
two read-only driver folders, without which CUDA finds nothing. Set the environment up once:

```sh
cd ~/.local/share/ai-hub && python3 -m venv gpu-venv
gpu-venv/bin/pip install torch==2.14.1 --index-url https://download.pytorch.org/whl/cu130
gpu-venv/bin/pip install numpy transformers peft accelerate bitsandbytes safetensors
```

- One job at a time, at most 14 GiB of video memory and 8 GiB of memory. A helper process outside the
  sandbox reads the card every second. Without readings the job is stopped.
- If another program uses the card, a run waits in the queue and looks again every 30 seconds. If one
  appears during a run, that run stops. The hub never touches the other program.
- After a failure a tiny calculation tells whether the card or the project is to blame.

**Base models** to fine-tune go in `~/.local/share/ai-hub/models/<name>/`: `config.json`, `.safetensors`
files, tokenizer files and a `released.txt` with the public release date (`YYYY-MM-DD`). No code, links or
executable files. The first run reads everything once to fix the version, and from then on the folder must
not change. Give a new version a new name. A base must be older than the month a run validates on. That
date is all the hub can check, not what the base has read.

**Automate** runs nothing itself. Every hour its coordinator adds an ordinary task and, after the merge,
an ordinary run, and follows them by the IDs it saved first. After a restart it finds them again. A
cycle without a comparable score only trains the current version. Scores are comparable if the score
definition, the content of `main` at the start and a hash of the training and validation rows match.

**Undo** and **Return to version** are tasks of type `return`: a new commit with the earlier content,
moved through the same journal and tag as a merge. They need no model, so they do not wait for a task
that holds the slot for your decision.

**Training check.** Automate also starts training before a merge and stops it at the first loss. Code
that cannot train therefore goes to the audit and the fix rounds, not to `main`.

**Weekly cap.** GPT and Gemini report their usage for free, Claude only with a call. Every Claude
call is read for it. If the last reading is over five minutes old, one tiny call to a small model
asks, unless the reading already forbids work: above the cap, at a limit, or after paid use, which
only **Resume** clears. A paused task gives up its slot. Once a change is merged, its training,
score and undo go on during a pause, because they use no tokens and `main` should not hold an
unscored version for days.

**What Automate tells the models** is built from a list of allowed fields. Nothing of the final month,
no data ID and no message with a file name is on it.
