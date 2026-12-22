"""Local sentence embeddings (all-mpnet-base-v2, 768 dimensions).

The model is loaded on first use and shared by all threads. Keeping the same
model as the previous version keeps imported embeddings comparable.
"""

import os
import threading
from typing import Any

from loguru import logger

MODEL_NAME = "sentence-transformers/all-mpnet-base-v2"
DIMENSIONS = 768
MAX_CHARS = 4000

_model: Any = None
_lock = threading.Lock()


def set_hf_token(token: str) -> None:
    """Authenticated downloads get higher Hugging Face rate limits."""
    if token:
        os.environ.setdefault("HF_TOKEN", token)


def get_model() -> Any:
    global _model
    if _model is None:
        with _lock:
            if _model is None:
                from sentence_transformers import SentenceTransformer

                logger.info(f"Loading embedding model {MODEL_NAME}")
                _model = SentenceTransformer(MODEL_NAME, device="cpu")
                logger.info("Embedding model loaded")
    return _model


def is_loaded() -> bool:
    return _model is not None


def embed(text: str) -> list[float]:
    vector = get_model().encode(text[:MAX_CHARS], normalize_embeddings=False)
    return [float(x) for x in vector.tolist()]
