# providers/auth/_auth_WATCHLO.py
# CrossWatch - Watchlo authentication and account status
# Copyright (c) 2025-2026 CrossWatch / Cenodude (https://github.com/cenodude/CrossWatch)
from __future__ import annotations

import threading
from collections.abc import Mapping, MutableMapping
from typing import Any
from urllib.parse import urlsplit

import requests

from cw_platform.app_version import user_agent as http_user_agent
from cw_platform.config_base import load_config, save_config
from cw_platform.provider_instances import ensure_instance_block, normalize_instance_id, resolve_provider_block
from ._auth_base import AuthManifest, AuthProvider, AuthStatus

__VERSION__ = "0.1"
API_BASE = "https://watchlo.tv/api/v1"
ME_URL = f"{API_BASE}/me"
HTTP_TIMEOUT = 20
UA = http_user_agent("WatchloAuth", override_env="CW_WATCHLO_UA")
_TOKEN_FIELDS = ("api_token", "username", "user_id", "email", "permissions", "write_access", "auth_error")
_CONFIG_LOCK = threading.RLock()


class WatchloAuthError(RuntimeError):
    pass


def _load_full_cfg() -> dict[str, Any]:
    try:
        cfg = load_config() or {}
        return cfg if isinstance(cfg, dict) else dict(cfg)
    except Exception:
        return {}


def _save_full_cfg(cfg: dict[str, Any]) -> None:
    save_config(cfg)


def provider_block(cfg: Mapping[str, Any] | None, instance_id: Any = None) -> dict[str, Any]:
    try:
        return dict(resolve_provider_block(cfg or {}, "watchlo", instance_id) or {})
    except Exception:
        base = (cfg or {}).get("watchlo") if isinstance(cfg, Mapping) else None
        return dict(base or {}) if isinstance(base, Mapping) else {}


def writable_block(cfg: dict[str, Any], instance_id: Any = None) -> dict[str, Any]:
    return ensure_instance_block(cfg, "watchlo", instance_id)


def normalize_auth_method(value: Any = None, block: Mapping[str, Any] | None = None) -> str:
    return "api_key"


def active_method(block: Mapping[str, Any] | None = None) -> str:
    return "api_key"


def set_active_method(block: MutableMapping[str, Any], method: str = "api_key") -> str:
    block["auth_method"] = "api_key"
    return "api_key"


def clear_oauth(block: MutableMapping[str, Any]) -> None:
    for key in _TOKEN_FIELDS:
        if key == "permissions":
            block[key] = []
        elif key == "write_access":
            block[key] = True
        else:
            block[key] = ""


def is_configured(block: Mapping[str, Any] | None) -> bool:
    return bool(str((block or {}).get("api_token") or "").strip())


def needs_reconnect(block: Mapping[str, Any] | None) -> bool:
    return str((block or {}).get("auth_error") or "").strip() == "reconnect_required"


def status_for_block(block: Mapping[str, Any] | None, *, instance_id: Any = None) -> dict[str, Any]:
    b = block or {}
    inst = normalize_instance_id(instance_id)
    perms = b.get("permissions")
    return {
        "auth_method": "api_key",
        "connected": is_configured(b) and not needs_reconnect(b),
        "experimental": True,
        "instance": inst,
        "username": str(b.get("username") or ""),
        "user_id": str(b.get("user_id") or ""),
        "email": str(b.get("email") or ""),
        "permissions": [str(x) for x in perms] if isinstance(perms, list) else [],
        "write_access": b.get("write_access") is not False,
        "reauth_required": needs_reconnect(b),
    }


def _headers(token: str = "") -> dict[str, str]:
    headers = {"Accept": "application/json", "User-Agent": UA}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _mappings(payload: Any) -> list[Mapping[str, Any]]:
    out: list[Mapping[str, Any]] = []
    seen: set[int] = set()
    queue: list[Any] = [payload]
    while queue:
        node = queue.pop(0)
        if not isinstance(node, Mapping) or id(node) in seen:
            continue
        seen.add(id(node))
        out.append(node)
        for key in ("user", "account", "profile", "data", "result", "token"):
            child = node.get(key)
            if isinstance(child, Mapping):
                queue.append(child)
    return out


def _first_text(nodes: list[Mapping[str, Any]], keys: tuple[str, ...]) -> str:
    for node in nodes:
        for key in keys:
            value = node.get(key)
            if isinstance(value, (str, int)) and not isinstance(value, bool):
                text = str(value).strip()
                if text:
                    return text
    return ""


def account_info(payload: Any) -> dict[str, Any]:
    nodes = _mappings(payload)
    username = _first_text(nodes, ("username", "display_name", "displayName", "name"))
    user_id = _first_text(nodes, ("user_id", "userId", "id"))
    email = _first_text(nodes, ("email", "email_address"))
    permissions: list[str] = []
    for node in nodes:
        for key in ("permissions", "scopes"):
            raw = node.get(key)
            if isinstance(raw, list):
                permissions = [str(item).strip() for item in raw if str(item).strip()]
                break
            if isinstance(raw, str) and raw.strip():
                permissions = [part.strip() for part in raw.replace(",", " ").split() if part.strip()]
                break
        if permissions:
            break
    lowered = [item.lower() for item in permissions]
    write_access = True
    if lowered:
        write_access = any(item.startswith("write:") or item in {"write", "full", "full_access"} or "full access" in item for item in lowered)
    return {
        "username": username,
        "user_id": user_id,
        "email": email,
        "permissions": permissions,
        "write_access": write_access,
    }


def _failure(response: requests.Response) -> tuple[str, str]:
    try:
        body = response.json()
    except (ValueError, TypeError):
        body = {}
    error = str((body or {}).get("error") or "").strip() if isinstance(body, Mapping) else ""
    status = int(getattr(response, "status_code", 0) or 0)
    return error, status


def validate_token(token: str, *, timeout: float = HTTP_TIMEOUT, session: requests.Session | None = None) -> tuple[bool, str, dict[str, Any]]:
    value = str(token or "").strip()
    if not value:
        return False, "api_token_required", {}
    call = (session or requests).get
    try:
        response = call(ME_URL, headers=_headers(value), timeout=timeout)
    except requests.Timeout:
        return False, "validation_timeout", {}
    except requests.RequestException:
        return False, "validation_failed", {}
    status = int(getattr(response, "status_code", 0) or 0)
    if status == 401:
        return False, "invalid_api_token", {}
    if status == 403:
        return False, "invalid_token_permissions", {}
    if status == 429:
        return False, "rate_limited", {}
    if status >= 400:
        return False, f"validation_http_{status}", {}
    try:
        payload = response.json()
    except ValueError:
        return False, "validation_bad_response", {}
    if not isinstance(payload, Mapping):
        return False, "validation_bad_response", {}
    info = account_info(payload)
    if not (info.get("username") or info.get("user_id") or info.get("email")):
        return False, "validation_bad_response", {}
    return True, "", info


def _require_reauth(instance_id: str, rejected_token: str) -> None:
    with _CONFIG_LOCK:
        if provider_block(_load_full_cfg(), instance_id).get("api_token") != rejected_token:
            return
        try:
            cfg = _load_full_cfg()
            block = ensure_instance_block(cfg, "watchlo", instance_id)
            block["auth_error"] = "reconnect_required"
            _save_full_cfg(cfg)
        except Exception:
            pass


def request_with_auth(
    session: requests.Session,
    method: str,
    url: str,
    *,
    cfg: Mapping[str, Any] | None,
    instance_id: Any = None,
    timeout: float = HTTP_TIMEOUT,
    max_retries: int = 1,
    request_func: Any = None,
    **kwargs: Any,
) -> requests.Response:
    from providers.sync._mod_common import request_with_retries

    parts = urlsplit(str(url or ""))
    if parts.scheme != "https" or parts.netloc.lower() != "watchlo.tv":
        raise WatchloAuthError("invalid_api_url")
    inst = normalize_instance_id(instance_id)
    block = provider_block(cfg if cfg is not None else _load_full_cfg(), inst)
    token = str(block.get("api_token") or "").strip()
    if not token or needs_reconnect(block):
        raise WatchloAuthError("reconnect_required")
    headers = {**dict(kwargs.pop("headers", {}) or {}), **_headers(token)}
    kwargs["allow_redirects"] = False
    call = request_func or request_with_retries
    response = call(session, method, url, headers=headers, timeout=timeout, max_retries=max_retries, **kwargs)
    if int(getattr(response, "status_code", 0) or 0) == 401:
        _require_reauth(inst, token)
    return response


def refresh_token(cfg: Mapping[str, Any] | None = None, *, instance_id: Any = None, **_kwargs: Any) -> dict[str, Any]:
    # Watchlo personal API tokens do not rotate, so refreshing is a no-op.
    inst = normalize_instance_id(instance_id)
    return {"ok": True, "status": "fresh", "instance": inst}


def account_status(cfg: Mapping[str, Any], *, instance_id: Any = None, verify: bool = False, timeout: float = HTTP_TIMEOUT) -> dict[str, Any]:
    inst = normalize_instance_id(instance_id)
    block = provider_block(cfg, inst)
    result = status_for_block(block, instance_id=inst)
    if not result["connected"] or not verify:
        return result
    ok, reason, info = validate_token(str(block.get("api_token") or ""), timeout=timeout)
    if not ok:
        return {**result, "connected": False, "reason": reason}
    result.update(info)
    result["connected"] = True
    return result


class WatchloAuth(AuthProvider):
    name = "WATCHLO"
    label = "Watchlo"

    def manifest(self) -> AuthManifest:
        return AuthManifest(
            name=self.name,
            label=self.label,
            flow="api_key",
            fields=[
                {
                    "key": "watchlo.api_token",
                    "label": "API token",
                    "type": "password",
                    "required": True,
                    "placeholder": "wlo_...",
                }
            ],
            actions={"start": False, "finish": True, "refresh": False, "disconnect": True},
            verify_url="https://watchlo.tv/settings?modal=api-tokens",
            notes="Create a token in Watchlo Settings > API tokens. Full access is needed to sync and scrobble; Read only works for reading.",
        )

    def capabilities(self) -> dict[str, Any]:
        return {"watchlist": True, "ratings": True, "history": True, "progress": True, "playlists": True, "scrobble": True}

    def get_status(self, cfg: Mapping[str, Any], *, instance_id: Any = None) -> AuthStatus:
        inst = normalize_instance_id(instance_id)
        state = status_for_block(provider_block(cfg, inst), instance_id=inst)
        return AuthStatus(
            connected=state["connected"],
            label=self.label if inst == "default" else f"{self.label} ({inst})",
            user=state.get("username") or None,
            extra={"write_access": state.get("write_access", True), "email": state.get("email", "")},
        )

    def start(self, cfg: MutableMapping[str, Any] | None = None, *, redirect_uri: str | None = None, instance_id: Any = None) -> dict[str, Any]:
        return {}

    def finish(self, cfg: MutableMapping[str, Any] | None = None, *, instance_id: Any = None, **payload: Any) -> AuthStatus:
        cfgd = dict(cfg or _load_full_cfg() or {})
        inst = normalize_instance_id(instance_id)
        token = str(payload.get("api_token") or payload.get("watchlo.api_token") or "").strip()
        ok, reason, info = validate_token(token)
        if not ok:
            raise ValueError(reason)
        block = ensure_instance_block(cfgd, "watchlo", inst)
        block.update(api_token=token, auth_method="api_key", auth_error="", **info)
        _save_full_cfg(cfgd)
        return self.get_status(cfgd, instance_id=inst)

    def refresh(self, cfg: MutableMapping[str, Any], *, instance_id: Any = None) -> AuthStatus:
        return self.get_status(cfg, instance_id=instance_id)

    def disconnect(self, cfg: MutableMapping[str, Any] | None = None, *, instance_id: Any = None) -> AuthStatus:
        cfgd = dict(cfg or _load_full_cfg() or {})
        inst = normalize_instance_id(instance_id)
        block = ensure_instance_block(cfgd, "watchlo", inst)
        cleared: dict[str, Any] = {}
        clear_oauth(cleared)
        block.update(cleared)
        _save_full_cfg(cfgd)
        return self.get_status(cfgd, instance_id=inst)

    def html(self, cfg: Any = None) -> str:
        return html()


def html() -> str:
    return r"""<div class="section" id="sec-watchlo">
  <style>
    #sec-watchlo .grid2{display:grid;grid-template-columns:1fr 1fr;gap:12px}
    #sec-watchlo .watchlo-actions{display:flex;gap:12px;align-items:center;margin-top:12px;flex-wrap:wrap}
    #sec-watchlo .watchlo-actions .msg{margin:0}
    #sec-watchlo .btn.danger{background:#a8182e;border-color:rgba(255,107,107,.4)}
    #sec-watchlo #watchlo_save{background:linear-gradient(135deg,#22c7a9,#4f7cff);border-color:rgba(34,199,169,.45);box-shadow:0 0 14px rgba(34,199,169,.3);color:#fff}
  </style>
  <div class="head" data-toggle-section="sec-watchlo">
    <span class="chev"></span><strong>Watchlo</strong>
  </div>
  <div class="body">
    <div class="cw-panel">
      <div class="cw-meta-provider-panel active" data-provider="watchlo">
        <div class="cw-panel-head">
          <div>
            <div class="cw-panel-title">Watchlo <span class="cw-exp-badge">Experimental</span></div>
            <div class="muted">Connect with a personal API token from Watchlo Settings &gt; API tokens.</div>
          </div>
        </div>

        <div class="cw-subtiles" style="margin-top:2px">
          <button type="button" class="cw-subtile active" data-sub="auth">Authentication</button>
        </div>

        <div class="cw-subpanels">
          <div class="cw-subpanel active" data-sub="auth">
            <div class="cw-auth-journey" style="--cw-auth-c1:34,199,169;--cw-auth-c2:79,124,255;--cw-auth-logo:url('/assets/img/WATCHLO.png')">
              <div class="cw-auth-journey-text">
                <div class="cw-auth-journey-title">Connect to Watchlo</div>
                <div class="cw-auth-journey-copy">Paste your Watchlo API token and click Connect Watchlo. Use a Full access token for syncing and scrobbling.</div>
              </div>
            </div>

            <div class="grid2">
              <div>
                <label for="watchlo_token">API token</label>
                <input id="watchlo_token" name="watchlo_token" type="password" placeholder="wlo_..." autocomplete="off" spellcheck="false" autocapitalize="off" data-lpignore="true" data-1p-ignore="true" data-bwignore="true" />
              </div>
            </div>

            <div id="watchlo_hint" class="msg warn" style="margin-top:8px">
              <span class="cw-hint-body">
                <span class="cw-hint-line"><span>Create a token in <a href="https://watchlo.tv/settings?modal=api-tokens" target="_blank" rel="noopener">Watchlo Settings &gt; API tokens</a>. Watchlo shows the token once when you create it.</span></span>
              </span>
            </div>

            <div class="watchlo-actions">
              <button id="watchlo_save" class="btn" type="button">Connect Watchlo</button>
              <button id="watchlo_disconnect" class="btn danger" type="button">Delete</button>
              <div id="watchlo_msg" class="msg ok hidden" role="status" aria-live="polite"></div>
            </div>
          </div>
        </div>
      </div>
    </div>
  </div>
</div>
"""


PROVIDER = WatchloAuth()
__all__ = [
    "PROVIDER",
    "WatchloAuth",
    "WatchloAuthError",
    "account_info",
    "account_status",
    "html",
    "is_configured",
    "needs_reconnect",
    "provider_block",
    "request_with_auth",
    "status_for_block",
    "validate_token",
    "__VERSION__",
]
