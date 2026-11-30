"""Dense vector index: sentence-transformers embeddings in a flat FAISS index."""

import logging
import os
import threading

import numpy as np

INDEX_FILE = "faiss.index"
log = logging.getLogger(__name__)


def _load_model(model_name):
    # heavy imports are lazy so chunking/graph code works without ML deps
    from sentence_transformers import SentenceTransformer
    return SentenceTransformer(model_name)


class ModelUnavailable(RuntimeError):
    """The embedding model failed to load, or is still loading after the wait."""


class SharedEncoder:
    """
    One embedding model shared by several indexes and threads. Hugging Face
    fast tokenizers fail when two threads use them at once ("Already
    borrowed"), so encode() runs under a lock; long jobs encode in batches so
    queries can slip in between.

    SharedEncoder.loading(name) returns at once and loads the model on a
    background thread, so a server can answer (pages, graphs) while torch
    imports; encode() waits for the model, up to `wait` seconds.
    """

    def __init__(self, model=None, wait=120):
        self.model = model
        self.lock = threading.Lock()
        self.wait = wait
        self.error = None
        self._loaded = threading.Event()
        if model is not None:
            self._loaded.set()

    @classmethod
    def loading(cls, model_name, load=None, wait=120):
        """Start loading `model_name` on a daemon thread; load(name) -> model (default: _load_model)."""
        encoder = cls(wait=wait)

        def run():
            try:
                encoder.model = (load or _load_model)(model_name)
                log.info("embedding model %s loaded", model_name)
            except Exception as e:                  # noqa: BLE001  reported by status and encode()
                encoder.error = e
                log.exception("embedding model %s failed to load", model_name)
            finally:
                encoder._loaded.set()

        threading.Thread(target=run, name="embedding-model-load", daemon=True).start()
        return encoder

    @property
    def status(self):
        """'loading', 'ready' or 'failed'."""
        if not self._loaded.is_set():
            return "loading"
        return "ready" if self.model is not None else "failed"

    def wait_ready(self, timeout=None):
        """Block until the model is loaded; ModelUnavailable if it failed or `timeout` (default: wait) passed."""
        if not self._loaded.wait(self.wait if timeout is None else timeout):
            raise ModelUnavailable("The search model is still loading. Try again in a few seconds.")
        if self.model is None:
            raise ModelUnavailable("The search model failed to load.")

    def encode(self, texts, **kwargs):
        self.wait_ready()
        with self.lock:
            return self.model.encode(texts, **kwargs)


class VectorIndex:

    def __init__(self, model_name="all-MiniLM-L6-v2", model=None):
        """`model`: an already-loaded SentenceTransformer to share between indexes."""
        self.model_name = model_name
        self.model = model if model is not None else _load_model(model_name)
        self.index = None

    def build(self, texts, show_progress=False, progress=None, batch_size=64):
        """Embed `texts`. progress(fraction) is called after each batch when given."""
        import faiss

        if progress is None:
            embeddings = self.model.encode(texts, show_progress_bar=show_progress)
        else:
            parts = []
            for start in range(0, len(texts), batch_size):
                parts.append(self.model.encode(texts[start:start + batch_size]))
                progress(min(start + batch_size, len(texts)) / len(texts))
            embeddings = np.vstack(parts)
        self.index = faiss.IndexFlatL2(embeddings.shape[1])
        self.index.add(np.asarray(embeddings, dtype="float32"))

    def search(self, query, k):
        """Return the indices of the `k` nearest texts, closest first."""
        k = min(k, self.index.ntotal)
        q_emb = self.model.encode([query])
        _, indices = self.index.search(np.asarray(q_emb, dtype="float32"), k)
        return [int(i) for i in indices[0] if i >= 0]

    def search_scored(self, query, k):
        """[(index, cosine similarity)] for the `k` nearest texts (embeddings are unit length)."""
        k = min(k, self.index.ntotal)
        q_emb = self.model.encode([query])
        distances, indices = self.index.search(np.asarray(q_emb, dtype="float32"), k)
        return [(int(i), float(1 - d / 2)) for d, i in zip(distances[0], indices[0]) if i >= 0]

    @property
    def size(self):
        return self.index.ntotal

    def save(self, directory):
        import faiss

        # serialize to bytes ourselves: faiss.write_index can't open non-ASCII paths on Windows
        with open(os.path.join(directory, INDEX_FILE), "wb") as f:
            f.write(faiss.serialize_index(self.index).tobytes())

    @classmethod
    def load(cls, directory, model_name, model=None):
        import faiss

        with open(os.path.join(directory, INDEX_FILE), "rb") as f:
            data = np.frombuffer(f.read(), dtype="uint8")
        vi = cls(model_name, model)
        vi.index = faiss.deserialize_index(data)
        return vi
