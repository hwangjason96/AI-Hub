"""Runs in the training sandbox after a GPU job failed: python -I -B gpu_probe.py

Ends with 0 if the card can still calculate, so that the failure was the project's own.
"""

import torch

found = torch.arange(1000, device="cuda:0", dtype=torch.float32)
assert (found * found).sum().item() > 0
torch.cuda.synchronize()
