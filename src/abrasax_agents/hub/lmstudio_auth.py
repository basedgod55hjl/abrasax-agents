"""abrasax_agents.hub.lmstudio_auth -- one place that knows the LM Studio bearer token.

LM Studio 0.4+ refuses ``/api/v1/models`` and ``/v1/models`` without
``Authorization: Bearer <token>``.  The token lived in ``C:\\abrasax\\.env`` as
``LM_API_KEY`` while the provider config asked for ``LM_STUDIO_API_KEY`` and
every caller resolved nothing, so the server answered::

    invalid_api_key ... none was provided using the Authorization header

This module resolves the token from, in order:

1. an explicit argument (``LM_STUDIO_API_KEY`` in the process environment),
2. any known alias in the process environment,
3. the nearest ``.env`` walking up from this file,
4. ``None`` -- no token, no header, and the request is sent unauthenticated.

The value is never logged.  ``redact()`` exists so an error message can name the
endpoint without carrying the secret into a log file.
"""
from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import urlsplit

__all__ = ["ENV_NAMES", "api_key", "auth_headers", "env_value", "key_for_url",
           "redact", "is_lmstudio_url", "install", "LMSTUDIO_PORT"]

#: Canonical name first; the rest are aliases different callers already use.
ENV_NAMES = ("LM_STUDIO_API_KEY", "LM_API_KEY", "ABRASAX_LM_API_KEY",
             "LMSTUDIO_API_KEY", "ABRASAX_LM_STUDIO_API_KEY")
LMSTUDIO_PORT = 1234

ROOT = Path(__file__).resolve().parents[3]
_ENV_FILE = ROOT / ".env"


def _clean(raw: str | None) -> str | None:
    if raw is None:
        return None
    text = raw.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        text = text[1:-1].strip()
    if not text or text.lower() in {"none", "null", "changeme", "replace-me"}:
        return None
    return text


def _dotenv(path: Path) -> dict[str, str]:
    """Parse ``KEY=value`` lines. No interpolation, no shell, no export lines.

    A malformed line is skipped: one bad entry in a 70-line file must not cost
    the token. ``#`` starts a comment only at the start of a line, because a
    token may legitimately contain ``#``.
    """
    out: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return out
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        name, _, value = stripped.partition("=")
        name = name.strip()
        if name.startswith("export "):
            name = name[7:].strip()
        if not name or not name.replace("_", "").isalnum():
            continue
        out[name] = _clean(value)
    return out


def env_value(name: str, environ: dict | None = None) -> str | None:
    """One variable by exact name: process environment, then ``.env``.

    An explicit ``environ`` mapping is authoritative and exclusive: no file is
    read, because a caller that hands over its own environment is asking a
    question about *that* mapping.
    """
    if environ is not None:
        return _clean(environ.get(name)) or _lookup_ci(environ, name)

    value = _clean(os.environ.get(name))
    if value is not None:
        return value
    dotenv = _dotenv(_ENV_FILE)
    value = _clean(dotenv.get(name))
    if value is not None:
        return value
    return _lookup_ci(dotenv, name)


def _lookup_ci(mapping: dict, name: str) -> str | None:
    """Case-insensitive fallback: a hand-edited .env may use other case."""
    lower = name.lower()
    for key, val in mapping.items():
        if str(key).lower() == lower:
            cleaned = _clean(val)
            if cleaned:
                return cleaned
    return None


def api_key(environ: dict | None = None) -> str | None:
    """The LM Studio token, from the first alias that carries one.

    Resolution is local to this module (process env, then ``.env``) rather than
    delegating to a script elsewhere in the tree: an importer must not mutate
    ``os.environ`` as a side effect, or a test that deletes a variable silently
    gets the value back from a file.
    """
    for name in ENV_NAMES:
        value = env_value(name, environ)
        if value:
            return value
    return None


def auth_headers(token: str | None = None,
                 environ: dict | None = None) -> dict[str, str]:
    """``{"Authorization": "Bearer ..."}`` or ``{}`` when no token is configured."""
    key = _clean(token) or api_key(environ)
    return {"Authorization": f"Bearer {key}"} if key else {}


def is_lmstudio_url(url: str) -> bool:
    """True for the LM Studio port on a local or private address."""
    try:
        parts = urlsplit(url)
        port = parts.port
        host = (parts.hostname or "").lower()
    except ValueError:
        return False
    if port != LMSTUDIO_PORT:
        return False
    return (host in {"localhost", "0.0.0.0", "::1"}
            or host.startswith("127.")
            or host.startswith("192.168.")
            or host.startswith("10.")
            or host.startswith("169.254.")
            or (host.startswith("172.") and 16 <= int(host.split(".")[1] or 0) <= 31))


def key_for_url(url: str, environ: dict | None = None) -> str | None:
    """The token when ``url`` is an LM Studio endpoint, else ``None``.

    A hosted provider must never be handed the local token by accident, so the
    fallback is gated on the endpoint, not applied globally.
    """
    return api_key(environ) if is_lmstudio_url(url) else None


def redact(text: str, token: str | None = None) -> str:
    """Remove the token from a message before it reaches a log."""
    secret = _clean(token) or api_key()
    if not secret:
        return text
    return text.replace(secret, "Bearer <redacted>")


_INSTALLED = False


def install() -> bool:
    """Make every ``urllib.request.urlopen`` to LM Studio carry the token.

    Patching one transport beats editing ninety scripts that each build their
    own request. After ``install()`` a bare ``urlopen("http://127.0.0.1:1234/...")``
    is authenticated, and nothing else changes: the header is added only for an
    LM Studio host:port, never for a cloud provider.

    Limits, stated so nobody assumes more:
    * only ``urllib.request``; a ``requests`` session must set its own header
      (``auth_headers()``);
    * a module that did ``from urllib.request import urlopen`` *before* the
      call to ``install()`` holds its own reference and is not covered;
    * returns False when no token is configured, in which case nothing is
      patched and behaviour is exactly as before.
    """
    global _INSTALLED
    if _INSTALLED:
        return True
    key = api_key()
    if not key:
        return False
    import urllib.request

    original = urllib.request.urlopen
    bearer = f"Bearer {key}"

    def _urlopen(req, *args, **kwargs):
        try:
            url = req.full_url if isinstance(req, urllib.request.Request) else str(req)
            if is_lmstudio_url(url):
                if not isinstance(req, urllib.request.Request):
                    req = urllib.request.Request(url)
                req.add_unredirected_header("Authorization", bearer)
        except Exception:  # noqa: BLE001 - a hook must never break a call
            pass
        return original(req, *args, **kwargs)

    urllib.request.urlopen = _urlopen
    _INSTALLED = True
    return True
