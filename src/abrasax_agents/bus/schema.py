"""abrasax_agents.bus.schema — total schema conformance for incoming request documents.

Why this exists
---------------
:mod:`abrasax_agents.bus.wire` is total about *frames*: a malformed byte string is a
``WireError``, never a dead reader. :mod:`abrasax_agents.bus.ipc` then hands the decoded
document to a handler. That document can parse perfectly and still not be the
document the handler was written for:

  * ``{"op": 5}`` — the right key, the wrong type; the handler's
    ``payload.get("op") == "ping"`` silently takes the wrong branch;
  * ``{1: "ping"}`` — MessagePack decodes non-string keys (``strict_map_key``
    is off so binary peers can use int keys), and any ``payload["op"]`` lookup
    now misses for a reason nothing downstream can see;
  * a document nested or padded far past what a control message needs, which
    the handler then walks or copies on the request thread;
  * a field the producer renamed, so a required value is simply absent and the
    handler raises ``KeyError`` from inside application code — reported to the
    peer as ``KeyError: 'text'``, i.e. the server's internals rather than the
    one thing the peer can act on.

Parsing robustness cannot fix any of these: they are *well-formed*. What is
needed is a conformance layer that names the deviation in terms of the request
format and refuses the document before application code runs.

The contract
------------
``conform(document, schema)`` returns a :class:`Conformed` (the document the
handler should receive, plus a diagnostics record of every repair) or raises
:class:`SchemaError` carrying every deviation it found, bounded by
``max_deviations`` and named by JSON path (``$.messages[0].role``).

It is **total**: for any input — a non-mapping, non-string keys, a cyclic
hand-built container, a dict subclass whose ``items()`` raises, nesting past
the interpreter's stack — the failure is a :class:`SchemaError` and nothing
else. This mirrors the rule :mod:`abrasax.sensor_event` states for sensor
events, applied to the request envelope that the IPC bus accepts.

It is **honest**: nothing is coerced. ``"5"`` is not ``5``, ``True`` is not
``1`` (``bool`` is an ``int`` subclass, so that distinction is made
explicitly), and ``NaN``/``Infinity`` — which Python's ``json`` accepts even
though JSON does not define them — are refused for numeric fields. A repair is
only ever a *default the schema declares* or a *drop the unknown-key policy
asks for*, and both are recorded in ``diagnostics`` so a reader can tell a
canonical request from a repaired one.

It is **explicit about nulls**. ``null`` is legal wire data, and a null where a
declared structure was expected (``kind`` ``"mapping"`` or ``"list"``) passed
every check and reached the handler, which raised on the next attribute access
with nothing to point at — the failure moved from the wire contract into
application code. Such a null is now a ``null`` deviation at its own path
(``$.messages[2].role``) unless the field declares ``allow_nulls=True``. A
top-level null is unchanged: refused on a required field, "not supplied" on an
optional one.

It can **fall back to a declared structure**. A per-field ``default`` only helps
when the field is absent; it cannot rescue a document that is not a mapping, one
whose ``op`` is the wrong type, or one outside the bounds — the refusal used to
be the only outcome, so a high-throughput consumer had to choose between dying
and dropping the record. ``RequestSchema(fallback={...})`` declares one document
the schema itself vouches for (it is conformed at construction, so a broken
fallback is a bug in the schema, not a surprise under load), and
``conform(document, schema, on_deviation="default")`` returns a fresh copy of it
instead of raising. Nothing is hidden: ``diagnostics["fallback"]`` says the
document is the schema's, and every deviation that caused it is recorded. A
schema that declares no fallback still raises — falling back to nothing is not a
repair.

It is **cheap on the path it guards**. Two things are done so the check does not
cost what it protects: paths are deferred (a ``(parent, kind, key)`` node built
while walking, rendered only when a deviation names it — a conformant document
never pays for the string), and each schema is flattened once at construction
into plain tuples, because a frozen dataclass read goes through a generated
``__getattribute__`` and a request thread reads six of them per declared field
per document. ``tools/bench_schema.py`` measures both numbers on this box.

The original document is never mutated: repairs are applied to a shallow copy.
Nested containers are shared, and since nothing nested is modified, that is
safe — the layer inspects, it does not rewrite.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Iterator

__all__ = [
    "KINDS",
    "UNKNOWN_POLICIES",
    "DEVIATION_POLICIES",
    "Deviation",
    "SchemaError",
    "Field",
    "RequestSchema",
    "Conformed",
    "conform",
]

#: Value kinds a field may declare. Named rather than taken from ``type`` so a
#: schema reads as a wire contract (what the peer sends), not as Python classes
#: that a decoded document is not actually made of.
KINDS = ("str", "int", "number", "bool", "mapping", "list", "any")

#: What to do with a key the schema does not declare.
#:   report — keep it and record it (forward compatible, visible)
#:   ignore — drop it and record it (strict payloads, still visible)
#:   reject — refuse the document
UNKNOWN_POLICIES = ("report", "ignore", "reject")

#: What a caller may do with a document that deviates.
#:   raise   — refuse it, naming every deviation (the default)
#:   default — hand the caller the schema's declared fallback structure and
#:             record the deviations that caused the fallback
#: A caller's choice, not part of the wire contract: the same schema can be
#: strict on a control pipe and forgiving in a high-throughput ingest loop.
DEVIATION_POLICIES = ("raise", "default")

_MISSING = object()


def _typename(value: Any) -> str:
    """A short, safe name for whatever arrived — never raises, never leaks repr."""
    try:
        return type(value).__name__
    except Exception:  # noqa: BLE001 - a hostile __class__ must not escape
        return "<unknown>"


def _describe(value: Any, limit: int = 60) -> str:
    """One bounded line describing a value, for the deviation record."""
    name = _typename(value)
    try:
        if isinstance(value, (str, int, float, bool)) or value is None:
            text = repr(value)
        else:
            text = name
    except Exception:  # noqa: BLE001 - a hostile __repr__ must not escape
        text = name
    if len(text) > limit:
        text = text[: limit - 1] + "\u2026"
    return f"{name} {text}" if text != name else name


def _finite(value: Any) -> bool:
    """True for a real number json/msgpack can carry; a huge int is not one."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except (OverflowError, ValueError):
        # math.isfinite(int) raises OverflowError for an integer too large for
        # a float. That is a number no consumer can use, so it is not finite.
        return False


def _matches(value: Any, kind: str) -> bool:
    if kind == "any":
        return True
    if kind == "str":
        return isinstance(value, str)
    if kind == "int":
        # bool is an int subclass; a flag is not an integer field.
        return isinstance(value, int) and not isinstance(value, bool)
    if kind == "number":
        return _finite(value)
    if kind == "bool":
        return isinstance(value, bool)
    if kind == "mapping":
        return isinstance(value, dict)
    if kind == "list":
        return isinstance(value, list)
    return False


@dataclass(frozen=True)
class Deviation:
    """One way a document failed to match its schema."""

    path: str
    problem: str          # document | missing | null | type | enum | range | length | unknown-key
    expected: str
    got: str

    def to_dict(self) -> dict:
        return {"path": self.path, "problem": self.problem,
                "expected": self.expected, "got": self.got}

    def __str__(self) -> str:
        return f"{self.path} {self.problem}: expected {self.expected}, got {self.got}"


class SchemaError(ValueError):
    """A request document did not conform to its schema.

    Carries every deviation found (bounded), not just the first, so a peer can
    correct its document in one round-trip instead of one field per attempt.
    ``truncated`` is the number of further deviations the schema's budget cut
    off — a document with a thousand problems must not return a thousand
    records, but it must not look like it has ``max_deviations`` either.
    ``to_dict()`` is the refusal body :class:`abrasax_agents.bus.ipc.IpcServer` sends.
    """

    def __init__(self, deviations: Any, *, name: str = "request",
                 truncated: int = 0) -> None:
        if isinstance(deviations, Deviation):
            deviations = [deviations]
        elif isinstance(deviations, str):
            # A validator that only has a sentence to report (see
            # IpcServer._conform) must not have it split into characters.
            deviations = [Deviation("$", "document", "a conformant document",
                                    deviations)]
        self.deviations = tuple(deviations) or (
            Deviation("$", "document", "a valid document", "nothing"),)
        self.name = name
        self.truncated = max(0, int(truncated))
        first = self.deviations[0]
        more = len(self.deviations) - 1 + self.truncated
        extra = f" (+{more} more)" if more else ""
        super().__init__(f"{name}: {first}{extra}")

    def to_dict(self) -> dict:
        return {
            "ok": False,
            "code": "schema_error",
            "error": str(self),
            "schema": self.name,
            "truncated": self.truncated,
            "deviations": [d.to_dict() for d in self.deviations],
        }


@dataclass(frozen=True)
class Field:
    """One declared field of a request document.

    ``required`` means the key must be present and not ``null``. An optional
    field may be present with ``null`` — that is the documented spelling of
    "not supplied" — and if ``default`` is declared the default is substituted
    and recorded. ``required`` together with ``default`` is a contradiction and
    is refused when the schema is built, not when a request arrives.

    ``allow_nulls`` applies to a field declared ``mapping`` or ``list``. By
    default a null *inside* that structure is refused at its own path
    (``$.messages[2].role``), because a null there is not a node of the shape
    the field declared, and every consumer of a complex message reaches it one
    attribute access later — where the failure has no path and no line. Set it
    only for a protocol that really spells "absent" as null at that depth.
    """

    name: str
    kind: str = "any"
    required: bool = False
    default: Any = _MISSING
    enum: tuple = ()
    minimum: float | None = None
    maximum: float | None = None
    max_length: int | None = None
    allow_nulls: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name:
            raise ValueError("Field.name must be a non-empty string")
        if self.kind not in KINDS:
            raise ValueError(
                f"Field({self.name!r}): kind must be one of {KINDS}, "
                f"not {self.kind!r}")
        if not isinstance(self.allow_nulls, bool):
            # `allow_nulls=1` would silently enable the opt-out, and a truthy
            # object would enable it for a reason nobody reading the schema can
            # see. The declaration is meant to be read, so it must be a bool.
            raise ValueError(
                f"Field({self.name!r}): allow_nulls must be a bool, "
                f"not {_typename(self.allow_nulls)}")
        if self.required and self.default is not _MISSING:
            raise ValueError(
                f"Field({self.name!r}): a required field cannot have a "
                f"default — one of the two is wrong")
        if self.enum and not isinstance(self.enum, tuple):
            raise ValueError(
                f"Field({self.name!r}): enum must be a tuple of allowed values")
        if self.default is not _MISSING and isinstance(
                self.default, (dict, list, set, bytearray)):
            # The default is substituted into every conformed document; a
            # mutable one would be handed to every handler as the same object.
            raise ValueError(
                f"Field({self.name!r}): default must be immutable "
                f"(a {_typename(self.default)} would be shared by every request)")
        if self.minimum is not None and self.maximum is not None \
                and self.minimum > self.maximum:
            raise ValueError(
                f"Field({self.name!r}): minimum {self.minimum} is greater "
                f"than maximum {self.maximum}")
        if self.max_length is not None and self.max_length < 0:
            raise ValueError(f"Field({self.name!r}): max_length must be >= 0")


@dataclass(frozen=True)
class _Default:
    """A compiled fallback document.

    Stored as nested tuples so it can live on a frozen schema, be hashed, and
    above all be *immutable*: the fallback is handed to a caller as a new
    document every time (:func:`_thaw`), so one request's edits cannot reach
    the next request's document — the same reason :class:`Field` refuses a
    mutable ``default``.
    """

    shape: tuple


def _freeze(value: Any, path: str, depth: int, schema: "RequestSchema") -> Any:
    """Compile one JSON value of a declared fallback into immutable tuples.

    Only JSON values are accepted, and they are bounded by the schema's own
    limits: a fallback is a wire document the schema promises to stand behind,
    so it must be something the peer could have sent.
    """
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not _finite(value):
            raise ValueError(
                f"fallback {path}: {value!r} is not a finite JSON number")
        return value
    if depth >= schema.max_depth:
        raise ValueError(
            f"fallback {path}: nested deeper than max_depth "
            f"({schema.max_depth})")
    if isinstance(value, dict):
        if len(value) > schema.max_keys:
            raise ValueError(
                f"fallback {path}: {len(value)} keys, more than max_keys "
                f"({schema.max_keys})")
        items = []
        for key, item in value.items():
            if not isinstance(key, str) or not key.strip():
                raise ValueError(
                    f"fallback {path}: keys must be non-empty strings, "
                    f"not {_describe(key)}")
            if len(key) > schema.max_key_chars:
                raise ValueError(
                    f"fallback {path}: key of {len(key)} chars, more than "
                    f"max_key_chars ({schema.max_key_chars})")
            items.append((key, _freeze(item, f"{path}.{key}", depth + 1, schema)))
        return ("dict", tuple(items))
    if isinstance(value, list):
        return ("list", tuple(
            _freeze(item, f"{path}[{index}]", depth + 1, schema)
            for index, item in enumerate(value)))
    raise ValueError(
        f"fallback {path}: {_typename(value)} is not a JSON value a peer "
        f"could have sent")


def _thaw(shape: Any) -> Any:
    """Build a fresh document from a compiled fallback. Never shared."""
    tag = shape[0] if isinstance(shape, tuple) else None
    if tag == "dict":
        return {key: _thaw(item) for key, item in shape[1]}
    if tag == "list":
        return [_thaw(item) for item in shape[1]]
    return shape


def _compile_default(document: Any, schema: "RequestSchema") -> _Default:
    """Compile and vouch for one declared fallback document.

    Validated with the same :func:`conform` a request goes through, so a
    fallback that the schema would refuse is a ``ValueError`` here — at
    construction, where the author is reading — instead of a document that
    looks conformed and is not when the first bad request arrives.
    """
    if not isinstance(document, dict):
        raise ValueError(
            f"RequestSchema({schema.name!r}): fallback must be a mapping, "
            f"not {_typename(document)}")
    try:
        shape = _freeze(document, "$", 0, schema)
    except RecursionError:
        raise ValueError(
            f"RequestSchema({schema.name!r}): fallback is cyclic or nested "
            f"past what can be compiled") from None
    compiled = _Default(shape=shape)
    try:
        conform(_thaw(shape), schema)
    except SchemaError as exc:
        raise ValueError(
            f"RequestSchema({schema.name!r}): fallback does not conform to "
            f"its own schema: {exc}") from None
    return compiled


@dataclass(frozen=True)
class RequestSchema:
    """A declared request format: fields, unknown-key policy, and bounds.

    The bounds are part of the schema because a control request has no honest
    need for a 10 000-key document or 64 levels of nesting — and a bound that
    is checked before the handler runs is the difference between a refusal and
    a request thread that walks an attacker-sized structure.

    ``fallback`` is the one document this schema will stand behind when a
    request cannot be repaired: it is compiled at construction (immutable, and
    conformed against this very schema), and ``conform(..., on_deviation=
    "default")`` hands a caller a fresh copy of it — ``default_document()`` —
    with the deviations that caused the fallback recorded. Declare one where a
    dropped record is worse than a degraded one; leave it ``None`` where a
    request the peer never sent must never reach a handler.
    """

    name: str = "request"
    fields: tuple = ()
    unknown: str = "report"
    max_keys: int = 256
    max_key_chars: int = 256
    max_nodes: int = 65536
    max_depth: int = 64
    max_deviations: int = 16
    fallback: Any = None

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name:
            raise ValueError("RequestSchema.name must be a non-empty string")
        fields = tuple(self.fields)
        for field in fields:
            if not isinstance(field, Field):
                raise ValueError(
                    f"RequestSchema({self.name!r}): fields must be Field "
                    f"instances, not {_typename(field)}")
        names = [f.name for f in fields]
        duplicates = sorted({n for n in names if names.count(n) > 1})
        if duplicates:
            raise ValueError(
                f"RequestSchema({self.name!r}): duplicate field(s) {duplicates}")
        if self.unknown not in UNKNOWN_POLICIES:
            raise ValueError(
                f"RequestSchema({self.name!r}): unknown must be one of "
                f"{UNKNOWN_POLICIES}, not {self.unknown!r}")
        for label in ("max_keys", "max_key_chars", "max_nodes", "max_depth",
                      "max_deviations"):
            value = getattr(self, label)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(
                    f"RequestSchema({self.name!r}): {label} must be a "
                    f"non-negative integer, not {value!r}")
        object.__setattr__(self, "fields", fields)
        # Flattened once per schema, read once per field per document. A
        # frozen dataclass read goes through a generated __getattribute__;
        # conform reads six attributes of every declared field, and the schema
        # is the only part of that loop it can compile once instead of per
        # request. Field objects stay the authoring surface.
        plan = tuple(
            (f.name, f.kind, f.required, f.default, f.enum, f.minimum,
             f.maximum, f.max_length, f.allow_nulls)
            for f in fields)
        object.__setattr__(self, "_plan", plan)
        object.__setattr__(self, "_fieldmap", {entry[0]: entry for entry in plan})
        if self.fallback is not None:
            # Last: _compile_default conforms the fallback with this schema,
            # which reads _plan.
            object.__setattr__(self, "fallback",
                               _compile_default(self.fallback, self))

    @property
    def declared(self) -> tuple:
        return tuple(f.name for f in self.fields)

    def default_document(self) -> dict | None:
        """A fresh copy of the declared fallback, or ``None`` if there is none.

        Fresh on every call, nested containers included: a handler that edits
        the document it was given must not be able to edit the next handler's.
        """
        if self.fallback is None:
            return None
        return _thaw(self.fallback.shape)


@dataclass(frozen=True)
class Conformed:
    """The document a handler should receive, plus what had to be repaired."""

    document: dict
    diagnostics: dict

    def to_dict(self) -> dict:
        return {"document": self.document, "diagnostics": self.diagnostics}


class _Collector:
    """Bounded deviation sink. Beyond the budget it counts, it does not grow."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.deviations: list[Deviation] = []
        self.dropped = 0

    def add(self, path: str, problem: str, expected: str, got: str) -> None:
        if len(self.deviations) < self.limit:
            self.deviations.append(Deviation(path, problem, expected, got))
        else:
            self.dropped += 1

    def __bool__(self) -> bool:
        return bool(self.deviations or self.dropped)


def _key_path(path: str, key: Any) -> str:
    """JSON-path spelling for one key: ``$.a.b``, with quoting when needed."""
    if isinstance(key, str) and key.isidentifier():
        return f"{path}.{key}"
    return f"{path}[{key!r}]"


def _path_text(where: tuple | None) -> str:
    """Render a deferred path node, ``$.messages[2].role``.

    A path node is ``(parent, kind, item)`` with ``kind`` ``"k"`` for a mapping
    key and ``"i"`` for a list index; ``None`` is the document root. The walk
    builds these nodes because a child needs its parent anyway, and renders
    them only when a deviation has to name one. Building the strings eagerly
    cost ~18 formats per conformant document on this box — text nothing read.
    """
    if where is None:
        return "$"
    pieces: list[str] = []
    while where is not None:
        where, kind, item = where
        if kind == "k":
            pieces.append(f".{item}" if isinstance(item, str)
                          and item.isidentifier() else f"[{item!r}]")
        else:
            pieces.append(f"[{item}]")
    pieces.reverse()
    return "$" + "".join(pieces)


def _null_paths(value: Any, where: tuple | None) -> Iterator[str]:
    """Yield the JSON path of every ``None`` inside one declared structure.

    Iterative, like :func:`_walk`, and only ever called on a document ``_walk``
    has already accepted — so the structure is acyclic and inside the node
    bound, and this walk cannot exhaust the stack or run away.

    Nulls are found by identity, never by truthiness: ``0``, ``""`` and
    ``False`` are values a complex message legitimately carries, and refusing
    them would be a different and wrong check. A path is ``$.messages[2].role``,
    the same spelling :class:`Deviation` uses everywhere else, so the peer can
    go straight to the node that is absent. Paths are deferred here too, so a
    structure with no nulls is walked without a single format call.
    """
    stack: list[tuple[Any, tuple | None]] = [(value, where)]
    while stack:
        node, at = stack.pop()
        if node is None:
            yield _path_text(at)
            continue
        if isinstance(node, dict):
            for key, item in node.items():
                stack.append((item, (at, "k", key)))
        elif isinstance(node, list):
            for index, item in enumerate(node):
                stack.append((item, (at, "i", index)))


def _walk(document: Any, schema: RequestSchema,
          out: _Collector) -> dict | None:
    """Iteratively check the document's structure against the schema bounds.

    Returns the mapping when the structure is inside the bounds (or ``None``
    after recording why it is not). Iterative on purpose: a recursive walk over
    a hostile 20 000-deep document raises ``RecursionError`` instead of
    reporting a deviation, which is the failure mode this module exists to
    remove. ``active`` holds the ids on the current path, so a cyclic hand-built
    container is a deviation and not a hang; a shared (DAG) reference is not on
    the path twice and is not flagged. Each frame carries a path *node* (see
    :func:`_path_text`) rather than a string, so the walk renders a path only
    for the deviations it actually reports.
    """
    if not isinstance(document, dict):
        out.add("$", "document", "a JSON object", _describe(document))
        return None

    active: set[int] = set()
    nodes = 0
    stack: list[tuple[Any, tuple | None, int, bool]] = [(document, None, 0, False)]
    while stack:
        node, where, depth, leaving = stack.pop()
        if leaving:
            active.discard(id(node))
            continue
        nodes += 1
        if nodes > schema.max_nodes:
            out.add(_path_text(where), "bounds",
                    f"at most {schema.max_nodes} nodes",
                    f"more than {schema.max_nodes} nodes")
            return None
        if depth > schema.max_depth:
            out.add(_path_text(where), "bounds",
                    f"nesting at most {schema.max_depth} levels",
                    f"nesting {depth} levels")
            return None
        if isinstance(node, dict):
            if id(node) in active:
                out.add(_path_text(where), "bounds", "an acyclic document",
                        "a cycle")
                return None
            if len(node) > schema.max_keys:
                out.add(_path_text(where), "bounds",
                        f"at most {schema.max_keys} keys", f"{len(node)} keys")
                return None
            active.add(id(node))
            stack.append((node, where, depth, True))
            for key, value in node.items():
                if not isinstance(key, str):
                    # MessagePack maps decode int keys; a JSON object cannot
                    # have them. The document is well-formed and unusable.
                    out.add(_path_text((where, "k", key)), "type",
                            "a string key", _describe(key))
                    continue
                if not key.strip():
                    out.add(_path_text((where, "k", key)), "type",
                            "a non-empty key", _describe(key))
                    continue
                if len(key) > schema.max_key_chars:
                    out.add(_path_text((where, "k", key)), "length",
                            f"a key of at most {schema.max_key_chars} chars",
                            f"{len(key)} chars")
                    continue
                stack.append((value, (where, "k", key), depth + 1, False))
        elif isinstance(node, list):
            if id(node) in active:
                out.add(_path_text(where), "bounds", "an acyclic document",
                        "a cycle")
                return None
            active.add(id(node))
            stack.append((node, where, depth, True))
            for index, value in enumerate(node):
                stack.append((value, (where, "i", index), depth + 1, False))
    return document


def _check_field(field: tuple, value: Any) -> Deviation | None:
    """Type-then-value check for one present field. ``None`` means conformant.

    ``field`` is a compiled plan entry (see ``RequestSchema.__post_init__``),
    not a :class:`Field`: the hot loop reads it six times per document and a
    frozen dataclass read is the slowest thing it could do.
    """
    name, kind, _required, _default, enum, minimum, maximum, max_length, \
        _allow_nulls = field
    path = f"$.{name}"
    if not _matches(value, kind):
        expected = kind if kind != "any" else "any value"
        if kind == "number" and isinstance(value, (int, float)) \
                and not isinstance(value, bool):
            expected = "a finite number"
        return Deviation(path, "type", expected, _describe(value))
    if enum and value not in enum:
        return Deviation(path, "enum", f"one of {enum}", _describe(value))
    numeric = isinstance(value, (int, float)) and not isinstance(value, bool)
    if minimum is not None and numeric and value < minimum:
        return Deviation(path, "range", f">= {minimum}", _describe(value))
    if maximum is not None and numeric and value > maximum:
        return Deviation(path, "range", f"<= {maximum}", _describe(value))
    if max_length is not None and isinstance(value, (str, list)) \
            and len(value) > max_length:
        return Deviation(path, "length", f"at most {max_length} items",
                         f"{len(value)} items")
    return None


def conform(document: Any, schema: RequestSchema, *,
            on_deviation: str = "raise") -> Conformed:
    """Check ``document`` against ``schema``; return it repaired or raise.

    Raises :class:`SchemaError` — never ``KeyError``, ``TypeError``,
    ``AttributeError`` or ``RecursionError`` — so a caller can guard one
    exception and answer the peer instead of losing the request thread.

    ``on_deviation="default"`` trades that refusal for the schema's declared
    ``fallback`` structure: the returned document is then a fresh copy of the
    fallback, and ``diagnostics`` names every deviation that caused it
    (``{"fallback": ..., "deviations": [...], "truncated": n}``) so a reader can
    never mistake it for the peer's document. A schema that declares no
    fallback still raises: there is no structure to degrade to, and inventing
    an empty one would be the silent repair this module exists to prevent.
    """
    if not isinstance(schema, RequestSchema):
        raise TypeError(f"schema must be a RequestSchema, not {_typename(schema)}")
    if on_deviation not in DEVIATION_POLICIES:
        # A typo here would otherwise look like a document deviation on the
        # first request instead of a bug on the line that made it.
        raise ValueError(
            f"on_deviation must be one of {DEVIATION_POLICIES}, "
            f"not {on_deviation!r}")
    try:
        return _conform_strict(document, schema)
    except SchemaError as exc:
        fallback = getattr(schema, "fallback", None)
        if on_deviation == "raise" or fallback is None:
            raise
        return Conformed(
            document=_thaw(fallback.shape),
            diagnostics={
                "fallback": "declared default",
                "deviations": [d.to_dict() for d in exc.deviations],
                "truncated": exc.truncated,
            })


def _conform_strict(document: Any, schema: RequestSchema) -> Conformed:
    """The whole conformance check. Raises :class:`SchemaError` on a deviation."""
    out = _Collector(schema.max_deviations)
    repaired: dict = {}
    diagnostics: dict = {}
    # A schema deep-copied or pickled through something that bypassed
    # __post_init__ has no compiled plan; rebuild it rather than fail on an
    # attribute the check does not actually depend on.
    plan = getattr(schema, "_plan", None)
    if plan is None:
        plan = tuple(
            (f.name, f.kind, f.required, f.default, f.enum, f.minimum,
             f.maximum, f.max_length, f.allow_nulls)
            for f in schema.fields)
    try:
        document = _walk(document, schema, out)
        if document is None or out:
            # Nothing downstream can repair a structure that is outside the
            # bounds, so the refusal is returned here with every recorded
            # deviation rather than one per field.
            raise SchemaError(out.deviations, name=schema.name,
                              truncated=out.dropped)

        declared = getattr(schema, "_fieldmap", None)
        if declared is None:
            declared = {entry[0]: entry for entry in plan}
        defaulted: list[str] = []
        unknown: list[str] = []
        dropped: list[str] = []

        for field in plan:
            name, kind, required, default, _enum, _min, _max, _max_len, \
                allow_nulls = field
            if name not in document:
                if required:
                    out.add(f"$.{name}", "missing", "a value", "absent")
                elif default is not _MISSING:
                    repaired[name] = default
                    defaulted.append(name)
                continue
            value = document[name]
            if value is None:
                # null on an optional field is "not supplied"; on a required
                # field there is no value to substitute, so it is refused.
                if required:
                    out.add(f"$.{name}", "null", "a value", "null")
                elif default is not _MISSING:
                    repaired[name] = default
                    defaulted.append(name)
                else:
                    repaired[name] = None
                continue
            problem = _check_field(field, value)
            if problem is not None:
                out.add(problem.path, problem.problem, problem.expected,
                        problem.got)
                continue
            if kind in ("mapping", "list") and not allow_nulls:
                # A null deeper in a complex field is the same failure as a
                # wrong-typed top-level field, one level down: it reached the
                # handler intact, and the handler raised on it with no path to
                # report. Named here, at the node that is null, while the
                # repair is still possible. Only declared structures are
                # walked — a field declared "any" has no declared shape to
                # hold a value to.
                for at in _null_paths(value, (None, "k", name)):
                    out.add(at, "null", "a value", "null")
            repaired[name] = value

        for key, value in document.items():
            if key in declared:
                continue
            if schema.unknown == "reject":
                out.add(_key_path("$", key), "unknown-key",
                        "a declared field" if declared else "no keys",
                        _describe(key))
            elif schema.unknown == "ignore":
                dropped.append(key)
            else:                                  # report
                repaired[key] = value
                unknown.append(key)

        if out:
            raise SchemaError(out.deviations, name=schema.name,
                              truncated=out.dropped)
    except SchemaError:
        raise
    except RecursionError:
        # _walk is iterative and conform does not recurse; this can only come
        # from a hostile object's own dunder doing recursion. Still ours to
        # classify: the document could not be read.
        raise SchemaError(Deviation("$", "document", "a readable document",
                                    "nesting too deep to inspect"),
                          name=schema.name) from None
    except Exception as exc:  # noqa: BLE001 - totality is the contract
        raise SchemaError(Deviation("$", "document", "a readable document",
                                    f"{_typename(exc)}: {exc}"),
                          name=schema.name) from exc

    if defaulted:
        diagnostics["defaulted"] = defaulted
    if unknown:
        diagnostics["unknown"] = unknown
    if dropped:
        diagnostics["dropped"] = dropped
    return Conformed(document=repaired, diagnostics=diagnostics)
