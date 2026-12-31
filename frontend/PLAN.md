# Stage 7 · GPU training

[Scope](../SPEC.md#build-order) · [GPU training API](API.md#stage-7--gpu-training)

The RTX 5060 Ti passed the Pi gate. Done when a merged network trains and scores on CUDA, Qwen3-8B fine-tunes offline and scores from a reloaded adapter, and CPU runs and Automate still pass.

## 1. Select and pin

Claude extends the merged training contract and both entry points. Keep old CPU projects valid. Jason supplies versioned local bases with release dates. Register once by content, reject changes and keep old bases for Final. Require release before dated validation.

## 2. Run in isolation

Keep one FIFO worker and share its lock with checks through cleanup. Give only GPU jobs the measured device mounts, gpu-venv and selected read-only base. Wait on contention. Enforce 8 GiB summed PSS and 14 GiB above idle on the card. Stop on lost monitoring. Reap only owned processes. Keep Stage 5 publication and recovery.

## 3. Keep scores comparable

Keep project tests on CPU. Check the real candidate through one update on its device and training partition. Pin the base throughout each cycle. Rebaseline after manual device or base changes. Pause on equipment or model faults. Keep Final manual.

Update model instructions and document setup, model preparation, limits and recovery.

## 4. Show and verify

GPT shows device and base in Training results and Past runs, identity and memory in details. Check Stop and Final warnings on phones.

Run CPU regressions. Use fake readings and temporary bases for isolation, contention, dates, swaps, limits, monitor loss, recovery, adapter reload, checks, pause versus undo and Final leakage. Add a CUDA sandbox smoke test that skips without hardware.

Claude demonstrates both merged projects on the Pi. Run the 3.16M transformer at 64 × 64 and Qwen3-8B-4bit with short sequences and LoRA. Record first loss time, steps, elapsed time, validation after reload, peak RAM and VRAM, weight size and digest. Show automatic checks, manual Final on dated fixtures, Stop and restart with no leftover GPU clients or allocations. Gemini audits the diff and results before Jason reviews.
