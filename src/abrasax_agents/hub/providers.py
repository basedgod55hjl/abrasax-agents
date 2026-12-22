"""abrasax_agents.hub.providers — the ABRASAX LLM power system.

Routes chat completions across three providers (CONFIG\\llm\\providers.json):

    1. lmstudio  — local GGUF via LM Studio :1234 (default brain)
    2. nvidia    — NVIDIA NIM, 2-key rotation (NVIDIA_API_KEY_1/2)
    3. xpl       — Experiential Labs api.experientiallabs.ai/v1
                   (deepseek-v4.1-flash-uncensored)

    from abrasax_agents.hub.providers import chat, probe
    print(chat("Say ABRASAX ONLINE", route="auto"))
    print(probe())

JEV System One gates provider escalation when jev_gate=True (default):
local-first; on failure JEV decides whether to escalate to the next
provider. Secrets are read from the root .env (fallback:
SOURCE/.env) — nothing is hardcoded here.
"""
from __future__ import annotations

import os

import json
import sys
import threading
import types
from pathlib import Path
from typing import Any, Sequence

import requests

_ROOT = Path(os.environ.get("ABRASAX_ROOT") or (Path(__file__).resolve().parents[3]))
_CFG = _ROOT / "config" / "llm" / "providers.json"
_ENV_CANDIDATES = [_ROOT / ".env", _ROOT / "SOURCE" / ".env", _ROOT / "RUST" / "ABRASAX" / ".env"]
_SOURCE_DIR = _ROOT / "SOURCE"

# ---------------------------------------------------------------------------
# configuration service
# ---------------------------------------------------------------------------
#
# This module is the de facto configuration service of the stack: every caller
# that needs a provider, a base_url or a key asks it. It used to answer by
# re-reading and re-parsing providers.json on *every* chat()/probe() call, and
# other modules (abrasax/mind.py, abrasax/frbug.py) grew their own .env parsers
# because there was no single place to ask. Both are the same defect: no one
# owned the configuration, so the cost and the parsing were duplicated.
#
# The service below owns it: one instance per process, created under a lock,
# cached, and revalidated only when providers.json actually changes on disk.
# The private helpers (_load_env, _config) stay as thin wrappers so every
# existing caller - and every test that monkeypatches them - keeps working.

_REGISTRY_NAME = "_abrasax_llm_config"


def _holder():
    """The process-wide registry, not the module-object-wide one.

    This file is imported as ``abrasax_agents.hub.providers`` only; there is one
    copy of it in the package, so no double registry can form.
    and each spelling gets its own module object with its own globals. A
    singleton parked in a module global would therefore be two singletons -
    one cached config for ``abrasax.llm``, another for ``abrasax.autonomy`` -
    which is exactly the inconsistency a singleton is supposed to remove. The
    registry hangs off sys.modules under a private name so both module objects
    reach the same instance and the same lock.
    """
    mod = sys.modules.get(_REGISTRY_NAME)
    if mod is None or not hasattr(mod, "SERVICES"):
        mod = types.ModuleType(_REGISTRY_NAME)
        mod.SERVICES = {}
        mod.LOCK = threading.RLock()
        sys.modules[_REGISTRY_NAME] = mod
    return mod


class ConfigError(RuntimeError):
    """providers.json is missing, unreadable, or not shaped like a config.

    Distinct from OSError/ValueError so a caller can say "the configuration is
    unavailable" without also swallowing a broken pipe or a bad int somewhere
    else. It is still a RuntimeError, so existing ``except Exception`` paths
    keep treating it as a normal failure.
    """


class ConfigService:
    """Cached, thread-safe access to the tree's LLM configuration.

    Two caches, deliberately invalidated differently:

    * ``.env`` - read once per process. Secrets do not change under a running
      supervisor; a rotation is a restart, which is also the only moment the
      values are allowed to differ between processes.
    * ``providers.json`` - cached, but its identity (mtime+size) is re-checked
      on every access, which is a single stat() instead of a read+parse. The
      model-switch scripts rewrite this file while the router is live, and a
      cache that ignored that would route to a model that is no longer there.

    Nothing here puts a value from .env into a message, a repr or a log line.
    """

    def __init__(self, cfg_path: Path | str | None = None,
                 env_candidates: Sequence[Path | str] | None = None):
        self._lock = threading.RLock()
        self.cfg_path = Path(cfg_path) if cfg_path is not None else _CFG
        self.env_candidates = [Path(p) for p in (env_candidates or _ENV_CANDIDATES)]
        self._env: dict[str, str] | None = None
        self._cfg: dict | None = None
        self._stamp: tuple[int, int] | None = None

    def env(self) -> dict[str, str]:
        """The merged .env, first file wins, read exactly once."""
        with self._lock:
            if self._env is None:
                env: dict[str, str] = {}
                for f in self.env_candidates:
                    try:
                        text = f.read_text(encoding="utf-8", errors="replace")
                    except OSError:  # absent candidate: not an error
                        continue
                    for line in text.splitlines():
                        line = line.strip()
                        if line and not line.startswith("#") and "=" in line:
                            k, v = line.split("=", 1)
                            env.setdefault(k.strip(),
                                           v.strip().strip('"').strip("'"))
                self._env = env
            return self._env

    def config(self) -> dict:
        """providers.json, cached until the file changes on disk."""
        with self._lock:
            try:
                st = self.cfg_path.stat()
            except OSError as exc:
                raise ConfigError(
                    f"providers config unreadable: {self.cfg_path} "
                    f"({type(exc).__name__})") from exc
            stamp = (st.st_mtime_ns, st.st_size)
            if self._cfg is None or stamp != self._stamp:
                try:
                    raw = self.cfg_path.read_text(encoding="utf-8-sig")
                except OSError as exc:
                    raise ConfigError(
                        f"providers config unreadable: {self.cfg_path} "
                        f"({type(exc).__name__})") from exc
                try:
                    data = json.loads(raw)
                except ValueError as exc:
                    raise ConfigError(
                        f"{self.cfg_path} is not valid JSON: {exc}") from exc
                if not isinstance(data, dict) or "providers" not in data:
                    raise ConfigError(
                        f"{self.cfg_path} has no 'providers' mapping")
                self._cfg, self._stamp = data, stamp
            return self._cfg

    def reload(self) -> None:
        """Forget every cached value; the next access re-reads from disk."""
        with self._lock:
            self._env = None
            self._cfg = None
            self._stamp = None


def service(cfg_path: Path | str | None = None,
            env_candidates: Sequence[Path | str] | None = None) -> ConfigService:
    """The process-wide configuration service, created on first use.

    The double-check inside the lock means concurrent first callers (supervisor
    tick, jev server thread, chat) parse the tree once, not once each.
    """
    holder = _holder()
    key = str(Path(cfg_path) if cfg_path is not None else _CFG)
    if key not in holder.SERVICES:
        with holder.LOCK:
            if key not in holder.SERVICES:
                holder.SERVICES[key] = ConfigService(cfg_path, env_candidates)
    return holder.SERVICES[key]


def reload() -> None:
    """Invalidate the cached configuration of every service in this process."""
    holder = _holder()
    with holder.LOCK:
        for svc in list(holder.SERVICES.values()):
            svc.reload()


def reset() -> None:
    """Drop the services themselves. For tests, and after a config relocation."""
    holder = _holder()
    with holder.LOCK:
        holder.SERVICES.clear()


def _load_env() -> dict[str, str]:
    """The merged .env (cached by the configuration service)."""
    return service().env()


def _config() -> dict:
    """providers.json (cached; revalidated when the file changes on disk)."""
    return service().config()



def _jev():
    """Import the JEV System One client (SOURCE/abrasax_jev.py)."""
    try:
        import abrasax_jev  # noqa: F401
    except ImportError:
        if str(_SOURCE_DIR) not in sys.path:
            sys.path.insert(0, str(_SOURCE_DIR))
        try:
            import abrasax_jev  # noqa: F401
        except Exception:  # noqa: BLE001
            return None
    return sys.modules.get("abrasax_jev")


def _config() -> dict:
    return json.loads(_CFG.read_text(encoding="utf-8-sig"))


def _base_url(prov: dict) -> str:
    env_name = prov.get("base_url_env")
    if env_name:
        val = _load_env().get(env_name)
        if val:
            return val.rstrip("/")
    return prov["base_url"].rstrip("/")


def _api_keys(prov: dict) -> list[str]:
    env = _load_env()
    names = prov.get("api_key_env", [])
    if isinstance(names, str):
        names = [names]
    keys = [env[n] for n in names if env.get(n)]
    if keys:
        return keys
    # Alias fallback: LM Studio's token has been written into .env as
    # LM_API_KEY, LM_STUDIO_API_KEY and ABRASAX_LM_API_KEY on different days.
    # A provider whose declared name is absent must still find the token that
    # is actually there, or every request goes out unauthenticated.
    try:
        from .lmstudio_auth import ENV_NAMES  # type: ignore
    except Exception:  # noqa: BLE001 - the router can run without the package
        ENV_NAMES = ()
    declared = {str(n).upper() for n in names}
    for alias in ENV_NAMES:
        if alias.upper() not in declared:
            declared.add(alias.upper())
    for alias in ENV_NAMES:
        value = env.get(alias)
        if value:
            return [value]
    return keys


def _models(prov: dict) -> dict:
    return prov.get("models", {})


def _pick_model(prov: dict, model: str | None) -> str:
    models = _models(prov)
    if not model:
        return models.get("default", "")
    return models.get(model, model)  # named alias or literal id


def _post_chat(url: str, key: str, payload: dict, timeout: int = 120) -> dict:
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    resp = requests.post(f"{url}/chat/completions", json=payload,
                         headers=headers, timeout=timeout)
    if resp.status_code in (401, 403, 429):
        raise PermissionError(f"{resp.status_code}: {resp.text[:200]}")
    resp.raise_for_status()
    return resp.json()


def _same_model(requested: str, served: str) -> bool:
    """True when `served` is really the model that was asked for.

    A provider may echo back a full path where the caller sent a bare file name
    (llama.cpp answers model="LFM2.5-1.2B-Instruct-Q6_K.gguf" with the absolute
    .gguf path, and that is NOT a substitution).  Compare normalised tails.
    """
    if requested == served:
        return True

    def norm(s: str) -> str:
        s = str(s).strip().rstrip("/\\").replace("\\", "/")
        base = s.rsplit("/", 1)[-1]
        return base.lower()

    return norm(requested) == norm(served) and bool(norm(requested))


def _flag_substitution(requested: str | None, out: dict, provider: str) -> dict:
    """Mark a reply whose served model differs from the requested one.

    Several providers substitute a resident model when asked for an id they do
    not have, and report the SUBSTITUTED id in `model` (measured 2026-11-01:
    lmstudio AND llamacpp-local both answer a bogus id with HTTP 200 and real
    text). This previously only fired for provider == "lmstudio", so
    llamacpp-local reported substituted=False while serving a different model -
    a false negative that hid a lie. Callers that must not be silently misled
    (exactness tests, benchmarking, eval harnesses) read out["substituted"].
    """
    served = out.get("model")
    if requested and served and _same_model(requested, served):
        out["substituted"] = False
    elif requested and served:
        out["requested_model"] = requested
        out["substituted"] = True
    else:
        out["substituted"] = False
    return out


def _extract(data: dict) -> dict:
    """Normalize: content + optional reasoning_content + usage."""
    choices = data.get("choices")
    if not choices or not isinstance(choices, list) or not choices[0]:
        raise ValueError(f"empty/None choices in response: {str(data)[:200]}")
    msg = choices[0].get("message") or {}
    finish = choices[0].get("finish_reason")
    content = msg.get("content")
    reasoning = msg.get("reasoning_content")
    if not content and reasoning:
        # A reasoning model can spend the whole budget thinking. Returning the thinking as
        # the answer is a lie; a length-truncated reasoning-only reply is an explicit error.
        if finish == "length":
            raise ValueError(
                "reasoning-only response truncated by max_tokens before any answer; "
                "raise max_tokens for this model (it emits reasoning_content first)"
            )
        content = reasoning  # the model finished thinking and produced only reasoning
    if not content:
        raise ValueError(f"no content in reply: {str(data)[:200]}")
    return {"content": content,
            "reasoning": reasoning,
            "model": data.get("model"),
            "usage": data.get("usage"),
            "provider": data.get("provider")}


def _jev_approve(route_name: str, reason: str) -> bool:
    jev = _jev()
    if jev is None:
        return True
    try:
        return bool(jev.yesno(
            f"LLM route '{route_name}' requested. {reason} Approve this route?"))
    except Exception:  # noqa: BLE001 - JEV down must never block chat
        return True


def _autonomy_mode(cfg: dict) -> tuple[str, str]:
    """(mode, source): env override, then the supervisor's fresh state file, then policy."""
    try:
        from . import model_policy as autonomy
        return autonomy.effective_mode(cfg)
    except Exception:  # noqa: BLE001 - routing must survive a broken state file
        policy = cfg.get("policy") or {}
        mode = str(policy.get("mode") or "local_first")
        return (mode if mode in ("local_first", "local_only") else "local_first"), "policy"


def chat(messages: Any, route: str = "auto", model: str | None = None,
         temperature: float = 0.7, max_tokens: int = 1024,
         stream: bool = False, jev_gate: bool = True,
         timeout: int = 120, **kw) -> dict:
    """One completion through the provider chain.

    messages: OpenAI-style list[{'role','content'}] or a plain string
              (wrapped as a single user message).
    route: 'auto' (policy order w/ fallback), or 'lmstudio'|'nvidia'|'xpl'.
    model: alias from providers.json ('deepseek','fast','reason',...) or literal id.
    Returns {'content', 'reasoning', 'model', 'provider', 'usage', 'routed_via'}.
    """
    if isinstance(messages, str):
        messages = [{"role": "user", "content": messages}]
    cfg = _config()
    policy = cfg["policy"]
    order = policy["order"]
    # Local = flagged local:true in providers.json. Never inferred from the name.
    local_order = [n for n in (policy.get("zero_cost_order") or order)
                   if cfg["providers"].get(n, {}).get("local")]
    local_order += [n for n in order
                    if n not in local_order
                    and cfg["providers"].get(n, {}).get("local")]
    paid_order = [n for n in order if n not in local_order]
    # Spending is opt-in twice: the policy must allow it AND the mode must not be
    # local_only. Computed before the chain so the chain cannot be built from an
    # undefined name (the first version raised UnboundLocalError here).
    paid_allowed = bool(policy.get("paid_fallback", False))

    mode, mode_source = "auto", "route"
    if route == "local":
        # Zero-cost chain: only providers explicitly flagged local:true. A paid
        # provider must never be reachable from here, so assert rather than trust
        # the config file.
        chain = list(local_order)
        paid = {"nvidia", "xpl"} & set(chain)
        if paid:
            raise RuntimeError(f"zero-cost route would reach paid providers: {sorted(paid)}")
        if not chain:
            raise RuntimeError("zero-cost route has no local provider configured")
    elif route in ("auto", "local_first", "local_only"):
        mode = route if route != "auto" else _autonomy_mode(cfg)[0]
        mode_source = "route" if route != "auto" else _autonomy_mode(cfg)[1]
        if mode == "local_only":
            # Prove it from the data, not from the mode string: a provider is in
            # this chain only if the config says local.
            chain = [n for n in local_order if cfg["providers"][n].get("local")]
            if not chain:
                raise RuntimeError("local_only mode but no local provider is configured")
        elif mode == "local_first":
            chain = list(local_order)
            if paid_allowed and mode != "local_only":
                chain += paid_order
        else:
            chain = list(order)
    else:
        chain = [route]
    errors: list[str] = []

    for name in chain:
        prov = cfg["providers"].get(name)
        if not prov:
            errors.append(f"{name}: unknown provider")
            continue
        # A zero-cost provider that is merely NOT RUNNING (llamacpp-local :8083 is
        # dead by default on this host) must not poison the chain: in the
        # zero-cost order it is a PREFERENCE, not a strict sequence. Skip
        # unreachable locals cheaply instead of raising after a full timeout.
        if prov.get("local"):
            try:
                _probe_headers = {}
                _first_key = (_api_keys(prov) or [""])[0]
                if _first_key:
                    _probe_headers["Authorization"] = f"Bearer {_first_key}"
                # An authenticated LM Studio answers 401 to a bare GET, which
                # read as "unreachable" and skipped the primary provider.
                requests.get(_base_url(prov) + "/models",
                             headers=_probe_headers, timeout=2)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{name}: unreachable ({type(exc).__name__})")
                continue
        if jev_gate and cfg["policy"].get("jev_gate") and route == "auto" \
                and not prov.get("local"):
            # The gate exists to stop SPEND. Escalating between two local
            # providers costs nothing, and asking JEV there only added a
            # failure mode to the zero-cost path.
            if not _jev_approve(
                    name, f"local providers unavailable. Errors: {errors[-1:]} "):
                errors.append(f"{name}: jev denied escalation")
                continue
        url = _base_url(prov)
        keys = _api_keys(prov) or [""]
        payload = {"model": _pick_model(prov, model), "messages": list(messages),
                   "temperature": temperature, "max_tokens": max_tokens,
                   "stream": False}
        if name == "lmstudio":
            # Bonsai spends its whole budget in reasoning unless told otherwise.
            # Other local GGUFs ignore the field. Keep enough room for real work.
            payload.setdefault("reasoning_effort", "none")
            payload["max_tokens"] = max(int(payload.get("max_tokens", 1024)), 2048)
        payload.update(kw)
        last_exc: Exception | None = None
        budget = int(payload.get("max_tokens") or 1024)
        for key in keys:  # rotation (nvidia 2-key) / single (others)
            for attempt in range(2):
                try:
                    data = _post_chat(url, key, payload, timeout=timeout)
                    out = _extract(data)
                    out["routed_via"] = name
                    # The documented return shape includes 'provider', but only
                    # 'routed_via' was being set, so every caller that reads
                    # result["provider"] got None.  _extract() writes the key with
                    # a None value, so setdefault() is not enough: check the value.
                    if not out.get("provider"):
                        out["provider"] = name
                    # Silent model substitution: LM Studio answers an unknown id
                    # with whatever chat model is resident (observed: bogus id
                    # -> neo, HTTP 200, real answer). Surfacing
                    # that as a successful call for the requested model is a
                    # lie, so flag it and let the caller decide.
                    return _flag_substitution(payload.get("model"), out, name)
                except ValueError as exc:
                    # A reasoning model can spend a small max_tokens budget entirely
                    # on reasoning_content and return no answer (finish=length).
                    # Retry once with room to answer instead of failing the caller.
                    if attempt == 0 and "reasoning-only response truncated" in str(exc):
                        budget = min(max(budget * 8, 1024), 8192)
                        payload["max_tokens"] = budget
                        errors.append(f"{name}: retried with max_tokens={budget}")
                        continue
                    last_exc = exc
                    errors.append(f"{name}: {exc}")
                    break
                except Exception as exc:  # noqa: BLE001 - try next key/provider
                    last_exc = exc
                    errors.append(f"{name}: {exc}")
                    break
        # An explicit LOCAL route is still a chain (route "local" = the
        # zero-cost order): only a pinned PAID provider is authoritative
        # enough to stop the loop after one attempt.
        if route != "auto" and not prov.get("local"):
            break
    if mode == "local_only":
        errors.append("mode=local_only: paid providers were never tried "
                      f"(source={mode_source}); set ABRASAX_LLM_MODE=local_first "
                      "to allow spend")
    raise RuntimeError("all providers failed: " + " | ".join(errors) if errors
                       else "no providers configured")


def probe() -> dict:
    """Health-check every provider (models endpoint + key presence)."""
    cfg = _config()
    out: dict[str, Any] = {}
    for name, prov in cfg["providers"].items():
        # Not every provider is an HTTP endpoint: 'neo' is a native adapter with
        # no base_url, which made probe() raise KeyError and report NOTHING for
        # the whole stack. Report it as a native entry instead of exploding.
        try:
            base = _base_url(prov)
        except KeyError:
            out[name] = {"native": True, "type": prov.get("type"),
                         "adapter": prov.get("adapter"),
                         "alive": None,
                         "note": "native provider, no HTTP probe"}
            continue
        entry: dict[str, Any] = {"base_url": base,
                                 "keys_found": len(_api_keys(prov))}
        try:
            headers = {}
            keys = _api_keys(prov)
            if keys:
                headers["Authorization"] = f"Bearer {keys[0]}"
            r = requests.get(f"{entry['base_url']}/models", headers=headers, timeout=10)
            entry["http"] = r.status_code
            if r.ok:
                ids = [m.get("id") for m in r.json().get("data", [])]
                entry["models"] = ids
                entry["alive"] = True
            else:
                entry["alive"] = False
        except Exception as exc:  # noqa: BLE001
            entry["alive"] = False
            entry["error"] = str(exc)
        out[name] = entry
    jev = _jev()
    out["jev"] = "available" if jev else "missing"
    if jev:
        try:
            out["jev_backend"] = jev.backend()
        except Exception:  # noqa: BLE001
            out["jev_backend"] = "?"
    return out


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="ABRASAX LLM router")
    ap.add_argument("cmd", choices=["probe", "ask"])
    ap.add_argument("text", nargs="?", default="Reply with exactly: ABRASAX ONLINE")
    ap.add_argument("--route", default="auto")
    ap.add_argument("--model", default=None)
    a = ap.parse_args()
    if a.cmd == "probe":
        print(json.dumps(probe(), indent=1))
    else:
        print(json.dumps(chat(a.text, route=a.route, model=a.model), indent=1))
