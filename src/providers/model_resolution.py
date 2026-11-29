"""The released model-resolution import path for installed callers.

The model identity contract is usable without constructing a provider.
New code imports it directly from src.interfaces.model_resolution.
"""

from src.interfaces.model_resolution import (
    EXTERNAL_SCHEMA_VERSION,
    MAX_ALIASES,
    MAX_MODEL_LENGTH,
    SCHEMA_VERSION,
    model_resolution_allowed,
    model_resolution_sha256,
    normalize_model_resolution,
)

__all__ = [
    "EXTERNAL_SCHEMA_VERSION",
    "MAX_ALIASES",
    "MAX_MODEL_LENGTH",
    "SCHEMA_VERSION",
    "model_resolution_allowed",
    "model_resolution_sha256",
    "normalize_model_resolution",
]
