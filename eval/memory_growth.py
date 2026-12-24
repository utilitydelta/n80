"""Does the footprint climb while one process embeds a long backlog?

    .venv/bin/python -m eval.memory_growth DTYPE MODE BATCHES ROOT...

MODE is `plain`, or `trim` to hand cached GPU blocks back after every batch. The old indexer reached
20 GB in one full sync on a 16 GB Mac, so a daemon's limit means nothing until this line is flat.
Stops itself at 8 GB."""

import os
import random
import sys
import time

from eval.vector_check import sample
from n80 import machine, profile

BATCH = 16
CEILING = 8e9


def main(dtype: str, mode: str, batches: int, roots: list[str]) -> int:
    import torch
    from sentence_transformers import SentenceTransformer

    device = "mps" if machine.MAC else "cuda"
    backend = getattr(torch, device)
    model = SentenceTransformer(profile.MODEL, revision=profile.REVISION, device=device, model_kwargs={"dtype": getattr(torch, dtype)})
    texts = sample(roots)
    rng = random.Random(2)
    start = time.perf_counter()
    for n in range(1, batches + 1):
        # Every batch pads to a different length, as real files do.
        model.encode([t[:rng.randint(40, len(t) + 40)] for t in rng.sample(texts, BATCH)], batch_size=BATCH)
        if mode == "trim":
            backend.empty_cache()
        now, peak = machine.footprint(os.getpid())
        if n % (batches // 10) == 0 or now > CEILING:
            print(f"{dtype} {mode} batch {n:4}  now {now / 1e9:.2f} GB  peak {peak / 1e9:.2f} GB  "
                  f"{n * BATCH / (time.perf_counter() - start):.0f} chunks/s", flush=True)
        if now > CEILING:
            print("over the ceiling, stopping")
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2], int(sys.argv[3]), [os.path.expanduser(p) for p in sys.argv[4:]]))
