"""Brains produce Ria's voice; the protocol layer in ria/session.py does the rest."""
from __future__ import annotations

import os


class BrainUnavailable(RuntimeError):
    pass


def brain_factory(kind: str, version_cfg: dict):
    """Return a zero-argument callable that builds one brain per call."""
    if kind == "mock":
        from .mock import MockBrain

        return MockBrain
    if kind == "gemini":
        key = os.environ.get("GEMINI_API_KEY", "").strip()
        if not key:
            raise BrainUnavailable("GEMINI_API_KEY is not set")
        from .gemini_live import GeminiLiveBrain

        return lambda: GeminiLiveBrain(version_cfg, key)
    raise BrainUnavailable(f"unknown brain {kind!r}")
