// assets/auth/auth.watchlo.js
// CrossWatch - Watchlo auth UI
// Copyright (c) 2025-2026 CrossWatch / Cenodude (https://github.com/cenodude/CrossWatch)
(function () {
  const T = (key, vars) => (window.CW?.I18n || window.__cwI18n)?.t?.(key, vars) ?? key;
  if (window._watchloAuthPatched) return;
  window._watchloAuthPatched = true;

  const Shared = window.CW.AuthShared;
  const el = Shared.el;
  const txt = Shared.txt;
  const note = Shared.notify;
  const profile = Shared.createProfileAdapter({
    provider: "watchlo",
    configKey: "watchlo",
    label: "Watchlo",
    sectionId: "sec-watchlo",
    selectId: "watchlo_instance",
    storageKey: "cw.ui.watchlo.auth.instance.v1",
  });

  const api = (path) => profile ? profile.api(path) : String(path || "");
  const cfgBlock = (cfg) => profile ? profile.cfgBlock(cfg, true) : {};

  function friendlyError(code) {
    const key = String(code || "").trim();
    switch (key) {
      case "api_token_required": return T("connections.validation.apiTokenRequired", {provider: "Watchlo"});
      case "invalid_api_token": return T("connections.validation.invalidApiToken", {provider: "Watchlo"});
      case "invalid_token_permissions": return T("connections.validation.invalidTokenPermissions", {provider: "Watchlo"});
      case "rate_limited": return T("connections.validation.validateKeyFailed", {provider: "Watchlo"});
      case "validation_timeout": return T("connections.validation.timeout", {provider: "Watchlo"});
      case "validation_failed": return T("connections.validation.connectFailed", {provider: "Watchlo"});
      case "validation_bad_response": return T("connections.validation.badResponse", {provider: "Watchlo"});
      default:
        if (key.startsWith("validation_http_")) return T("connections.validation.httpFailed", {provider: "Watchlo"});
        return key || T("connections.auth.notConnected");
    }
  }

  function setConn(ok, msg) {
    try { Shared.setConnectLocked("watchlo_save", !!ok); } catch {}
    return Shared.setStatus("watchlo_msg", ok, msg || (ok ? T("connections.auth.connected") : T("connections.auth.notConnected")));
  }

  function ensureUI() {
    profile?.ensureUI(() => { void hydrate(); });
  }

  async function refresh() {
    try {
      const r = await Shared.fetchJSON(api("/api/watchlo/status?verify=1"), { cache: "no-store" });
      const ok = !!(r.ok && r.data && r.data.connected);
      const reason = String((r.data && r.data.reason) || "");
      setConn(ok, ok || reason === "api_token_required" ? "" : friendlyError(reason));
      return ok;
    } catch {
      setConn(false, T("connections.validation.connectFailed", {provider: "Watchlo"}));
      return false;
    }
  }

  async function hydrate() {
    ensureUI();
    const cfg = window._cfgCache || await Shared.getConfig();
    const f = cfgBlock(cfg);
    const hasToken = !!txt(f?.api_token || "");
    Shared.maskSecret(el("watchlo_token"), hasToken);
    await refresh();
  }

  async function onSave() {
    const tokenInput = el("watchlo_token");
    const token = txt(tokenInput?.value || "");
    if (!token && !(tokenInput && tokenInput.dataset.hasKey === "1")) {
      note(T("connections.validation.apiTokenRequired", {provider: "Watchlo"}));
      return;
    }
    try {
      const r = await Shared.fetchJSON(api("/api/watchlo/save"), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ api_token: token }),
      });
      if (!r.ok || (r.data && r.data.ok === false)) throw new Error(friendlyError(r.data?.error || "save_failed"));
      if (token) Shared.maskSecret(tokenInput, true);
      note(T("connections.auth.gen.saved", {provider: "Watchlo"}));
      try { window.invalidateConfigCache?.(); } catch {}
      document.dispatchEvent(new CustomEvent("cw-provider-connected", { bubbles: true, detail: { provider: "watchlo", key: "WATCHLO", instance: profile ? profile.getInstance() : "default" } }));
      await refresh();
    } catch (e) {
      const msg = e && e.message ? e.message : T("connections.validation.saveFailed", {provider: "Watchlo"});
      setConn(false, msg);
      note(msg);
    }
  }

  async function onDisconnect() {
    try {
      const r = await Shared.fetchJSON(api("/api/watchlo/disconnect"), { method: "POST", cache: "no-store" });
      if (Shared.reportProviderUsage(r)) return;
      if (!r.ok || (r.data && r.data.ok === false)) throw new Error(r.data?.error || "disconnect_failed");
      Shared.maskSecret(el("watchlo_token"), false);
      setConn(false);
      try { window.invalidateConfigCache?.(); } catch {}
      document.dispatchEvent(new CustomEvent("cw-provider-connected", { bubbles: true, detail: { provider: "watchlo", key: "WATCHLO", instance: profile ? profile.getInstance() : "default" } }));
      note(T("connections.auth.gen.disconnected", {provider: "Watchlo"}));
    } catch (e) {
      note(T("connections.auth.gen.disconnectFailed", {provider: "Watchlo"}) + (e && e.message ? ": " + e.message : ""));
    }
  }

  function wire() {
    const save = el("watchlo_save");
    if (save && !save.__wired) { save.addEventListener("click", onSave); save.__wired = true; }
    const disconnect = el("watchlo_disconnect");
    if (disconnect && !disconnect.__wired) { disconnect.addEventListener("click", onDisconnect); disconnect.__wired = true; }
    const token = el("watchlo_token");
    if (token && !token.__wiredSecret) {
      Shared.wireSecretInput(token);
      token.__wiredSecret = true;
    }
  }

  function boot() {
    wire();
    if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", hydrate, { once: true });
    else hydrate();
  }

  window.cwAuth = window.cwAuth || {};
  window.cwAuth.watchlo = { init: boot, hydrate };
  boot();
})();
