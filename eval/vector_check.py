"""Does the model return the same vectors on this machine's GPU as in float32 on the CPU?

    .venv/bin/python -m eval.vector_check ~/notes ~/work/my-service

A half-precision model on a new backend can return slightly wrong vectors with no error, so this runs
before anything is indexed. Each setup gets its own process, which keeps the peak footprints separate.
Exits 1 unless some GPU setup has every cosine above 0.99 and no NaN."""

import json
import os
import random
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from n80 import machine, profile

TEXTS = 200
FLOOR = 0.99
SETUPS = [("cpu", "float32"), ("mps" if machine.MAC else "cuda", "float32"),
          ("mps" if machine.MAC else "cuda", "float16"), ("mps" if machine.MAC else "cuda", "bfloat16")]


def sample(roots: list[str]) -> list[str]:
    """Real chunks of mixed length: padding and long inputs are where backends diverge."""
    rng = random.Random(1)
    texts = []
    for root in roots:
        names = subprocess.run(["git", "-C", root, "ls-files", "-z", "*.md"], check=True, capture_output=True, text=True).stdout
        for name in sorted(filter(None, names.split("\0"))):
            text = (Path(root) / name).read_text(errors="replace")
            for at in range(0, len(text), profile.CHUNK_CHARS):
                chunk = text[at:at + rng.choice([80, 400, profile.CHUNK_CHARS])].strip()
                if chunk:
                    texts.append(chunk)
    return rng.sample(texts, TEXTS)


def embed(device: str, dtype: str, texts_path: str, out_path: str):
    import numpy as np
    import torch
    from sentence_transformers import SentenceTransformer

    texts = json.loads(Path(texts_path).read_text())
    t = time.perf_counter()
    model = SentenceTransformer(profile.MODEL, revision=profile.REVISION, device=device, model_kwargs={"dtype": getattr(torch, dtype)})
    load = time.perf_counter() - t
    loaded, _ = machine.footprint(os.getpid())
    model.encode(texts[:2])
    t = time.perf_counter()
    vectors = model.encode(texts, batch_size=16, convert_to_tensor=True).float().cpu().numpy()
    bulk = time.perf_counter() - t
    single = []
    for text in texts[:20]:
        t = time.perf_counter()
        model.encode([profile.SEARCH_PREFIX + text[:80]])
        single.append(time.perf_counter() - t)
    now, peak = machine.footprint(os.getpid())
    np.save(out_path, vectors)
    print(json.dumps({"load_s": load, "chunks_per_s": len(texts) / bulk, "query_ms": sorted(single)[10] * 1000,
                      "loaded_gb": loaded / 1e9, "after_gb": now / 1e9, "peak_gb": peak / 1e9}))


def main(roots: list[str]) -> int:
    import numpy as np

    passed = False
    with tempfile.TemporaryDirectory() as tmp:
        texts_path = f"{tmp}/texts.json"
        Path(texts_path).write_text(json.dumps(sample(roots)))
        reference = None
        for device, dtype in SETUPS:
            out = f"{tmp}/{device}-{dtype}.npy"
            run = subprocess.run([sys.executable, "-m", "eval.vector_check", "--embed", device, dtype, texts_path, out],
                                 stdout=subprocess.PIPE, text=True)
            if run.returncode:
                print(f"{device:5} {dtype:9} FAILED TO RUN")
                if reference is None:
                    return 1
                continue
            cost = json.loads(run.stdout.splitlines()[-1])
            vectors = np.load(out)
            nans = int(np.isnan(vectors).any(axis=1).sum())
            unit = vectors / np.linalg.norm(vectors, axis=1, keepdims=True)
            if reference is None:
                reference = unit
            cosine = (unit * reference).sum(axis=1)
            good = nans == 0 and vectors.shape[1] == profile.VECTOR_SIZE and cosine.min() > FLOOR
            passed |= good and device != "cpu"
            print(f"{device:5} {dtype:9} {'ok  ' if good else 'FAIL'} cosine min {cosine.min():.5f} mean {cosine.mean():.5f} "
                  f"nan {nans} | " + "  ".join(f"{k} {v:.2f}" for k, v in cost.items()), flush=True)
    return 0 if passed else 1


if __name__ == "__main__":
    if sys.argv[1:2] == ["--embed"]:
        embed(*sys.argv[2:])
    else:
        sys.exit(main([os.path.expanduser(p) for p in sys.argv[1:]]))
