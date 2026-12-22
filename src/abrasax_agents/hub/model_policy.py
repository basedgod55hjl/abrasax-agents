"""abrasax.autonomy - choose the LLM route from what is actually up, not from hope.

The operator's rule (2026-11-01): "as you get online switch all to local so you
can slowly stop using token and let system come online autonomous". That is a
policy, and it belongs in one place with one state file, not in five call sites.

    local providers up  -> mode "local_only"   (paid providers unreachable)
    no local provider   -> mode "local_first"  (paid allowed, if configured)
    operator override   -> ABRASAX_LLM_MODE=local_only|local_first|auto

The supervisor already probes every service each tick, so it is the writer: it
calls :func:`write` with the ids it saw UP. The router reads that snapshot if it
is fresh and falls back to the config policy if it is not - a stale file must
never be able to pin the system to a provider that has since died.

    python -m abrasax_agents.hub.model_policy            # show the decision
    python -m abrasax_agents.hub.model_policy --json     # machine-readable
    python -m abrasax_agents.hub.model_policy --write    # probe now and write the state file
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

class _NullCall:
    """Stand-in for a latency trace when abrasax.api_latency is not installed."""

    status = 0
    ok = False
    error = ""

    def finish(self) -> None:
        return None


class _NullLatency:
    @staticmethod
    def start(*_args, **_kwargs) -> _NullCall:
        return _NullCall()


try:  # latency tracing is optional here; routing policy must not depend on it
    from . import latency as api_latency
except Exception:  # noqa: BLE001
    api_latency = _NullLatency()

ROOT = Path(__file__).resolve().parents[3]
CFG = Path(os.environ.get("ABRASAX_PROVIDERS_CONFIG") or (ROOT / "config" / "llm" / "providers.json"))
STATE = Path(os.environ.get("ABRASAX_LLM_STATE") or (ROOT / "state" / "llm-mode.json"))
FRESH_S = 180.0

MODES = ("auto", "local_first", "local_only")


def _config() -> dict:
    try:
        return json.loads(CFG.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {"policy": {}, "providers": {}}


def local_ids(cfg: dict | None = None) -> list[str]:
    """Local providers that can actually answer over HTTP.

    `neo` is local:true but is a native adapter with no base_url - it is reached
    only by an explicit model id, so probing it would report a permanent "down"
    that means nothing.
    """
    cfg = cfg or _config()
    return [name for name, prov in (cfg.get("providers") or {}).items()
            if isinstance(prov, dict) and prov.get("local") and prov.get("base_url")]


def paid_ids(cfg: dict | None = None) -> list[str]:
    cfg = cfg or _config()
    return [name for name, prov in (cfg.get("providers") or {}).items()
            if isinstance(prov, dict) and not prov.get("local")
            and prov.get("type") == "openai"]


def probe_local(cfg: dict | None = None, timeout: float = 2.0) -> dict[str, bool]:
    """Is each local provider answering its own /v1/models?"""
    cfg = cfg or _config()
    out: dict[str, bool] = {}
    for name in local_ids(cfg):
        base = (cfg["providers"][name].get("base_url") or "").rstrip("/")
        req = urllib.request.Request(base + "/models")
        key = _key_for(cfg["providers"][name])
        if key:
            req.add_header("Authorization", f"Bearer {key}")
        call = api_latency.start(name, "models", endpoint=base + "/models",
                                 method="GET", timeout=timeout)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                call.status = r.status
                out[name] = r.status == 200
        except urllib.error.HTTPError as exc:
            # 401/403 = the listener answered; auth is a policy decision, and a
            # provider we can talk to is UP. services.py counts it the same way.
            call.status = exc.code
            call.ok = exc.code < 500
            out[name] = exc.code < 500
        except (urllib.error.URLError, OSError) as exc:
            call.error = f"{type(exc).__name__}: {exc}"
            out[name] = False
        finally:
            call.finish()
    return out


def _key_for(prov: dict) -> str | None:
    """The API key from the environment/.env, using the router's own loader."""
    try:
        from . import providers as _router
        keys = _router._api_keys(prov)  # noqa: SLF001 - one loader, one truth
        return keys[0] if keys else None
    except Exception:  # noqa: BLE001
        names = prov.get("api_key_env")
        names = names if isinstance(names, list) else [names] if names else []
        for n in names:
            v = os.environ.get(str(n))
            if v:
                return v
        return None


def mode_for(up_ids, policy: dict | None = None, cfg: dict | None = None) -> str:
    """local_only while any local provider is up; otherwise the configured mode.

    `up_ids` is whatever liveness source the caller trusts (the supervisor's tick
    already has it). Unknown ids are ignored.
    """
    cfg = cfg or _config()
    policy = policy or cfg.get("policy") or {}
    locals_up = [n for n in local_ids(cfg) if n in set(up_ids or ())]
    if locals_up and policy.get("local_switch_when_up", True):
        return "local_only"
    configured = str(policy.get("mode") or "local_first")
    if configured == "auto":
        # "auto" means: never silently spend. Local first, paid only if allowed.
        return "local_first"
    return configured if configured in MODES else "local_first"


def paid_allowed(mode: str, policy: dict | None = None) -> bool:
    policy = policy or (_config().get("policy") or {})
    return mode != "local_only" and bool(policy.get("paid_fallback", False))


def snapshot(up_ids=None, write_state: bool = False) -> dict:
    cfg = _config()
    policy = cfg.get("policy") or {}
    if up_ids is None:
        health = probe_local(cfg)
        up_ids = [k for k, v in health.items() if v]
    else:
        health = {n: n in set(up_ids) for n in local_ids(cfg)}
    mode = mode_for(up_ids, policy, cfg)
    state = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "mode": mode,
        "local": health,
        "local_up": sorted(n for n, v in health.items() if v),
        "paid_allowed": paid_allowed(mode, policy),
        "override_env": os.environ.get("ABRASAX_LLM_MODE") or None,
        "policy_mode": policy.get("mode"),
    }
    if write_state:
        try:
            STATE.parent.mkdir(parents=True, exist_ok=True)
            STATE.write_text(json.dumps(state, indent=2), encoding="utf-8")
        except OSError:
            pass
    return state


BOM = b"\xef\xbb\xbf"


def heal_config(path: Path | None = None) -> bool:
    """Strip a UTF-8 BOM from the provider config. True if it was there.

    The BOM is not ours: nothing in this tree writes one (`json.dumps` + UTF-8
    does not), but PowerShell 5.1 `Set-Content`/`Out-File` does, and more than one
    script in SCRIPTS/automation rewrites this file. A BOM is three invisible
    bytes that made `_config()` raise for every caller, so the runtime removes it
    rather than arguing with the tool that added it.
    """
    path = Path(path or CFG)
    try:
        raw = path.read_bytes()
    except OSError:
        return False
    if not raw.startswith(BOM):
        return False
    try:
        data = json.loads(raw[len(BOM):].decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return False
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="")
    return True


def read(max_age_s: float = FRESH_S) -> dict | None:
    """The supervisor's last decision, if it is fresh. None = caller decides."""
    try:
        data = json.loads(STATE.read_text(encoding="utf-8"))
        stamp = time.mktime(time.strptime(data["ts"], "%Y-%m-%dT%H:%M:%SZ")) \
            - time.timezone
        if time.time() - stamp <= max_age_s:
            return data
    except (OSError, ValueError, KeyError):
        return None
    return None


def effective_mode(cfg: dict | None = None) -> tuple[str, str]:
    """(mode, source) - env override, then fresh state file, then config policy."""
    env = os.environ.get("ABRASAX_LLM_MODE")
    if env in MODES:
        return env, "env"
    state = read()
    if state and state.get("mode") in MODES:
        return str(state["mode"]), "state"
    cfg = cfg or _config()
    policy = cfg.get("policy") or {}
    return mode_for([], policy, cfg), "policy"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="abrasax-agents policy",
                                 description="local-first LLM routing state")
    ap.add_argument("--write", action="store_true", help="probe now and write LOGS/llm-mode.json")
    ap.add_argument("--json", action="store_true", help="machine-readable")
    a = ap.parse_args(argv)
    state = snapshot(write_state=True) if a.write else snapshot()
    if a.json or a.write:
        print(json.dumps(state, indent=2))
    else:
        local = ", ".join(f"{k}={'up' if v else 'down'}"
                          for k, v in state["local"].items()) or "none configured"
        print(f"mode={state['mode']}  paid_allowed={state['paid_allowed']}  {local}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
