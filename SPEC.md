# AI-Hub Spec v1

Dec 30, 2026 · Jason

## Overview

AI-Hub is a private web app on `homelabglobal` that puts Claude, GPT and Gemini behind one interface. It uses each company’s command-line tool and subscription login, with no API keys.

| Module | What you do | What the models do |
| --- | --- | --- |
| **LLM Chat** | Send one prompt | Answer separately, side by side |
| **Training Barrack** | Say “build x” or “modify y on z” for a neural network project | Plan, write, test and audit the code together |

The hub itself is ordinary software, written in Python. It decides which model runs, what it may touch and when it stops.

## Layout

Two square buttons stay at the bottom of every screen and switch between the modules. The active one is highlighted, and switching never stops work that is running.

**LLM Chat screen:** left sidebar with "New chat" and Recents. Main area has three equal panels (Claude, GPT, Gemini), then the prompt box, then the reminder text. The two module buttons are centered along the bottom.

**Training Barrack screen:** the plus circle and project circles are at the top left, and the Automate button is at the top right. Below are two panels, Current task and Training results, then the prompt box. The two module buttons are centered along the bottom.

On a phone, the three answers stack vertically and Recents opens from a menu button.

## LLM Chat

One prompt goes to all three models at once, and each answer appears in its own panel as soon as it is ready.

- **Isolation:** each model sees your prompts and its own earlier answers, never another model’s.
- **Follow-ups:** a chat keeps one session per model, so all three remember the conversation.
- **Reminder text:** “AI can make mistakes. The models can’t see each other’s answers.” It stays under the prompt box.
- **Recents:** past chats are listed in the left sidebar, newest first. Opening one restores all three panels.
- **Failures:** if one model errors, hits its limit or needs a new sign-in, only its panel says so. The other two still answer.
- **Permissions:** models only answer questions here. They can’t change files or reach personal files or apps. Only Gemini searches the web, so look to its panel for current facts and sources.

## Training Barrack

Each neural network is its own project with its own Git repo, reached through a row of small circles at the top. There is no Recents list here.

- **Plus circle:** always first. It asks for a name, a goal and how to score the network, then starts a “build” task.
- **Project circles:** each shows a letter and a color. No two projects share the same pair.
- **Opening a circle:** shows that network’s current task, training results and past runs. Requests typed there are “modify” tasks for that network.
- **Archive:** hides a network’s circle and keeps its files. The hub never deletes a finished repo.

### Workflow

1. You: build or modify
2. GPT: plan + API contract
3. Gemini: research + critique
4. You: approve the plan
5. Claude: compute layer
6. GPT: visual layer
7. Hub: runs the tests
8. Gemini: audits diff + results. Bugs go back to that layer's owner, 2 rounds at most.
9. You: review and merge

Every step is sequential, so only one agent can write at a time.

### Automate

The Automate button runs the workflow without you. Press it once and it stays on; press it again and it stays off. It applies to the network that is open, and only one network can be automated at a time.

One cycle starts every hour and repeats until Automate is turned off:

1. GPT: plans the next change
2. Gemini: research + critique
3. Claude: compute layer
4. GPT: visual layer
5. Hub: runs the tests
6. Gemini: audits diff + results
7. Hub: merges or discards
8. Hub: trains, logs results, then back to step 1

- **No approvals:** while it is on, the hub never asks you to approve a plan or review a merge.
- **Hourly cycles:** a new cycle starts every hour. If one runs longer, the next starts when it finishes, so cycles never overlap.
- **Next change:** GPT plans it from the network’s goal and the last cycle’s results.
- **Automatic merge:** the hub merges if the tests pass and Gemini’s audit finds no blocking bug. If two fix rounds can’t clear a blocking bug, it discards the change and logs why.
- **Undo:** if the next training run scores worse, the hub undoes the merge. Each network has its own score, with a small margin for random variation. Every merge is tagged, so you can also return to any earlier version.
- **Pauses:** if tokens run out, the hub waits for the reset and resumes. If a login expires, it waits for you to sign in. The button stays on.

When you turn Automate off, the hub finishes the current step and stops. Unmerged work waits for your review. The hub then asks:

> Automation ran for x hours and y minutes. Do you want an analysis of the workflow?

If you say yes, GPT writes a report from the hub’s logs. It covers the cycles run, changes merged or discarded, training results, edits passed between models, errors, and model calls used. The logs are kept either way.

### Saving tokens

With Automate on, each agent gets one large, complete instruction per cycle instead of many small prompts. GPT’s plan covers the whole cycle and lists the problems likely to come up, with what to do about each. If the plan has no visual change, GPT’s coding step is skipped.

| Bug | Examples | What happens |
| --- | --- | --- |
| **Blocking** | Tests fail, the code won’t run, training can’t start | The hub prompts that layer’s owner to fix it now, for 2 rounds at most |
| **Minor** | Anything that doesn’t stop the network from running correctly | Gemini includes a fix in its audit, the hub applies it and reruns the tests |
| **Minor, not fixed by Gemini** | No fix offered, or its fix fails the tests | It is logged, and the next cycle’s plan starts with it |

With Automate off, the hub asks you what to do about any bug instead.

### Weekly cap

Automate stops using a model once 80% of that account’s weekly limit is used. The last 20% is left for you.

- **What counts:** all use of the account, including your own chats, because the services report one total.
- **When it is checked:** before each cycle and after every model call. At 80%, the hub finishes the current step and pauses, so usage can end slightly above the cap.
- **Whole chain:** one model at its cap pauses the loop until that model’s weekly reset.
- **Automate only:** LLM Chat and tasks you start yourself still work above 80%.
- **Unknown usage:** if a service doesn’t report its weekly percentage, the hub doesn’t start a cycle and tells you why.

### When tokens run out

The hub waits and picks up where it stopped. It doesn’t hand the work to another model, because running out of tokens isn’t a failed edit.

1. The hub saves the current step and pauses the whole chain.
2. If the service gives a reset time, the hub waits until then.
3. If there is no reset time, it checks every 30 minutes.
4. Once tokens are back, it restarts the interrupted step from the last clean commit. Missed hourly cycles are not made up.

| Service | Your plan | How the hub checks |
| --- | --- | --- |
| Claude | Pro | Reads the [usage event](https://github.com/rathor21/dogleg-data/issues/41) that `claude -p` sends with each run in `stream-json` mode |
| GPT | Plus | Asks `codex app-server` for [usage and reset times](https://github.com/openai/codex/discussions/56932), without using a model call |
| Gemini | Pro | Runs [`agy usage --json`](https://agy-powerline.com/guides/antigravity-quota/) |

The same checks supply the weekly percentage for the cap and the 5-hour limit, which can also pause the loop. Paid extra credits stay turned off on all three accounts, so running out never leads to a charge.

With Automate off, the hub shows the reset time and asks whether to wait.

### Roles

| Agent | Owns | Write access |
| --- | --- | --- |
| **Claude** | Compute layer: model code, data pipeline, training, back end | Everything except `frontend/` |
| **GPT** | Planning and the visual layer: UI, UX, training charts | `frontend/` only |
| **Gemini** | Search, critique and audit | None |

### Rules

1. **Layers stay separate.** After each turn, the hub checks which files changed and rejects edits outside that agent’s layer.
2. **Crossing layers takes all three.** An agent proposes the change with a reason, and the other two must agree. The hub then allows that one edit and logs why.
3. **Tests decide correctness.** Agreement between models only grants permission. The hub runs the tests itself and trusts the results.
4. **Failed or refused edits move on automatically.** The hub resets to the last clean commit and sends the same request, unchanged, to the next model. Claude and GPT cover for each other first, and Gemini goes last. Running out of tokens doesn’t count as a failure.
5. **Gemini’s fallback edits are text only.** The hub applies them, and Claude or GPT reviews them, so Gemini never audits its own work. With Automate on, that review is part of the next cycle.
6. **If all three fail, the task stops** and shows you each model’s reason. With Automate on, the hub logs the reasons and moves on to the next cycle.

### Training runs

The hub runs training as a background job, so no model sits waiting and using up plan limits. Each run saves its settings, code version, metrics and final weights. You can stop a run at any time.

## System

The models run in the cloud, while the hub, code, tests and training stay on the homelab.

Your browser connects over Tailscale to the AI-Hub server on `homelabglobal` (Raspberry Pi 5). The server holds the job queue, write lock, limits and web page. It uses:

- Three CLIs (`claude`, `codex`, `agy`), which call the models in each company's cloud
- SQLite for chats, tasks and logs
- Git repos, one per network
- A sandbox for tests and training

### Always on

The hub runs as a background service on the Pi, separate from the page you see.

- **Automate on:** cycles continue after you close the page or shut down your computer.
- **Automate off:** a task already running continues to its next approval, then waits for you. No new cycles start.
- **After a Pi restart:** the hub starts by itself, restores the Automate setting and restarts any interrupted step from the last clean commit.

The Pi still needs power and an internet connection to run cycles.

### Security

- The page is reachable only over Tailscale, and only you use it.
- Generated code, tests and training run in a sandbox that can’t see the NAS photos or the saved CLI logins.
- API keys stay off the machine, so usage can’t be billed to one by accident.
- Gemini runs only through the official, unmodified `agy` tool, as [Google’s terms](https://antigravity.google/terms/) require.

### Limits

| Limit | Value |
| --- | --- |
| Model calls per chat prompt | 3, plus one retry per model for a quick temporary error |
| Model calls per Barrack task | About 5, up to 11 with both fix rounds |
| Extra calls per failed or refused edit | Up to 2 |
| Extra calls per request to cross layers | 2 |
| Barrack tasks running at once | 1 |
| Automate cycles | 1 per hour at most |
| Model calls per day with Automate on | 96 to 264 for 24 full cycles, less when a cap or limit pauses the loop |
| Weekly usage per model with Automate on | 80% of that account’s weekly limit |

All calls count against your plans, so the hub stops a task that reaches its limit and saves the work so far.

## Build order

LLM Chat comes first because it is smaller and proves the parts both modules share.

1. **Shell and LLM Chat.** Done when one prompt returns three answers, a follow-up remembers the first question, and the chat reopens from Recents.
2. **Barrack projects.** Done when the plus circle creates a repo and a unique circle that survives a restart.
3. **Barrack workflow.** Done when one small “modify” request goes from plan to merge, and an edit outside an agent’s layer is rejected.
4. **Fallback and layer crossing.** Done when a simulated refusal moves to the next model from a clean commit.
5. **Training runs.** Done when a tiny network trains on the CPU and its loss curve appears in the project.
6. **Automate.** Done when three hourly cycles run with the page closed, the loop resumes after a Pi restart and a simulated token limit, the 80% cap pauses it, a worse score undoes a merge, and turning it off offers the analysis.
7. **GPU training.** Starts once `nvidia-smi` and a small PyTorch test work with the RTX 5060 Ti.

## Decisions

| Topic | Decision |
| --- | --- |
| Barrack scope | Neural networks only in v1. Other software may come later. |
| Usage cap | 80% of each account’s weekly limit, for Automate only. |
| Worse training score | Undo the merge. The score is defined per network. |
| Web search in LLM Chat | Gemini only |
| Hub language | Python |
| First network | To be chosen later |
