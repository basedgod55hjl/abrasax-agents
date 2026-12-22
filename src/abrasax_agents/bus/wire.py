"""abrasax_agents.bus.wire — the frame codec for inter-process messages.

Wire format
-----------
One frame is one document. A frame whose first byte is ``0xC1`` is MessagePack
(``0xC1`` is reserved-forever in the MessagePack spec, so a valid MessagePack
document can never start with it, and it is not a legal UTF-8 lead byte, so a
JSON-only reader fails loudly instead of misparsing). Any other first byte is a
text document — UTF-8 JSON, byte-for-byte what every peer spoke before this
module existed.

Text frames are read tolerantly about *framing* artefacts only: a UTF-8 BOM, a
UTF-16 document with a byte-order mark (what Windows tooling writes for
"Unicode"), and trailing NUL padding are repaired rather than refused, because
no JSON document can begin with a BOM or end with a NUL. Nothing ambiguous is
guessed at — a UTF-16 document without a BOM, near-JSON, and a frame holding two
documents are all refused, so a framing bug cannot turn into silent message
loss. See :func:`_json_text`, and :func:`document_text` for the same repair as
a standalone step — the gateway's HTTP ingest boundary uses it so a legacy body
and a legacy pipe frame are read by one rule, not two.

Encoding is strict in the other direction: a document the binary extension
cannot describe faithfully (a numpy array with ``dtype=object`` or a structured
dtype) is refused at the writer, so a peer never receives a frame it cannot
read. The ``auto`` codec then falls back to JSON, where such an array still
travels as a list.

Detection is **per frame**, not per connection. That is what makes the change
safe to roll out: a peer that speaks JSON keeps getting JSON replies, a peer
that sends binary gets binary replies, and both can share one pipe. The server
never has to be configured to match its clients.

Why binary at all
-----------------
Measured on this box (Windows 11, py3.11, msgpack 1.2.4) with
``tools/bench_wire.py --runs 500``, codecs interleaved so background load hits
both equally — ``codec`` is encode+decode alone, ``rtt`` a full round-trip
through a live named pipe:

    payload                codec us        rtt us       codec share of rtt
                           json msgpack   json msgpack  json   msgpack
    {"op":"ping"}           6.3   2.9     1492  1560    0.4%    0.2%
    agent event (719 B)    60.1  10.8     1569  1432    3.8%    0.8%
    2048 x float64       3006.9 149.9     7101  1685   42.3%    8.9%
    2048 x float64 (array)    —  23.0        —  2897      —     0.8%

Read the last column, not the middle one: the codec can only remove the time
the codec spends. On a control frame that is under 1% of the round-trip, so no
serialisation change can move it — and a benchmark that claims otherwise is
measuring noise. On a 2048-element float64 embedding the codec was 42% of the
round-trip and the binary frame cuts the round-trip by 76%.

Size is better for floats and worse for rounded naturals: JSON writes ``0.1234``
in six characters while MessagePack always spends a full 8-byte double, so a
payload of many small rounded floats can come out slightly *larger* (the agent
event above grows 7%). Send floats as float64 you actually need, not as
decimals, and both size and time fall.

msgpack also carries what JSON cannot: ``bytes`` stay bytes (a raw 16 KB
embedding instead of 40 KB of decimal text) and a numpy array travels as one
tagged extension holding its dtype, shape and buffer, so it comes back an
array rather than a 2048-element list of Python floats.

What was tried instead
---------------------
Protobuf, and it lost. ``tools/bench_protobuf.py`` builds real schemas for the
three shapes this tree sends (runtime descriptors, no protoc) and compares them
against both codecs here. Medians, encode+decode in microseconds; the fair
pairing carries an identical 2048 x float64 buffer:

    payload              msgpack   protobuf
    control (6-13 B)         2.7        1.6
    agent event (637 B)      8.2        8.9     <- msgpack wins
    embedding, raw bytes     7.0        3.5

So Protobuf is faster on bytes and on 10-byte frames, and *slower* on the
dict-shaped agent event — the shape the bus actually publishes — because a
typed message has to be built field by field in Python, and an 18% smaller
frame does not pay for that. In absolute terms the biggest win available is
~60 us on a 16 KB embedding encode, inside a round-trip that ``bench_wire.py``
measures at ~2.9 ms: the codec is under 1% of that for control frames and
under 9% for embeddings, so no codec swap can move end-to-end latency by more
than a few microseconds.

The structural reason is stronger than the numbers. This module frames an
*arbitrary* document: whatever dict an agent published, a numpy array with its
dtype and shape, a record a handler decided to return. Protobuf needs a schema
per message type, so adopting it would mean a ``.proto`` per topic and a
regenerated module for every payload shape that changes — which, on a pub/sub
bus, is every payload. The flexibility that makes this codec total is the same
property that makes it unframeable in Protobuf.

If a hot path ever exists that is fixed-shape, large, and already binary — a
100 MB tensor, not a 16 KB embedding — Protobuf becomes the right answer for
that one path, and the per-frame detection at the top of this docstring is what
lets it be added beside MessagePack rather than replacing it.

Safety
------
Decoding MessagePack is data-only — unlike ``pickle`` there is no reduce hook,
so a frame cannot execute code. ``ext_hook`` rebuilds the one extension type
this module defines and hands every other extension back untouched.

Both directions draw one line: every fault *of the document* is a
:class:`WireError`, and the three process signals — ``KeyboardInterrupt``,
``SystemExit`` and ``MemoryError`` — are never reclassified as one. A caller
that guards ``except WireError`` is guarded against bad input, not against its
own machine running out of memory, and a live ingest loop must not answer an
OOM by filing one more corrupt frame and reading on.

The ndarray extension's header fields are checked explicitly, one at a time,
*before* the payload is handed to numpy: the dtype length, the dtype
descriptor, the dimension count, and each shape entry are range-checked, and
the buffer must be exactly ``itemsize x shape`` bytes. A torn frame is
therefore refused with the field that failed and the offset it failed at,
instead of surfacing as numpy's sentence about a shape — or, worse, as a raw
``IndexError`` from slicing past the end of a short header. See
:func:`_array_header`.

A frame is not a request: this module guarantees a document was *parsed*, not
that it is the document a handler expects. That second question — missing
fields, wrong types, integer keys, size and nesting bounds — is answered before
dispatch by :mod:`abrasax_agents.bus.schema` (wired in through
:class:`abrasax_agents.bus.ipc.IpcServer`), which refuses a deviant document with named
deviations instead of letting application code raise.

A null document needs its own check, because it passes every one of those.
``null`` is legal JSON and ``nil`` is legal MessagePack, so :func:`decode`
returns ``None`` for it rather than inventing an error — but no key can be read
from a null, and a consumer that indexes the result raises ``TypeError`` one
call later, holding no line number to blame for it. So :class:`RecordStream`,
which is where high-throughput ingest reads one document per record, refuses a
null record by name (``kind`` ``"null"`` in ``stats.failures``) and keeps
reading; and :mod:`abrasax_agents.bus.schema` refuses a null found *inside* a field that
was declared to be a structure (``kind`` ``"mapping"`` or ``"list"``), naming
the exact path, unless that field declares ``allow_nulls=True``.

Record streams
--------------
A journal or log file is a stream of frames, not a frame, and it is read by
:class:`RecordStream` (and its generator form :func:`iter_records`). It uses
the same :func:`decode` per record, so each record gets the framing tolerance
described above, and adds the two things a stream needs and a frame does not:
an encoding decided once from the stream's own first bytes (a UTF-16 line
break is two bytes, so the split has to happen on decoded text), and a
:class:`StreamStats` that accounts for every record exactly once — read,
blank, refused, or refused-for-size — with a bounded sample of the failures.
A record past :data:`MAX_RECORD_BYTES` is refused unread and skipped to the
next boundary, so one enormous line cannot cost the reader its heap. Repairing
*near*-JSON stays in :mod:`abrasax.safe_io`, which owns that policy: this
module frames and parses, it does not decide that a document means something
other than what it says.
"""
from __future__ import annotations

import codecs
import json
import struct
from dataclasses import dataclass, field
from typing import Any, Iterable, Iterator

__all__ = [
    "MAGIC", "NDARRAY_EXT", "CODEC_AUTO", "CODEC_BINARY", "CODEC_JSON",
    "CODECS", "WireError", "available", "encode", "decode", "frame_codec",
    "document_text",
    "MAX_RECORD_BYTES", "StreamStats", "RecordStream", "iter_records",
]

#: Longest single record a :class:`RecordStream` will hold in memory. A line
#: past this is corrupt (or hostile) and is refused without growing the buffer:
#: an append-only journal that picks up one enormous line must not cost the
#: reader its heap.
MAX_RECORD_BYTES = 8 * 1024 * 1024

#: How many refused records :class:`StreamStats` keeps for inspection.
FAILURE_SAMPLE = 8

#: First byte of a binary frame. Reserved-forever in MessagePack, invalid UTF-8.
MAGIC = b"\xc1"
#: MessagePack extension type id for a numpy array (dtype + shape + buffer).
NDARRAY_EXT = 1

#: Longest dtype descriptor the ndarray extension header can carry. Real numpy
#: descriptors are short (``<f8``, ``|b1``, ``<M8[ns]``); a header that claims
#: more is corrupt and is refused before it is sliced or decoded.
MAX_DTYPE_BYTES = 16
#: Most dimensions the ndarray extension header accepts. Shared by the writer
#: and the reader so a frame this module emits is always one it can read.
MAX_NDIM = 64

CODEC_AUTO = "auto"
CODEC_BINARY = "msgpack"
CODEC_JSON = "json"
CODECS = (CODEC_AUTO, CODEC_BINARY, CODEC_JSON)

try:  # optional: without it every frame is JSON and nothing breaks
    import msgpack as _msgpack
except Exception:  # noqa: BLE001 - a missing optional dep must not be fatal
    _msgpack = None

try:
    import numpy as _np
except Exception:  # noqa: BLE001
    _np = None


class WireError(ValueError):
    """A document could not be framed or parsed."""


def available() -> bool:
    """True when the binary codec can be used in this interpreter."""
    return _msgpack is not None


def _describe(exc: BaseException) -> str:
    """Render a failure without trusting it.

    ``str(exc)`` is itself a call into the exception's own ``__str__``. A
    caller's class can raise there, and an *error message* must never replace
    the error it is describing. An empty message (the C decoder's recursion
    guard raises one) is reported by type instead of as a bare blank.
    """
    try:
        text = str(exc)
    except Exception:  # noqa: BLE001 - the rendering, not the failure
        return f"{type(exc).__name__} (unprintable)"
    return text or f"{type(exc).__name__} (no detail)"


def _safe_repr(value: Any, limit: int = 61) -> str:
    """``repr`` for a message about a value this module refuses to trust."""
    try:
        text = repr(value)
    except Exception:  # noqa: BLE001
        return f"<unrepresentable {type(value).__name__}>"
    return text if len(text) <= limit else text[:limit - 3] + "..."


# -- binary ---------------------------------------------------------------
def _array_ext(arr) -> "_msgpack.ExtType":
    """Encode an ndarray as dtype + shape + raw buffer, C order.

    A dtype the extension header cannot describe faithfully is refused *here*,
    at the writer, rather than producing a frame that misreports its own
    contents. Measured before this check, ``encode`` returned happily and the
    failure landed on the reader — the worst place for it, because a refused
    read looks like a dead bus to the peer:

      * ``dtype=object``: ``tobytes()`` copies the pointers, so the frame
        carried process memory addresses and every decode raised "cannot create
        an OBJECT array from memory buffer". Frame accepted, message lost.
      * structured dtype: ``dtype.str`` collapses to ``|V12``, so the fields
        came back as opaque bytes with a shape that claimed otherwise — silent
        corruption, which no guard downstream can see.

    A sub-array dtype (``np.dtype((float64, (2, 2)))``) needs no guard: numpy
    expands it into the array's shape at construction, so no ndarray ever
    carries one (verified: all four ways of building one give ``shape=(2, 2, 2),
    dtype=float64, subdtype=None``) and it round-trips as the expanded array.

    Each refusal names what to send instead; the ``auto`` codec then falls back
    to JSON, where an object array still travels as a list.
    """
    dtype = arr.dtype
    if dtype.hasobject:
        raise WireError(
            "cannot binary-frame an object array: its buffer holds pointers, "
            "not values — send a list, or let the auto codec use JSON")
    if dtype.fields is not None:
        raise WireError(
            f"cannot binary-frame structured dtype {dtype}: it would decode as "
            "opaque bytes — send the fields separately or as a list")
    if dtype.itemsize <= 0:
        # A zero-size dtype (``np.zeros(2, dtype="V0")``) has no bytes to carry:
        # the header says ``|V0`` x shape (2,) while the buffer is empty, so this
        # module's own reader refuses the frame it just wrote. Measured before
        # this guard: ``wire.decode(wire.encode({"a": arr}))`` raised
        # "itemsize cannot be zero in type" — frame accepted, message lost.
        raise WireError(
            f"cannot binary-frame dtype {dtype!r}: its itemsize is 0, so the "
            "frame would carry a shape but no bytes to match it")
    dtype_str = dtype.str.encode("ascii")
    if len(dtype_str) > MAX_DTYPE_BYTES:
        raise WireError(
            f"dtype descriptor {dtype_str!r} is longer than the "
            f"{MAX_DTYPE_BYTES}-byte header field")
    shape = arr.shape
    if len(shape) > MAX_NDIM:
        raise WireError(f"array has {len(shape)} dimensions, limit is {MAX_NDIM}")
    if any(d >= 1 << 32 for d in shape):
        raise WireError(f"array dimension is {max(shape)}, limit is 2**32")
    header = (bytes([len(dtype_str)]) + dtype_str + bytes([len(shape)])
              + struct.pack(f"<{len(shape)}I", *shape))
    return _msgpack.ExtType(NDARRAY_EXT,
                            header + arr.tobytes(order="C"))


def _ext_default(obj):
    """msgpack `default` hook: the types JSON refused, made representable."""
    if _np is not None:
        if isinstance(obj, _np.ndarray):
            return _array_ext(obj)
        if isinstance(obj, _np.generic):
            return obj.item()
    raise TypeError(f"cannot encode {type(obj).__name__} in a binary frame")


def _shape_text(shape: tuple) -> str:
    """Compact repr of a shape for an error message about an untrusted header.

    A corrupt header can declare 64 dimensions of 2**32, so the honest repr is
    hundreds of characters of noise in a line meant to be logged.
    """
    text = repr(tuple(shape))
    return text if len(text) <= 61 else text[:58] + "..."


def _array_header(data: bytes) -> "tuple[str, tuple, bytes]":
    """Validate the ndarray extension header; return ``(dtype, shape, buffer)``.

    The header is four fields, in this order, each fixed-width:

        u8  dtype length (1..MAX_DTYPE_BYTES)
        ..  dtype descriptor, ASCII
        u8  dimension count (0..MAX_NDIM)
        u32 x ndim  shape, little-endian

    and everything after it is the raw buffer.

    Every field is checked here, explicitly, *before* the payload is touched,
    because the alternative was a blanket ``except`` around the whole rebuild:
    a torn or flipped byte surfaced as numpy's own sentence about a shape
    ("cannot reshape array of size 2 into shape (1,)") or, for a short header,
    as ``index out of range`` from slicing past its end. Neither names the
    field that was wrong, and on a high-throughput ingest path the reader
    cannot tell a corrupt frame from a bug in its own handling.

    Three refusals exist that numpy would otherwise accept silently:

      * a dtype the extension cannot describe — ``hasobject`` (a pointer
        buffer), a structured dtype (fields collapse to ``|V12``), and
        ``itemsize == 0`` (a shape with no bytes behind it);
      * a buffer whose length disagrees with ``itemsize x shape`` — checked
        exactly, so both a truncated payload and trailing junk are refused
        rather than resized around;
      * a dtype descriptor that is not printable ASCII, or longer than the
        single header byte can describe.

    Without numpy the structural fields are still validated, but the size
    agreement is not: this module cannot know an itemsize it cannot parse, and
    the frame is preserved as an explicit tag rather than dropped.
    """
    if data is None:
        # Called by the C decoder, and directly by tests, with whatever the
        # frame said the extension's payload was. A null payload is not an
        # empty one: ``len(None)`` used to surface as a bare TypeError, which
        # is not the WireError this module promises, and a reader that guards
        # WireError lost the frame and the thread in one go.
        raise WireError(
            "bad array extension: payload is null, not bytes "
            "(a nil extension for the ndarray type?)")
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise WireError(
            f"bad array extension: payload is {type(data).__name__}, not bytes")
    if isinstance(data, (bytearray, memoryview)):
        data = bytes(data)
    size = len(data)
    if not size:
        raise WireError("bad array extension: header is empty (0 bytes)")
    n = data[0]
    if not 1 <= n <= MAX_DTYPE_BYTES:
        raise WireError(
            f"bad array extension: dtype length {n} is outside 1..{MAX_DTYPE_BYTES}")
    if size < 1 + n:
        raise WireError(
            f"bad array extension: header is {size} byte(s), but the dtype "
            f"length field claims {n}")
    try:
        dtype_text = data[1:1 + n].decode("ascii")
    except UnicodeDecodeError as exc:
        raise WireError(
            f"bad array extension: dtype {data[1:1 + n]!r} is not ASCII") from exc
    if not dtype_text.isprintable():
        raise WireError(
            f"bad array extension: dtype {dtype_text!r} is not printable text")
    ndim_at = 1 + n
    if size < ndim_at + 1:
        raise WireError(
            "bad array extension: header ends after the dtype; the dimension "
            "count field is missing")
    ndim = data[ndim_at]
    if ndim > MAX_NDIM:
        raise WireError(
            f"bad array extension: {ndim} dimensions, limit is {MAX_NDIM}")
    shape_bytes = 4 * ndim
    buffer_at = ndim_at + 1 + shape_bytes
    if size < buffer_at:
        raise WireError(
            f"bad array extension: header declares {ndim} dimension(s) "
            f"({shape_bytes} bytes) but carries only {size - ndim_at - 1} "
            "after the count")
    shape = struct.unpack(f"<{ndim}I", data[ndim_at + 1:buffer_at])
    buf = data[buffer_at:]
    if _np is None:
        return dtype_text, shape, buf
    try:
        dtype = _np.dtype(dtype_text)
    except MemoryError:
        raise                      # the process, not the descriptor (see _unpack)
    except Exception as exc:  # noqa: BLE001 - any unparseable descriptor
        raise WireError(
            f"bad array extension: dtype {dtype_text!r} is not a numpy dtype: "
            f"{_describe(exc)}") from exc
    if dtype.hasobject:
        raise WireError(
            f"bad array extension: dtype {dtype_text!r} is an object dtype; "
            "its buffer would be pointers, not values")
    if dtype.fields is not None:
        raise WireError(
            f"bad array extension: dtype {dtype_text!r} is structured; the "
            "field layout was lost at the writer, so the bytes are opaque")
    if dtype.itemsize <= 0:
        raise WireError(
            f"bad array extension: dtype {dtype_text!r} has itemsize "
            f"{dtype.itemsize}; a shape cannot describe a buffer with no bytes")
    expected = dtype.itemsize
    for dim in shape:
        expected *= dim            # Python ints: no overflow, no allocation
    if expected != len(buf):
        raise WireError(
            f"bad array extension: header declares {_shape_text(shape)} of "
            f"{dtype_text} = {expected} byte(s), but the extension carries "
            f"{len(buf)}")
    return dtype_text, shape, buf


def _ext_hook(code: Any, data: Any):
    """Rebuild the ndarray extension; preserve every other extension as-is.

    The header is parsed and validated first (:func:`_array_header`); the
    blanket ``except`` below now only ever describes a failure that survived
    those checks, and it still exists so no numpy exception can escape as
    anything but :class:`WireError`.

    The hook is a seam: the C decoder calls it, and tests call it directly.
    Both arguments are therefore checked before anything is built from them —
    a null or non-bytes payload is a refusal, not a ``TypeError`` from
    ``len()`` or from ``ExtType``, so the one exception type this module
    promises still covers the whole surface.
    """
    if isinstance(code, bool) or not isinstance(code, int):
        raise WireError(
            f"bad extension: type code is {_safe_repr(code)}, not an integer")
    if not 0 <= code <= 127:
        # ``_msgpack.ExtType`` enforces this range itself, and it raises a bare
        # ValueError when it refuses — which is not the WireError this hook
        # promises, so a caller guarding the module's one error type missed it.
        # Checked here instead: msgpack reserves negative codes for its own
        # types (the timestamp extension is -1) and only 0..127 is available to
        # an application, so anything else is a refusal, named as one.
        raise WireError(
            f"bad extension: type code {_safe_repr(code)} is outside 0..127 "
            "(msgpack reserves the negative range for its own types)")
    if data is None:
        raise WireError(
            f"bad extension {code}: payload is null, not bytes "
            "(a nil extension payload?)")
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise WireError(
            f"bad extension {code}: payload is {type(data).__name__}, not bytes")
    if not isinstance(data, bytes):
        data = bytes(data)
    if code != NDARRAY_EXT:
        return _msgpack.ExtType(code, data)
    dtype_text, shape, buf = _array_header(data)
    if _np is None:
        # no numpy here: keep the data, hand back an explicit tag rather
        # than losing the frame
        return {"__ndarray__": buf, "dtype": dtype_text, "shape": list(shape)}
    try:
        return _np.frombuffer(buf, dtype=dtype_text).reshape(shape).copy()
    except MemoryError:
        # ``.copy()`` allocates a second buffer the size of the frame. Failing
        # that is the process running out of memory, not the frame being wrong:
        # the header was already checked field by field, so reporting
        # "bad array extension" here would blame a sound document for an OOM.
        raise
    except Exception as exc:  # noqa: BLE001 - a bad ext is a parse failure
        raise WireError(f"bad array extension: {_describe(exc)}") from exc


def _pack(msg: Any) -> bytes:
    # Guarded like ``decode``: without msgpack every attribute access below is
    # an ``AttributeError``, which escapes ``except WireError`` and reaches a
    # writer that believed it had asked for a valid codec.  A missing optional
    # dependency is a refusal, not a crash in the caller.
    if _msgpack is None:
        raise WireError("msgpack is not installed; the binary codec is unavailable")
    try:
        return _msgpack.packb(msg, use_bin_type=True, default=_ext_default)
    except WireError:
        raise
    except MemoryError:
        # Out of memory is the process's problem, not the document's: a caller
        # that guards WireError must not learn to treat OOM as a bad message.
        raise
    except Exception as exc:  # noqa: BLE001 - the document is a caller's object
        # RecursionError: packb walks nested containers, so a deeply nested
        # document fails here exactly as it does in json.dumps and must be
        # reported, not raised at the caller as a mystery.
        #
        # The clause is deliberately not an enumeration of exception classes:
        # the walk dispatches into hooks the caller's own types define, so the
        # failures are not enumerable.  Measured: a dict subclass whose
        # ``items()`` raises RuntimeError escaped ``wire.encode``, and a
        # RuntimeError is not a ValueError - the publishing loop that guards
        # ``except WireError`` died instead of getting a refusal, one frame at a
        # time.  Whatever the object raises is this document's problem.
        detail = _describe(exc)
        raise WireError(f"not MessagePack-serialisable: {detail}") from exc


def _unpack(raw: bytes) -> Any:
    # ``decode`` checks this before calling, but ``_unpack`` is also the seam a
    # reader tests directly; an unguarded ``None.unpackb`` is the same
    # AttributeError escaping the codec's error type one frame further in.
    if _msgpack is None:
        raise WireError("msgpack is not installed; cannot read a binary frame")
    try:
        return _msgpack.unpackb(raw, raw=False, strict_map_key=False,
                                ext_hook=_ext_hook)
    except WireError:
        raise
    except MemoryError:
        # Out of memory is the process's problem, not the document's — the same
        # rule ``_pack``/``_dumps`` already apply in the other direction. It is
        # deliberately *not* re-raised as WireError: a caller guarding
        # ``except WireError`` would otherwise file an OOM as one more corrupt
        # frame, and the ingest loop would go on reading while the process was
        # the thing in trouble. The JSON branch below always behaved this way,
        # so re-raising here is also what makes the two codecs agree.
        raise
    except Exception as exc:  # noqa: BLE001 - every parse failure is one error
        # msgpack raises some failures with an empty message (the C decoder's
        # recursion guard among them), which rendered as a bare
        # "not a MessagePack message: " and told the reader nothing.
        detail = _describe(exc)
        raise WireError(f"not a MessagePack message: {detail}") from exc


# -- json -----------------------------------------------------------------
def _json_default(obj):
    """JSON fallback: arrays degrade to lists instead of being refused."""
    if _np is not None and isinstance(obj, _np.ndarray):
        return obj.tolist()
    if _np is not None and isinstance(obj, _np.generic):
        return obj.item()
    raise TypeError(f"cannot encode {type(obj).__name__} in a JSON frame")


def _dumps(msg: Any) -> bytes:
    try:
        return json.dumps(msg, separators=(",", ":"), ensure_ascii=False,
                          default=_json_default).encode("utf-8")
    except MemoryError:
        raise
    except Exception as exc:  # noqa: BLE001 - same reasoning as ``_pack``
        # RecursionError: json.dumps walks nested containers, so a deeply
        # nested reply is unframeable in exactly the same way a circular one is.
        # The rest: the encoder walks the caller's containers and calls the
        # ``default`` hook, so a dict subclass raising from ``items()`` lands
        # here too - and it must land as WireError, or the one error type this
        # module promises has a hole in it.
        detail = _describe(exc)
        raise WireError(f"not JSON-serialisable: {detail}") from exc


#: Byte-order marks that can open a text frame. A UTF-16 document always starts
#: with one of these; neither pair can begin valid UTF-8 JSON.
_UTF16_BOMS = (b"\xff\xfe", b"\xfe\xff")


def _json_text(raw: bytes) -> str:
    """Decode a text frame from whichever text format its writer used.

    A legacy or malformed stream is not always clean UTF-8 JSON, and three of
    the deviations are *unambiguous* — no JSON document can begin with a BOM or
    end with a NUL — so they are repaired here instead of being refused:

      * a UTF-8 BOM, left by anything written through ``utf-8-sig``;
      * UTF-16 with a byte-order mark, which is what Windows tooling writes when
        asked for "Unicode" text (``Out-File``, ``Set-Content -Encoding
        Unicode``); the BOM picks the endianness, and without one the encoding
        is guessed at by nobody — that stays a refusal;
      * trailing NUL padding from a fixed-width producer.

    Everything else stays refused, deliberately. In particular a frame holding
    two JSON documents (an NDJSON stream) is refused rather than truncated:
    keeping the first document and dropping the rest would turn a framing bug
    into silent message loss.
    """
    if raw[:2] in _UTF16_BOMS:
        text = raw.decode("utf-16")       # the BOM carries the endianness
    else:
        text = raw.decode("utf-8-sig")    # strips a UTF-8 BOM, or no-op
    return text.rstrip("\x00")            # padding, never part of the document


def document_text(raw: Any) -> str:
    """The text of one document, with the framing tolerance :func:`decode` gives.

    This is the public half of :func:`_json_text`, for the other ingestion
    boundaries. A named pipe is not the only place a legacy writer's framing
    arrives: the HTTP gateway reads request bodies from producers this build
    did not write, and it used to decode them as strict UTF-8, so a body the
    codec repairs was refused there while the *same* document read off a pipe
    parsed fine:

      * a UTF-8 BOM, which PowerShell's ``Out-File`` and .NET's
        ``UTF8Encoding(true)`` prepend by default;
      * UTF-16 with a byte-order mark, what ``Set-Content -Encoding Unicode``
        and ``-Encoding utf8`` on older Windows write;
      * trailing NUL padding from a fixed-width producer.

    Nothing else is guessed at: a UTF-16 document without a byte-order mark is
    refused here (the endianness is not in the bytes), and near-JSON or a text
    holding two documents is refused by the parser that follows, because a
    framing bug must not become silent message loss.

    ``str`` is returned as given. Anything else must be a byte-like frame;
    a body that is not decodable text raises :class:`WireError`, which keeps
    this function inside the one error type this module promises.
    """
    if isinstance(raw, str):
        return raw
    frame = _as_frame_bytes(raw)
    try:
        return _json_text(frame)
    except UnicodeDecodeError as exc:
        raise WireError(f"cannot decode frame text: {_describe(exc)}") from exc


# -- public ---------------------------------------------------------------
def _as_frame_bytes(raw: Any) -> bytes:
    """Coerce a frame to plain ``bytes`` or refuse it. The one type gate both
    public entry points share, so ``decode`` and ``frame_codec`` cannot disagree
    about what a frame is.

    A bytes/bytearray *subclass* is still input. It can override ``decode`` or
    ``__bytes__`` with anything, and the buffer protocol cannot be overridden
    from Python, so a subclass frame is read from its buffer rather than its
    hooks: measured, ``wire.decode(BoomBytes(b"{}"))`` where the subclass's
    ``decode`` raised ``RuntimeError`` escaped the promised ``WireError``.

    ``memoryview``/``bytearray`` go through the same conversion for one reason:
    ``bytes(obj)`` honours a subclass's ``__bytes__``, ``bytes(memoryview(obj))``
    cannot. Exact ``bytes`` is returned untouched, so the hot path stays copy-free.
    """
    if isinstance(raw, (memoryview, bytearray)):
        return bytes(memoryview(raw))
    if isinstance(raw, bytes):
        return raw if type(raw) is bytes else bytes(memoryview(raw))
    raise WireError(f"frame must be bytes, not {type(raw).__name__}")


def frame_codec(raw: bytes) -> str:
    """Which codec a frame claims to be — without parsing it.

    Type-checked like :func:`decode`: a ``str`` used to fall through the byte
    comparison and be reported as JSON, i.e. the detector quietly disagreed
    with the parser about what it had been handed.
    """
    raw = _as_frame_bytes(raw)
    return CODEC_BINARY if raw[:1] == MAGIC else CODEC_JSON


def encode(msg: Any, *, codec: str = CODEC_AUTO,
           max_bytes: int | None = None) -> bytes:
    """Frame one document. Raises :class:`WireError`, never a bare TypeError.

    "Never" includes the document's own types: ``encode`` walks the caller's
    containers, so a mapping that raises from ``items()``, a ``__int__`` on a
    limit, or a numpy array whose buffer refuses to be copied all surface here as
    :class:`WireError`. ``KeyboardInterrupt``/``SystemExit``/``MemoryError`` are
    re-raised untouched — those are not statements about the document.
    """
    if codec not in CODECS:
        raise WireError(f"unknown codec {codec!r}, expected one of {CODECS}")
    if max_bytes is not None:
        try:
            max_bytes = int(max_bytes)
        except MemoryError:
            raise
        except Exception as exc:  # noqa: BLE001 - a caller-supplied object
            # `len(frame) > "1024"` is a TypeError, a limit of -1 used to
            # surface as the self-contradicting "message is 5 bytes, limit is
            # -1", and a limit object with a hostile ``__int__`` raised its own
            # exception out of the encoder.
            raise WireError(
                f"max_bytes must be an int or None, not {_safe_repr(max_bytes)}"
            ) from exc
        if max_bytes < 0:
            raise WireError(f"max_bytes must be >= 0, not {max_bytes}")
    if codec == CODEC_JSON or (codec == CODEC_AUTO and _msgpack is None):
        frame = _dumps(msg)
    elif codec == CODEC_BINARY:
        frame = MAGIC + _pack(msg)
    else:
        # auto: prefer the binary frame, but fall back to JSON for the few
        # shapes msgpack refuses and JSON accepts (e.g. int dict keys). If both
        # refuse, report both reasons: the JSON one alone blamed the wrong
        # codec for anything the binary header rejected.
        try:
            frame = MAGIC + _pack(msg)
        except WireError as binary_exc:
            try:
                frame = _dumps(msg)
            except WireError as json_exc:
                raise WireError(
                    f"not serialisable in either codec — msgpack: {binary_exc}; "
                    f"json: {json_exc}") from json_exc
    if max_bytes is not None and len(frame) > max_bytes:
        raise WireError(f"message is {len(frame)} bytes, limit is {max_bytes}")
    return frame


def decode(raw: bytes) -> Any:
    """Parse one frame in whichever codec it claims. Raises :class:`WireError`.

    The input is type-checked before it is read: a reader that hands over a
    decoded ``str`` (a text line, a ``mode="r"`` socket), a ``None`` from an
    empty read, or any other non-frame value gets :class:`WireError`. Without
    this guard the fall-through JSON branch raised ``AttributeError`` from
    ``raw.decode()`` — which is not a ``ValueError``, so a caller guarding
    ``except WireError`` missed it and the reader thread died mid-ingest.

    Text frames are read tolerantly (BOM, UTF-16, trailing NUL padding), and
    nothing else is guessed at: see :func:`_json_text`.
    """
    raw = _as_frame_bytes(raw)
    if not raw:
        raise WireError("empty frame")
    if raw[:1] == MAGIC:
        if _msgpack is None:
            raise WireError("binary frame received but msgpack is not installed")
        body = raw[1:]
        if not body:
            # The header byte is a claim that a binary document follows. A torn
            # read or a truncated pipe write leaves the header alone, and the
            # reader should say so instead of blaming MessagePack for being
            # handed nothing.
            raise WireError(
                "bad binary frame: header byte present but the MessagePack "
                "document is missing (truncated frame?)")
        return _unpack(body)
    try:
        return json.loads(_json_text(raw))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        # RecursionError: json.loads walks arrays and objects recursively, so a
        # 4 KB frame of "[[[[..." exhausted the stack — and it is not a
        # ValueError, so a naive guard misses it and kills the reader.
        raise WireError(f"not a JSON message: {exc}") from exc


# -- record streams -------------------------------------------------------
#: Byte-order marks that open a whole *stream*.  A record split has to happen
#: on decoded text — a UTF-16 newline is two bytes, so a byte split cuts the
#: record that contains it in half — so the encoding is decided once, from the
#: stream's first bytes, before any record is cut.
_STREAM_BOMS = (
    (b"\x00\x00\xfe\xff", "utf-32-be"),
    (b"\xff\xfe\x00\x00", "utf-32-le"),
    (b"\xef\xbb\xbf", "utf-8-sig"),
    (b"\xfe\xff", "utf-16-be"),
    (b"\xff\xfe", "utf-16-le"),
)


def _utf16_stream(probe: bytes) -> str | None:
    """Name the UTF-16 dialect of a BOM-less stream, or return ``None``.

    ASCII-heavy UTF-16 pads every other byte with NUL — low bytes for LE, high
    bytes for BE — so the bytes themselves say which dialect wrote them.  This
    is the same rule :mod:`abrasax.safe_io` applies to whole files, so a legacy
    journal read through either module is read as the same text.  Nothing else
    is guessed at: a stream fitting neither pattern is read as UTF-8 and
    refused by name if it is not.
    """
    if len(probe) < 4 or len(probe) % 2:
        return None
    half = len(probe) // 2
    even_nul = sum(1 for i in range(0, len(probe), 2) if probe[i] == 0)
    odd_nul = sum(1 for i in range(1, len(probe), 2) if probe[i] == 0)
    if odd_nul >= 0.3 * half and even_nul <= 0.05 * half:
        return "utf-16-le"
    if even_nul >= 0.3 * half and odd_nul <= 0.05 * half:
        return "utf-16-be"
    return None


def _stream_encoding(probe: bytes) -> str:
    """The codec a stream's own first bytes declare."""
    for bom, enc in _STREAM_BOMS:
        if probe.startswith(bom):
            return enc
    return _utf16_stream(probe) or "utf-8-sig"


def _codec_name(encoding: Any, stream: str) -> str:
    """Resolve a caller's ``encoding=`` now, or refuse it now.

    ``codecs.getincrementaldecoder`` raised ``LookupError`` for a mistyped code
    page and ``TypeError`` for a non-string — neither is a ``WireError``, so a
    reader guarding the stream's one error type lost the stream *and* its
    thread mid-ingest, on an argument it handed over before the first byte was
    read.  Checking here means a bad ``encoding=`` is refused where every other
    bad argument is (the constructor), and the name is kept exactly as given so
    ``stats.encoding`` still reports what the caller asked for.
    """
    if not isinstance(encoding, str):
        raise WireError(
            f"record stream {stream}: encoding must be a codec name, not "
            f"{_safe_repr(encoding)}")
    try:
        codecs.lookup(encoding)
    except (LookupError, TypeError) as exc:
        raise WireError(
            f"record stream {stream}: unknown encoding {encoding!r}: "
            f"{_describe(exc)}") from exc
    return encoding


def _chain_first(head: bytes, rest: Iterable[bytes]) -> Iterator[bytes]:
    """Replay the probe bytes, then the rest of the source."""
    yield head
    yield from rest


@dataclass
class StreamStats:
    """What one :class:`RecordStream` pass accounted for.

    Every record is filed exactly once — yielded (``records``), skipped as
    padding or blank (``blank``), refused for its content (``refused``) or
    abandoned for its size (``oversized``) — so
    ``records + blank + refused + oversized`` is the number of records the
    stream held, and no record can vanish between the counters.

    ``failures`` keeps at most :data:`FAILURE_SAMPLE` examples: a capped sample
    rather than a list that grows with the damage, because a reader that picks
    up a corrupt 200 MB journal must not lose its heap to its own diagnostics.
    """

    records: int = 0
    blank: int = 0
    refused: int = 0
    oversized: int = 0
    bytes_in: int = 0
    encoding: str | None = None
    failures: list[dict] = field(default_factory=list)

    def note(self, line: int, kind: str, detail: str) -> None:
        """Record one refusal, keeping the sample bounded."""
        if len(self.failures) < FAILURE_SAMPLE:
            self.failures.append({"line": line, "kind": kind, "detail": detail})

    def as_dict(self) -> dict:
        """JSON-ready view, for a stats endpoint or a log line."""
        return {
            "ok": True,
            "records": self.records,
            "blank": self.blank,
            "refused": self.refused,
            "oversized": self.oversized,
            "failed": self.refused + self.oversized,
            "bytes_in": self.bytes_in,
            "encoding": self.encoding,
            "failures": [dict(entry) for entry in self.failures],
            "failures_shown": len(self.failures),
        }

    def __str__(self) -> str:
        return (f"{self.records} record(s), {self.refused} refused, "
                f"{self.oversized} oversized, {self.blank} blank, "
                f"{self.bytes_in} byte(s) in")


class RecordStream:
    """Read a legacy record stream one document at a time, bounded and total.

    A *record stream* is the shape journals, log files and socket lines have:
    one document per record.  The file may have been written by tooling this
    build did not write, and the reader has to survive it without losing the
    good records or growing a buffer to hold the bad ones.

    Contract
    --------
    * **A document fault costs that record only.**  Each record is decoded with
      :func:`decode`, so it gets the framing tolerance a frame gets — a UTF-8
      BOM, a trailing NUL from a fixed-width writer, a binary MessagePack
      record — and a record that still will not parse is counted in
      ``stats.refused`` with a sample of the reason while the stream goes on.
    * **A null record is refused, not yielded.**  ``null`` is a legal document
      in both codecs and :func:`decode` returns ``None`` for it, but no key can
      be read from a null: yielding it moved the failure into the consumer, one
      call later and without the line number that would have named the writer.
      One null line from a crashed journal writer used to take the whole ingest
      loop down. It is counted in ``stats.refused`` (sample ``kind`` ``"null"``)
      and the stream goes on.
    * **Memory is bounded by ``max_record``, not by the input.**  A record that
      reaches the limit before its terminator is refused unread (``oversized``)
      and skipped to the next record boundary: an append-only journal that
      picks up one enormous line must not cost the reader its heap.
    * **A source fault is raised, not counted.**  A socket that died is not a
      bad document, and a reader that swallowed it would spin forever.  It is
      raised as :class:`WireError`, so a caller's one guard still catches it.
    * **Nothing else escapes.**  ``KeyboardInterrupt``, ``SystemExit`` and
      ``MemoryError`` are process signals, not statements about the stream, and
      pass through untouched.

    Near-JSON is *not* repaired here.  ``{'a': 1,}`` is a refusal — record
    framing is this module's job, and deciding that a document means something
    other than what it says is :mod:`abrasax.safe_io`'s, which owns that policy
    for whole files.

    Parameters
    ----------
    source:
        ``bytes``/``str`` (one whole stream), a file-like object with
        ``read(size)``, or any iterable of ``bytes``/``str`` chunks in
        arbitrary sizes — a socket, ``iter(lambda: fh.read(4096), b"")``, a
        list of frames.  Chunk boundaries are never record boundaries, except
        in ``frames`` mode where each chunk *is* one record.
    mode:
        ``"lines"`` (default) splits on newlines after decoding, so CRLF, a
        final record with no terminator, and a UTF-16 line break all work.
        ``"frames"`` treats each chunk as one already-framed document — the
        mode for a pipe of MessagePack frames, where a newline is just data.
    max_record:
        Longest single record held in memory.  Defaults to
        :data:`MAX_RECORD_BYTES`.
    stats:
        A :class:`StreamStats` to fill, so a caller that polls a counter while
        the stream runs and one that reads the numbers afterwards share one
        object.
    encoding:
        Force the stream codec.  Needed only for a legacy code page (cp1252
        from a Windows tool); otherwise it is read from the stream's own BOM or
        UTF-16 byte pattern.  A name that is not a codec is refused here, as a
        :class:`WireError`, rather than raising ``LookupError`` from the decoder
        factory on the first record.
    name:
        How this stream is named in a refusal.

    Usage
    -----
    ::

        stats = wire.StreamStats()
        for record in wire.iter_records(open(path, "rb"), stats=stats):
            handle(record)
        if stats.failed:
            log.warning("journal needed repair: %s", stats)
    """

    def __init__(self, source: Any, *, mode: str = "lines",
                 max_record: int = MAX_RECORD_BYTES,
                 stats: StreamStats | None = None,
                 encoding: str | None = None,
                 name: str = "<stream>") -> None:
        if mode not in ("lines", "frames"):
            raise WireError(
                f"unknown mode {mode!r}, expected 'lines' or 'frames'")
        if (isinstance(max_record, bool) or not isinstance(max_record, int)
                or max_record < 1):
            raise WireError(
                f"max_record must be a positive int, not {_safe_repr(max_record)}")
        self.source = source
        self.mode = mode
        self.max_record = max_record
        self.stats = stats if stats is not None else StreamStats()
        self.encoding = (None if encoding is None
                         else _codec_name(encoding, name))
        self.name = name
        self._consumed = False

    def __iter__(self) -> Iterator[Any]:
        return self.records()

    # -- source ----------------------------------------------------------- #
    def _chunks(self) -> Iterator[Any]:
        source = self.source
        if isinstance(source, (bytes, bytearray, memoryview, str)):
            yield source
            return
        read = getattr(source, "read", None)
        if callable(read):
            while True:
                chunk = read(65536)
                if not chunk:
                    return
                yield chunk
        yield from source

    def _source_chunks(self) -> Iterator[Any]:
        """Yield the source's chunks, naming an I/O failure as this stream's."""
        try:
            yield from self._chunks()
        except (KeyboardInterrupt, SystemExit, MemoryError, WireError):
            raise
        except Exception as exc:  # noqa: BLE001 - the source, not the document
            raise WireError(
                f"record stream {self.name}: reading the source failed: "
                f"{_describe(exc)}") from exc

    def _as_bytes(self, chunk: Any) -> bytes:
        """Coerce one chunk to bytes, or refuse the stream's *shape*."""
        if isinstance(chunk, str):
            try:
                return chunk.encode("utf-8")
            except UnicodeEncodeError as exc:
                raise WireError(
                    f"record stream {self.name}: text chunk is not encodable "
                    f"as UTF-8: {_describe(exc)}") from exc
        if isinstance(chunk, (bytes, bytearray, memoryview)):
            return bytes(memoryview(chunk))
        raise WireError(
            f"record stream {self.name}: chunks must be bytes or str, not "
            f"{type(chunk).__name__}")

    def _byte_chunks(self, chunks: Iterable[Any]) -> Iterator[bytes]:
        for chunk in chunks:
            raw = self._as_bytes(chunk)
            self.stats.bytes_in += len(raw)
            yield raw

    # -- public ----------------------------------------------------------- #
    def records(self) -> Iterator[Any]:
        """Yield each document the stream holds; data faults are counted.

        One pass: the source may be a socket, and a stream cannot be replayed.
        A second call raises rather than returning a plausible empty stream,
        which would look like an empty journal.
        """
        if self._consumed:
            raise WireError(
                f"record stream {self.name}: a stream is read once, not "
                "replayed (collect the records if you need two passes)")
        self._consumed = True
        chunks = self._byte_chunks(self._source_chunks())
        if self.mode == "frames":
            yield from self._frame_records(chunks)
            return
        # Enough bytes to decide the encoding before any record is cut. The
        # probe is replayed to the reader in full, so nothing is skipped.
        probe = bytearray()
        for chunk in chunks:
            probe += chunk
            if len(probe) >= 4:
                break
        if not probe:
            return
        encoding = self.encoding or _stream_encoding(bytes(probe[:4]))
        self.stats.encoding = encoding
        yield from self._line_records(_chain_first(bytes(probe), chunks),
                                      encoding)

    # -- internals -------------------------------------------------------- #
    def _too_big(self, line: int, size: int) -> None:
        self.stats.oversized += 1
        self.stats.note(
            line, "oversized",
            f"record is {size} characters, limit is {self.max_record}")

    def _null_record(self, line: int, where: str) -> None:
        """Refuse a record whose document is null.

        ``null``/``nil`` parses in both codecs and is a *document*, so
        :func:`decode` returns ``None`` rather than inventing an error — but it
        is not a message, and this is the layer that hands records to
        consumers. Yielding it put the crash one call later, in code holding no
        line number: a journal that picked up a single ``null`` line from a
        crashed writer took the ingest loop down where a bad line had never
        stopped it before. Counted exactly like any other refusal, so the
        stream continues and the diagnostics name the record.
        """
        self.stats.refused += 1
        self.stats.note(
            line, "null",
            f"{where} decoded to null (JSON null / MessagePack nil); "
            "a record must be a document, not the absence of one")

    def _line_records(self, chunks: Iterable[bytes],
                      encoding: str) -> Iterator[Any]:
        # The constructor already resolved a caller-supplied ``encoding=``, but
        # this is also reachable with an encoding the stream detected itself and
        # with an attribute assigned after construction, so the lookup stays
        # guarded: a lookup failure must surface as this module's error type.
        try:
            decoder = codecs.getincrementaldecoder(encoding)("strict")
        except (LookupError, TypeError) as exc:
            raise WireError(
                f"record stream {self.name}: encoding {_safe_repr(encoding)} "
                f"cannot be decoded: {_describe(exc)}") from exc
        pending = ""
        discarding = False
        line = 0
        for chunk in chunks:
            try:
                piece = decoder.decode(chunk)
            except UnicodeDecodeError as exc:
                # A stream that is not text in the codec it declared cannot be
                # split into records: reporting a line number here would be a
                # guess about a boundary this reader cannot see. Refusing the
                # stream, with the byte that failed, is the honest answer.
                raise WireError(
                    f"record stream {self.name} is not {encoding} text "
                    f"(failed near byte {self.stats.bytes_in}): "
                    f"{_describe(exc)}; pass encoding=... for a legacy code "
                    "page") from exc
            pending += piece
            while True:
                cut = pending.find("\n")
                if cut < 0:
                    break
                record, pending = pending[:cut], pending[cut + 1:]
                line += 1
                if discarding:
                    # The newline that ends an over-long record. It was counted
                    # when it passed the limit; this boundary is consumed, not
                    # reported a second time.
                    discarding = False
                    continue
                if len(record) > self.max_record:
                    self._too_big(line, len(record))
                    continue
                yield from self._emit_text(record, line)
            if len(pending) > self.max_record:
                if not discarding:
                    self._too_big(line + 1, len(pending))
                    discarding = True
                # Drop what was buffered: the record is already refused, and
                # holding it is exactly the heap growth the bound prevents.
                pending = ""
        try:
            pending += decoder.decode(b"", final=True)
        except UnicodeDecodeError as exc:
            raise WireError(
                f"record stream {self.name}: truncated {encoding} sequence at "
                f"the end of the stream: {_describe(exc)}") from exc
        if pending and not discarding:
            line += 1
            if len(pending) > self.max_record:
                self._too_big(line, len(pending))
            else:
                yield from self._emit_text(pending, line)

    def _emit_text(self, raw: str, line: int) -> Iterator[Any]:
        record = raw.strip("\x00").strip()
        if record[:1] == "\ufeff":
            record = record[1:]
        if not record:
            self.stats.blank += 1
            return
        try:
            frame = record.encode("utf-8")
        except UnicodeEncodeError as exc:
            self.stats.refused += 1
            self.stats.note(line, "refused",
                            f"not UTF-8 encodable: {_describe(exc)}")
            return
        try:
            doc = decode(frame)
        except WireError as exc:
            self.stats.refused += 1
            self.stats.note(line, "refused", _describe(exc))
            return
        if doc is None:
            self._null_record(line, "record")
            return
        self.stats.records += 1
        yield doc

    def _frame_records(self, chunks: Iterable[bytes]) -> Iterator[Any]:
        for index, raw in enumerate(chunks, 1):
            # A frame is not text: its bytes are the document, and NUL/whitespace
            # are legal payload (``msgpack`` writes a small int 0 as 0x00).
            # Only a frame that is *entirely* padding is skipped, never trimmed.
            if not raw or not raw.strip(b" \t\r\n\x00"):
                self.stats.blank += 1
                continue
            if len(raw) > self.max_record:
                self._too_big(index, len(raw))
                continue
            try:
                doc = decode(raw)
            except WireError as exc:
                self.stats.refused += 1
                self.stats.note(index, "refused", _describe(exc))
                continue
            if doc is None:
                self._null_record(index, "frame")
                continue
            self.stats.records += 1
            yield doc


def iter_records(source: Any, *, mode: str = "lines",
                 max_record: int = MAX_RECORD_BYTES,
                 stats: StreamStats | None = None,
                 encoding: str | None = None,
                 name: str = "<stream>") -> Iterator[Any]:
    """Yield each document in a record stream; data faults are counted.

    The generator form of :class:`RecordStream`, for the common case.  Pass a
    :class:`StreamStats` in ``stats`` to see afterwards what was refused and
    why; the stream's own errors are raised as :class:`WireError`.
    """
    yield from RecordStream(source, mode=mode, max_record=max_record,
                            stats=stats, encoding=encoding,
                            name=name).records()
