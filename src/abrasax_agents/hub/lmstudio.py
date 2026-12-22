"""abrasax_agents.hub.lmstudio — OpenAI-compatible chat against local LM Studio.

Signature-compatible with the original agents_hub client so every importer
(strings brain, sovereign_nexus, Loki) works unchanged.
"""

from __future__ import annotations

import json
import sys

try:  # ABRASAX_JEV
    from abrasax_jev import decide as jev_decide, yesno as jev_yesno  # noqa: F401
except Exception:
    jev_decide = jev_yesno = None


def _auth_headers() -> dict:
    """Bearer header for LM Studio. Env first, then the repo .env.

    LM Studio 0.4+ rejects a tokenless request on loopback and LAN alike; this
    client used to send none, so every call came back empty after a 401.
    """
    import os
    from pathlib import Path
    names = ("LM_STUDIO_API_KEY", "LM_API_KEY", "LMSTUDIO_API_KEY",
             "LM_API_TOKEN")
    token = ""
    for name in names:
        token = (os.environ.get(name) or "").strip()
        if token:
            break
    if not token:
        here = Path(__file__).resolve()
        for parent in here.parents:
            candidate = parent / ".env"
            if not candidate.is_file():
                continue
            try:
                for line in candidate.read_text(encoding="utf-8",
                                                errors="replace").splitlines():
                    key, _, value = line.strip().partition("=")
                    if key.strip() in names and value.strip():
                        token = value.strip().strip("\"'")
                        break
            except OSError:
                pass
            if token:
                break
    return {"Authorization": f"Bearer {token}"} if token else {}


BASE = "http://127.0.0.1:1234/v1"
DEFAULT_MODEL = "gemma-4-e4b-agentic-opus-reasoning-geminicli"


def chat_completion(
    messages,
    model=DEFAULT_MODEL,
    max_tokens=1024,
    temperature=0.7,
    stream=False,
    skip_notebooklm=True,
    thinking_disabled=True,
    **kw,
) -> str:
    """One completion call; returns the assistant text (or a stream of dicts)."""
    import requests

    headers = _auth_headers()

    def _run():
        url = f"{BASE}/chat/completions"
        payload = {
            "model": model,
            "messages": list(messages),
            "max_tokens": int(max_tokens),
            "temperature": float(temperature),
            "stream": bool(stream),
        }
        if thinking_disabled:
            payload["thinking"] = {
                "type": "disabled"
            }  # gemma-4-e4b-agentic-opus-reasoning-geminicli: skip reasoning burn
        try:
            with requests.Session() as sess:
                if stream:
                    with sess.post(url, json=payload, stream=True, timeout=120,
                                   headers=headers) as resp:
                        resp.raise_for_status()
                        for line in resp.iter_lines(decode_unicode=True):
                            if not line or not line.startswith("data:"):
                                continue
                            payload_str = line[5:].strip()
                            if payload_str == "[DONE]":
                                break
                            try:
                                chunk = json.loads(payload_str)
                                delta = chunk["choices"][0]["delta"].get("content", "")
                                yield {"content": delta}
                            except (KeyError, IndexError, ValueError):
                                continue
                else:
                    resp = sess.post(url, json=payload, timeout=120,
                                     headers=headers)
                    resp.raise_for_status()
                    data = resp.json()
                    yield data["choices"][0]["message"]["content"]
        except Exception as ex:
            # Log unexpected exceptions for debugging purposes
            print(f"Unexpected error: {ex}", file=sys.stderr)

    if stream:
        return _run()

    text_parts = []
    for item in _run():
        if isinstance(item, str):
            text_parts.append(item)
        elif isinstance(item, dict):
            text_parts.append(item.get("content", "") or "")
    return "".join(text_parts)
