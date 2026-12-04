"""Model-space identity and validation for worker float32 results."""
from __future__ import annotations

import base64
import binascii
from importlib import metadata
import math
import struct

import embed_profiles
from embedding_protocol import ProtocolError, VERSION

WIRE_FORMAT = "float32-le"
PIPELINE_REVISION = 1


def expected_manifest(profile: str) -> dict:
    if profile not in embed_profiles.PROFILES:
        raise ProtocolError("unknown embedding profile")
    fake = profile == "fake"
    return {
        "protocol": VERSION,
        "pipeline": PIPELINE_REVISION,
        "profile": profile,
        "dim": embed_profiles.PROFILES[profile]["dim"],
        "model_sha256": None if fake else embed_profiles.MINILM_SHA256,
        "tokenizer_sha256": None if fake else embed_profiles.TOKENIZER_SHA256,
        "backend": "hash" if fake else "onnxruntime",
        "provider": "stdlib" if fake else "CPUExecutionProvider",
        "wire_format": WIRE_FORMAT,
    }


def validate_manifest(manifest, profile: str) -> dict:
    expected = expected_manifest(profile)
    if (not isinstance(manifest, dict) or set(manifest) != {*expected, "runtime"}
            or any(type(manifest[key]) is not type(value) or manifest[key] != value
                   for key, value in expected.items())):
        raise ProtocolError("incompatible worker manifest")
    runtime = manifest["runtime"]
    if (not isinstance(runtime, str) or not 0 < len(runtime) <= 64
            or not runtime.isascii() or not all(ch.isalnum() or ch in "._+-" for ch in runtime)):
        raise ProtocolError("invalid worker runtime identity")
    # The worker can supply inference to a dependency-light client. When
    # both interpreters advertise ONNX Runtime, require their versions to
    # agree with the one that actually loaded the worker session.
    if profile == "minilm":
        try:
            installed_runtime = metadata.version("onnxruntime")
        except metadata.PackageNotFoundError:
            installed_runtime = None
        if installed_runtime is not None and runtime != installed_runtime:
            raise ProtocolError("incompatible worker runtime version")
    return manifest


def decode_vector(value, dimension: int) -> bytes:
    if not isinstance(value, str) or len(value) != 4 * ((4 * dimension + 2) // 3):
        raise ProtocolError("invalid vector representation")
    try:
        blob = base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise ProtocolError("invalid vector representation") from exc
    if len(blob) != 4 * dimension:
        raise ProtocolError("invalid vector dimension")
    if not all(math.isfinite(x) for x in struct.unpack(f"<{dimension}f", blob)):
        raise ProtocolError("non-finite vector")
    return blob
