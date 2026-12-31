# Stage 6 · Automate

[Scope](../SPEC.md#automate) · [Automate API](API.md#stage-6--automate)

Done when three hourly cycles run with the page closed, the loop resumes after a Pi restart and a simulated token limit, the 80% cap pauses it, a worse validation score undoes a merge and Off offers the analysis.

## 1. Put the clock on the Pi

Claude adds a coordinator beside the two workers. Save the owner, sessions, deadlines, usage and cycle decisions in SQLite. Save IDs before dispatch. Finish all sandbox sweeps and recovery before starting any worker.

Reserve one trainable, idle project. Wait for both queues and workers to clear before preflight. Start at most once an hour from the last actual start, even across Off and On. Skip missed hours.

## 2. Establish the score

Match today’s inputs, score definition and main Git tree to the latest accepted validation. If missing, spend this cycle training main without usage checks or model calls. Pause on failure. Allowlist inputs to history, instructions and reports. Keep Final manual and its data and results out of the loop.

## 3. Automate the existing workflow

Give GPT the goal, last result, outstanding bugs and surviving Gemini edits to review first. Ask for one change, risks and remedies. Give each required turn one complete instruction. Keep Stage 4 skips, fallback, votes, independent fallback audit and budgets.

Approve automatically. Test the candidate and require a first training loss within five minutes in isolation. Send only blockers to their owners for up to two fix rounds. Retest Gemini’s optional minor edit the same way. Drop a failed edit and carry the finding forward. Merge eligible work or discard.

Train the tagged merge. Keep changed inputs and scores within margin or better. Undo regressions and project failures in training or validation. Log why. Pause after three consecutive failures. Use a return task for undo and manual Return to version. Restore the earlier tree in a new tagged commit.

## 4. Respect limits and Off

Check all accounts before model work and after calls. Count Claude probes separately. Keep paid extras disabled. Pause the chain at a cap or limit, unknown usage, overage or sign-in. Release the task slot while paused. Resume at the saved step.

Off finishes the step, cancels unstarted work and leaves unfinished tasks for the user. Finish any merge, undo or running training. Keep the run without undo. Save elapsed time and offer one GPT report.

## 5. Show and verify

GPT wires the top-right button, state, usage, cycles, versions and analysis into Barrack. Follow new tasks and runs. Keep Stop reachable on phones.

Use fake time, CLIs and quotas, temporary repos and tiny CPU jobs. Cover queues, restart at dispatch and Git moves, replay, Off in every phase, rollover, both score directions, exact margins, failed checks, minor edits and repeated failures. Check final-data sentinels against prompts, history and reports.

Claude shows Pi usage readings, a real tagged cycle, restart, report, call counts and test results. Demonstrate limits and undo deterministically. Gemini audits before Jason reviews. GPU training stays in Stage 7.
