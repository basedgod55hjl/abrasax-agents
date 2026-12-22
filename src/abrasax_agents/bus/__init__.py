"""Framed IPC: wire codec, schema conformance, and the Windows named-pipe bus.

Submodules are imported explicitly (``from abrasax_agents.bus import ipc``) so
``python -m abrasax_agents.bus.ipc`` runs without double-import warnings.
"""
from .wire import CODEC_AUTO, CODEC_BINARY, CODEC_JSON, CODECS, WireError, decode, encode, frame_codec
from .schema import Field, RequestSchema, SchemaError, conform

__all__ = [
    "CODEC_AUTO", "CODEC_BINARY", "CODEC_JSON", "CODECS", "WireError", "decode", "encode",
    "frame_codec", "Field", "RequestSchema", "SchemaError", "conform",
]
