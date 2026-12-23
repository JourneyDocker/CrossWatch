# providers/sync/_mod_WATCHLO.py
# CrossWatch - Watchlo watchlist, history, ratings, progress and list sync module
# Copyright (c) 2025-2026 CrossWatch / Cenodude (https://github.com/cenodude/CrossWatch)
from __future__ import annotations

import os
import time
from collections.abc import Iterable, Mapping
from typing import Any

from cw_platform import capture_mode
from cw_platform.provider_instances import list_instance_ids, normalize_instance_id
from cw_platform.run_control import raise_if_cancelled
from providers.auth import _auth_WATCHLO as auth
from providers.sync._log import log
from providers.sync._mod_common import SimpleRateLimiter, build_op_result, build_session, make_snapshot_progress
from providers.sync.watchlo import _history, _playlists, _progress, _ratings, _watchlist
from providers.sync.watchlo._common import (
    DEFAULT_GET_PER_SEC,
    DEFAULT_POST_PER_SEC,
    ID_SOURCES,
    PROVIDER,
    WRITE_BATCH_SIZE,
    WatchloSyncError,
)

__VERSION__ = "0.1"
__all__ = ["get_manifest", "WATCHLOModule", "OPS"]

_FEATURES = {"watchlist": True, "ratings": True, "history": True, "progress": True, "playlists": True}
_FEATURE_MODULES = {"watchlist": _watchlist, "history": _history, "ratings": _ratings, "progress": _progress}
_UNKNOWN_DATES = {"read": True, "write": False, "rewatches": {"read": True, "write": False}, "multiple": {"read": True, "write": False}}
_MANUAL_RATING_SCALE = {"step": 1}
_SHARED = {
    "read": True,
    "write": True,
    "upsert": True,
    "remove": True,
    "observed_deletes": True,
    "accepted_ids": list(ID_SOURCES),
    "provides_ids": list(ID_SOURCES),
    "batch_size": WRITE_BATCH_SIZE,
}
_PLAYLIST_CAPABILITIES: dict[str, Any] = {
    "read": True,
    "write": True,
    "create": True,
    "rename": True,
    "delete": True,
    "add": True,
    "remove": True,
    "reorder": True,
    "smart": False,
    "discovery": False,
    "resolve": False,
    "media_types": ["movies", "shows", "seasons", "episodes"],
    "accepted_ids": list(ID_SOURCES),
    "endpoint_types": ["playlist"],
    "ordered_endpoint_types": ["playlist"],
    "batch_size": WRITE_BATCH_SIZE,
    "create_privacy": {"values": ["private", "public"], "default": "private", "editable": True},
}


class _NullCtx:
    def emit(self, *args: Any, **kwargs: Any) -> None:
        pass


if "ctx" not in globals():
    ctx = _NullCtx()


def _current_instance_id(cfg: Mapping[str, Any]) -> str:
    if cfg.get("_cw_provider_instance") is not None:
        return normalize_instance_id(cfg["_cw_provider_instance"])
    hint = cfg.get("_cw_probe")
    if isinstance(hint, Mapping) and hint.get("instance"):
        return normalize_instance_id(hint["instance"])
    for prefix in ("CW_PROBE", "CW_CAPTURE", "CW_PAIR_SRC", "CW_PAIR_DST"):
        if prefix == "CW_CAPTURE":
            scope = capture_mode.current()
            name, instance = (scope.provider, scope.instance) if scope is not None else ("", "")
        else:
            name = os.getenv(prefix + "_PROVIDER") if prefix == "CW_PROBE" else os.getenv(prefix)
            instance = os.getenv(prefix + "_INSTANCE")
        if str(name or "").upper() == "WATCHLO":
            return normalize_instance_id(instance)
    block = cfg.get("watchlo")
    if isinstance(block, Mapping) and "instances" not in block and block.get("api_token"):
        full = auth._load_full_cfg()
        matches = [inst for inst in list_instance_ids(full, "watchlo")
                   if auth.provider_block(full, inst).get("api_token") == block.get("api_token")]
        if len(matches) == 1:
            return normalize_instance_id(matches[0])
        if len(matches) > 1:
            raise WatchloSyncError("ambiguous_provider_instance")
    return "default"


def get_manifest() -> Mapping[str, Any]:
    return {
        "name": "WATCHLO",
        "label": "Watchlo",
        "version": __VERSION__,
        "type": "sync",
        "bidirectional": True,
        "experimental": True,
        "features": dict(_FEATURES),
        "requires": ["requests"],
        "capabilities": {
            "bidirectional": True,
            "experimental": True,
            "multi_profile": True,
            "provides_ids": True,
            "index_semantics": "present",
            "features": dict(_FEATURES),
            "watchlist": {
                **_SHARED,
                "types": {"movies": True, "shows": True, "seasons": True, "episodes": True},
                "custom_lists": True,
            },
            "history": {
                **_SHARED,
                "types": {"movies": True, "shows": False, "seasons": False, "episodes": True},
                "event_history": True,
                "rewatches": {"read": True, "write": True, "remove": True, "account_gate": False},
                "requires_watched_at": True,
                "unknown_dates": _UNKNOWN_DATES,
            },
            "ratings": {
                **_SHARED,
                "manual_scale": _MANUAL_RATING_SCALE,
                "direct_remove": True,
                "step": 1.0,
                "scale": "1-10",
                "types": {"movies": True, "shows": True, "seasons": True, "episodes": True},
            },
            "progress": {
                **_SHARED,
                "types": {"movies": True, "shows": False, "seasons": False, "episodes": True},
                "batch_size": 1,
                "requires_duration": True,
                "completion_policy": {
                    "progress_write": {"mode": "none"},
                    "stop_scrobble": {"marks_watched_percent": 80, "comparison": "gte", "recommended_percent": 90},
                },
            },
            "playlists": dict(_PLAYLIST_CAPABILITIES),
            "scrobble": {"read": False, "write": True, "actions": ["start", "pause", "stop"], "accepted_ids": list(ID_SOURCES)},
        },
    }


class WATCHLOModule:
    def __init__(self, cfg: Mapping[str, Any], instance_id: str | None = None):
        self.config = cfg or {}
        self.instance_id = normalize_instance_id(instance_id) if instance_id is not None else _current_instance_id(self.config)
        block = auth.provider_block(self.config, self.instance_id)
        rl = block.get("rate_limit") if isinstance(block.get("rate_limit"), Mapping) else {}
        get_rps = _float(rl.get("get_per_sec"), _float(block.get("get_per_sec"), DEFAULT_GET_PER_SEC))
        post_rps = _float(rl.get("post_per_sec"), _float(block.get("post_per_sec"), DEFAULT_POST_PER_SEC))
        session = build_session("WATCHLO", ctx, emit_hits=True)
        try:
            session._rate_limiter = SimpleRateLimiter(rates_per_sec={"GET": get_rps, "POST": post_rps, "PUT": post_rps, "PATCH": post_rps, "DELETE": post_rps})
            session._rate_limiter_meta = {"get_per_sec": get_rps, "post_per_sec": post_rps}
        except Exception:
            pass
        self.session = session
        self.progress_factory = lambda feature: make_snapshot_progress(ctx, dst="WATCHLO", feature=feature)
        self._read_progress: Any = None

    @staticmethod
    def supported_features() -> dict[str, bool]:
        return dict(_FEATURES)

    def manifest(self) -> Mapping[str, Any]:
        return get_manifest()

    def health(self) -> Mapping[str, Any]:
        start = time.perf_counter()
        ok, status = False, "not_configured"
        if auth.is_configured(auth.provider_block(self.config, self.instance_id)):
            try:
                from providers.sync.watchlo._common import body_of, request as watchlo_request

                response = watchlo_request(self, "GET", "/me")
                body = body_of(response)
                info = auth.account_info(body)
                ok = bool(info.get("username") or info.get("user_id") or info.get("email"))
                status = "ok" if ok else "invalid_account"
            except WatchloSyncError as exc:
                status = exc.reason
        log(PROVIDER, "health", "info", "health", ok=ok, status=status)
        return {
            "ok": ok,
            "status": status,
            "latency_ms": int((time.perf_counter() - start) * 1000),
            "features": {key: bool(ok and value) for key, value in _FEATURES.items()},
        }

    def build_index(self, feature: str, **kwargs: Any) -> dict[str, dict[str, Any]]:
        module = _FEATURE_MODULES.get(str(feature or "").strip().lower())
        if module is None:
            raise WatchloSyncError("unsupported_feature")
        self._read_progress = self.progress_factory(feature)
        self._read_progress.tick(0, force=True)
        complete = False
        total = None
        try:
            raise_if_cancelled()
            result = module.build_index(self)
            raise_if_cancelled()
            total = len(result)
            self._read_progress.tick(total, total=total, force=True)
            complete = True
            return result
        finally:
            self._read_progress.done(ok=complete, total=total)
            self._read_progress = None

    def add(self, feature: str, items: Iterable[Mapping[str, Any]], *, dry_run: bool = False) -> dict[str, Any]:
        return self._write(feature, items, remove=False, dry_run=dry_run)

    def remove(self, feature: str, items: Iterable[Mapping[str, Any]], *, dry_run: bool = False) -> dict[str, Any]:
        return self._write(feature, items, remove=True, dry_run=dry_run)

    def _write(self, feature: str, items: Iterable[Mapping[str, Any]], *, remove: bool, dry_run: bool) -> dict[str, Any]:
        module = _FEATURE_MODULES.get(str(feature or "").strip().lower())
        if module is None:
            return build_op_result(ok=False, unsupported=True)
        sources = [dict(item) for item in items or [] if isinstance(item, Mapping)]
        try:
            result = (module.remove if remove else module.add)(self, sources, dry_run=dry_run)
        except WatchloSyncError as exc:
            log(PROVIDER, feature, "error", "write_failed", reason=exc.reason, message=str(exc))
            keys = [_feature_key(self, feature, item) for item in sources]
            rows = [
                {"key": key, "reason": exc.reason, "status": exc.reason, "message": str(exc) or None, "item": item}
                for key, item in zip(keys, sources) if key
            ]
            return build_op_result(
                ok=False,
                unresolved_keys=[row["key"] for row in rows],
                unresolved=rows,
                error=exc.reason,
                message=str(exc) or None,
            )
        by_key = {_feature_key(self, feature, item): item for item in sources}
        for row in result.get("unresolved", []):
            if not isinstance(row, dict):
                continue
            row.setdefault("reason", row.get("status") or "invalid_item")
            source = by_key.get(str(row.get("key") or ""))
            if source is not None and "item" not in row:
                item = dict(source)
                if not item.get("title"):
                    item["title"] = item.get("series_title") or item.get("show_title") or row.get("key")
                row["item"] = item
        return result


def _feature_key(adapter: Any, feature: str, item: Mapping[str, Any]) -> str:
    from providers.sync.watchlo._common import item_key

    return item_key(adapter, feature, item)


def _float(value: Any, default: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return max(0.0, min(number, 100.0)) if number == number else default


class _WATCHLOOPS:
    def name(self) -> str:
        return "WATCHLO"

    def label(self) -> str:
        return "Watchlo"

    def features(self) -> Mapping[str, bool]:
        return dict(_FEATURES)

    def state_read_features(self) -> Mapping[str, bool]:
        return dict(_FEATURES)

    def capabilities(self) -> Mapping[str, Any]:
        return get_manifest()["capabilities"]

    def is_configured(self, cfg: Mapping[str, Any]) -> bool:
        try:
            block = auth.provider_block(cfg or {}, _current_instance_id(cfg or {}))
        except Exception:
            block = (cfg or {}).get("watchlo") if isinstance(cfg, Mapping) else {}
        return auth.is_configured(block if isinstance(block, Mapping) else {})

    def _adapter(self, cfg: Mapping[str, Any], instance: str | None = None) -> WATCHLOModule:
        return WATCHLOModule(cfg, instance_id=instance)

    def health(self, cfg: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._adapter(cfg).health()

    def build_index(self, cfg: Mapping[str, Any], *, feature: str) -> Mapping[str, dict[str, Any]]:
        return self._adapter(cfg).build_index(feature)

    def add(self, cfg: Mapping[str, Any], items: Iterable[Mapping[str, Any]], *, feature: str, dry_run: bool = False) -> dict[str, Any]:
        return self._adapter(cfg).add(feature, items, dry_run=dry_run)

    def remove(self, cfg: Mapping[str, Any], items: Iterable[Mapping[str, Any]], *, feature: str, dry_run: bool = False) -> dict[str, Any]:
        return self._adapter(cfg).remove(feature, items, dry_run=dry_run)

    def same_watch_adds(self, cfg: Mapping[str, Any], items: Iterable[Mapping[str, Any]], *, feature: str) -> tuple[list[Mapping[str, Any]], list[Mapping[str, Any]]]:
        if feature != "history":
            return list(items), []
        from providers.scrobble.routes import REWATCH_WINDOW_HOURS
        from providers.sync.watchlo._common import same_watch_adds

        return same_watch_adds(self._adapter(cfg), list(items), REWATCH_WINDOW_HOURS * 3600)

    def list_playlist_resources(self, cfg: Mapping[str, Any], *, instance: str | None = None) -> list[Any]:
        return list(_playlists.list_resources(self._adapter(cfg, instance)))

    def get_playlist_snapshot(self, cfg: Mapping[str, Any], playlist_id: str, *, instance: str | None = None) -> Any:
        return _playlists.get_snapshot(self._adapter(cfg, instance), playlist_id)

    def create_playlist(
        self,
        cfg: Mapping[str, Any],
        name: str,
        *,
        media_type: str | None = None,
        items: Iterable[Mapping[str, Any]] | None = None,
        privacy: str | None = None,
        instance: str | None = None,
        dry_run: bool = False,
    ) -> Any:
        return _playlists.create(
            self._adapter(cfg, instance),
            name,
            media_type=media_type,
            items=list(items or []),
            privacy=privacy,
            dry_run=dry_run,
        )

    def rename_playlist(self, cfg: Mapping[str, Any], playlist_id: str, name: str, *, instance: str | None = None, dry_run: bool = False) -> Any:
        return _playlists.rename(self._adapter(cfg, instance), playlist_id, name, dry_run=dry_run)

    def update_playlist_privacy(self, cfg: Mapping[str, Any], playlist_id: str, privacy: str, *, instance: str | None = None, dry_run: bool = False) -> Any:
        return _playlists.set_privacy(self._adapter(cfg, instance), playlist_id, privacy, dry_run=dry_run)

    def delete_playlist(self, cfg: Mapping[str, Any], playlist_id: str, *, instance: str | None = None, dry_run: bool = False) -> dict[str, Any]:
        return _playlists.delete(self._adapter(cfg, instance), playlist_id, dry_run=dry_run)

    def add_playlist_items(self, cfg: Mapping[str, Any], playlist_id: str, items: Iterable[Mapping[str, Any]], *, instance: str | None = None, dry_run: bool = False) -> dict[str, Any]:
        rows = list(items or [])
        if dry_run:
            return {"ok": True, "count": len(rows), "dry_run": True, "unresolved": [], "confirmed_keys": []}
        return _playlists.add(self._adapter(cfg, instance), playlist_id, rows)

    def remove_playlist_items(self, cfg: Mapping[str, Any], playlist_id: str, items: Iterable[Mapping[str, Any]], *, instance: str | None = None, dry_run: bool = False) -> dict[str, Any]:
        rows = list(items or [])
        if dry_run:
            return {"ok": True, "count": len(rows), "dry_run": True, "unresolved": [], "confirmed_keys": []}
        return _playlists.remove(self._adapter(cfg, instance), playlist_id, rows)

    def reorder_playlist_items(self, cfg: Mapping[str, Any], playlist_id: str, ordered_keys: Iterable[str], *, instance: str | None = None, dry_run: bool = False) -> dict[str, Any]:
        keys = list(ordered_keys or [])
        if dry_run:
            return {"ok": True, "count": 0, "reordered": 0, "dry_run": True}
        return _playlists.reorder(self._adapter(cfg, instance), playlist_id, keys)


OPS = _WATCHLOOPS()
