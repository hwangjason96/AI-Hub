# Stage 4 · Fallback and layer crossing

[Scope](../SPEC.md#rules) · [Task API](API.md#stage-4--fallback-and-layer-crossing)

Done when a simulated refusal sends the unchanged edit request to the next model from the last clean commit.

## Fallback

Extend the Stage 3 worker, task document, attempt history and Git journal. Keep one worker slot, manual decisions, two fix rounds and the existing merge checks.

| Writing step | First | Second | Last |
| --- | --- | --- | --- |
| Compute | Claude | GPT | Gemini |
| Visual | GPT | Claude | Gemini |

Each requested layer in each round starts with its owner. Save the complete instruction and clean head before calling it. Give every replacement the same instruction byte for byte, including source, plan, critique and any fix inputs. Keep the layer independent of the model.

- Move on for a model’s refusal, invalid output, layer violation, unsafe proposed paths, timeout, model error or a model or proposed edit exceeding context limits.
- Pause on usage limits or sign-in. Stop on repo changes, Git, sandbox or hub errors, exhausted calls or an input too large to prepare. A broken model CLI, catalogue or login file affects that model. Failure of the shared sandbox stops the task. Planning, critique, votes and audit have no replacement models. Failed tests still go to audit.
- Reject the whole failed edit. Verify the saved head, task ref, original main, marker and clean checkout before another attempt. No checkout reset is needed because the hub already builds commits privately. Never overwrite changes made by hand.
- Record each failure against the actual writer. After three failures stop with all three reasons and retain accepted work.

Gemini returns the same text file operations as the other writers, with no tools. The hub applies them. Once Gemini has contributed a commit, Claude replaces Gemini for every remaining audit of the cumulative diff and tests. Use the ordinary audit format and call allowance. Fixes still go to the affected layer’s owner.

## Crossing layers

Allow one crossing request per layer per round, shared by all its writers. A writer includes a reason with its proposed files. Derive the exact outside paths from the operations. Require each outside operation to change its path. Validate the whole proposal and size the complete vote instruction before spending the crossing or granting calls. Include the critique and any fix inputs. Oversized vote instructions fail that writer only.

Save the proposal and ask the two other models independently, in Claude, GPT, Gemini order, skipping the writer. Both see the identical proposal, reason and source. Neither sees the other vote. Stop at the first no or failed vote. A refusal, malformed answer or model failure counts against permission. A paused voter keeps its place.

Two yes votes permit that exact edit at that head once. Recheck it and advance through the existing Git journal. Otherwise reject the whole edit and move to the next writer. A later crossing request in that step fails without another vote. Log the writer, layer, round, head, paths, reason, outcomes including any uncalled voter and decision. Permission never bypasses tests.

If compute committed an approved frontend change this round, tell the visual writer it may return `{"files":[]}` when the visual work is already done. Run the planned visual step and record an empty success without a commit. Only actual Gemini commits change the auditor.

## Calls and recovery

Start at 11 calls. Add one when handing off an edit and one per newly required voter, the second only after a yes. Six possible writing steps give a hard ceiling of **35 calls**. Reserve and charge calls as in Stage 3. Never grant the same allowance twice.

Use the ordered attempts for each round and layer, linking vote records to their writer. Persist the current writer, frozen input, proposal, votes, next operation and allowances with each transition. Save a returned answer before processing it. Recover pending Git moves first. Resume saved answers and decisions locally. Retry only interrupted calls, on the same model with the same input. Keep the slot during pauses. An accepted cancel wins over late results. It stops calls and probes, abandons pending edits and finishes Stage 3 cleanup.

Load existing Stage 2 and Stage 3 tasks, including paused work, pending journals and completed records. Keep original receipts and creation snapshots.

## Screen and checks

Extend **Current task** and **Steps** with the live call allowance, handoffs and reasons, proposed crossings, votes, decisions and actual auditor. Keep existing actions and polling. Leave Training results and Automate unchanged.

Use fake CLIs, temporary repos and real sandboxes. Have Claude return `{"refused":"Cannot make this edit."}` and GPT return valid compute files. Compare their instructions and parent commits. Simulate a crossing with a compute reply containing `frontend/chart.js` and a reason, then script both votes. Check acceptance, denial, malformed votes, pauses and exact path enforcement.

Cover both orders, all failure classes, three failures, Gemini commits through later audits, fix rounds, call boundaries, old tasks, cancellation and restart before and after every new saved transition. Check that rejected edits never move a ref and that changes made by hand survive.

Check empty visual replies with and without a qualifying commit, vote input overflow, an uncalled second voter, model setup versus shared sandbox failures and recovery on either side of a ref move. Verify literal, bounded reasons and all three failures together on the screen.
