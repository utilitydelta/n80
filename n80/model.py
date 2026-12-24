"""The one copy of the embedding model."""

from n80 import machine, profile


class Model:
    def __init__(self):
        import torch
        from sentence_transformers import SentenceTransformer

        gpu = getattr(torch, machine.GPU)
        self.device = machine.GPU if gpu.is_available() else "cpu"
        if self.device == "mps":
            torch.mps.set_per_process_memory_fraction(min(1.0, machine.GPU_LIMIT / torch.mps.recommended_max_memory()))
        elif self.device == "cuda":
            torch.cuda.set_per_process_memory_fraction(min(1.0, machine.GPU_LIMIT / torch.cuda.get_device_properties(0).total_memory))
        dtype = getattr(torch, machine.DTYPE if self.device != "cpu" else "float32")

        def load(local: bool):
            return SentenceTransformer(profile.MODEL, revision=profile.REVISION, device=self.device,
                                       local_files_only=local, model_kwargs={"dtype": dtype})
        try:
            # The hub check hangs where there is no network, so only go there when the files are missing.
            self._model = load(local=True)
        except OSError:
            self._model = load(local=False)

    def embed(self, texts: list[str]) -> list[list[float]]:
        return self._model.encode(texts, batch_size=machine.BATCH, show_progress_bar=False).tolist()
