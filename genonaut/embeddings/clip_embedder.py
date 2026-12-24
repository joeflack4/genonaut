"""Embedders that map images and text into one shared vector space.

``ClipEmbedder`` runs OpenAI CLIP ViT-B/32 (512-d) locally through Hugging Face ``transformers``: free, no API, CPU
is fine (~50-100 ms per item), GPU/MPS used when available. The heavy imports are lazy, so importing this module is
cheap and the API process never loads torch unless it embeds something.

``HashEmbedder`` is a deterministic stand-in for tests and demos (no model download). Its vectors carry no visual
meaning, except that identical inputs match.
"""

from __future__ import annotations

import hashlib
import math
import os
from typing import Protocol, Sequence

CLIP_MODEL_ID = "openai/clip-vit-base-patch32"
EMBEDDING_DIM = 512


class Embedder(Protocol):
    """Anything that can embed images and texts into the same space."""

    model_id: str
    dim: int

    def embed_images(self, paths: Sequence[str]) -> list[list[float]]:
        """Return one unit-length vector per image path."""

    def embed_texts(self, texts: Sequence[str]) -> list[list[float]]:
        """Return one unit-length vector per text."""


class ClipEmbedder:
    """CLIP ViT-B/32 via transformers (lazy-loaded)."""

    def __init__(self, model_id: str = CLIP_MODEL_ID, device: str | None = None):
        self.model_id = model_id
        self.dim = EMBEDDING_DIM
        self._device = device
        self._model = None
        self._processor = None

    def _load(self):
        if self._model is not None:
            return
        import torch
        from transformers import CLIPModel, CLIPProcessor

        if self._device is None:
            if torch.cuda.is_available():
                self._device = "cuda"
            elif getattr(torch.backends, "mps", None) and torch.backends.mps.is_available():
                self._device = "mps"
            else:
                self._device = "cpu"
        self._model = CLIPModel.from_pretrained(self.model_id).to(self._device).eval()
        self._processor = CLIPProcessor.from_pretrained(self.model_id)

    def embed_images(self, paths: Sequence[str]) -> list[list[float]]:
        import torch
        from PIL import Image

        self._load()
        images = [Image.open(p).convert("RGB") for p in paths]
        inputs = self._processor(images=images, return_tensors="pt").to(self._device)
        with torch.no_grad():
            feats = self._model.get_image_features(**inputs)
        return torch.nn.functional.normalize(feats, dim=-1).cpu().tolist()

    def embed_texts(self, texts: Sequence[str]) -> list[list[float]]:
        import torch

        self._load()
        inputs = self._processor(text=list(texts), return_tensors="pt", padding=True, truncation=True, max_length=77)
        inputs = inputs.to(self._device)
        with torch.no_grad():
            feats = self._model.get_text_features(**inputs)
        return torch.nn.functional.normalize(feats, dim=-1).cpu().tolist()


class HashEmbedder:
    """Deterministic fake embedder for tests and demos (no model, no downloads)."""

    model_id = "hash-test"

    def __init__(self, dim: int = EMBEDDING_DIM):
        self.dim = dim

    def _vec(self, key: str) -> list[float]:
        vals: list[float] = []
        counter = 0
        while len(vals) < self.dim:
            digest = hashlib.sha256(f"{key}:{counter}".encode()).digest()
            vals.extend((b - 127.5) / 127.5 for b in digest)
            counter += 1
        vals = vals[: self.dim]
        norm = math.sqrt(sum(v * v for v in vals)) or 1.0
        return [v / norm for v in vals]

    def embed_images(self, paths: Sequence[str]) -> list[list[float]]:
        return [self._vec(f"img:{p}") for p in paths]

    def embed_texts(self, texts: Sequence[str]) -> list[list[float]]:
        return [self._vec(f"txt:{t}") for t in texts]


def get_default_embedder() -> Embedder:
    """Return the embedder named by ``GENONAUT_EMBEDDER`` (``clip`` by default, ``hash`` for tests/demos)."""
    if os.getenv("GENONAUT_EMBEDDER", "clip").lower() == "hash":
        return HashEmbedder()
    return ClipEmbedder()
