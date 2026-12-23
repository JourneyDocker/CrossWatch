# services/playback_progress/adapters/watchlo.py
# CrossWatch - Watchlo Playback Progress Adapter
# Copyright (c) 2025-2026 CrossWatch / Cenodude (https://github.com/cenodude/CrossWatch)
from __future__ import annotations

from typing import Any, Mapping, cast

from cw_platform.id_map import canonical_key, minimal as id_minimal
from providers.sync._mod_WATCHLO import OPS, WATCHLOModule
from providers.sync.watchlo._common import WatchloSyncError, progress_values

from ..models import PlaybackActionResult, PlaybackCapabilities, PlaybackListResult, PlaybackRecord, clean_mapping, utc_now_iso
from .base import PlaybackProgressAdapter, public_failure


def _mapping(value: Any) -> Mapping[str, Any]:
    return cast(Mapping[str, Any], value) if isinstance(value, Mapping) else {}


def _num(value: Any) -> int | None:
    try:
        if value is None or value == "":
            return None
        return int(float(str(value).strip()))
    except Exception:
        return None


def _float(value: Any) -> float | None:
    try:
        if value is None or value == "":
            return None
        return float(str(value).strip())
    except Exception:
        return None


def _progress_item(record: Mapping[str, Any]) -> dict[str, Any]:
    meta = _mapping(record.get("provider_metadata"))
    stored = meta.get("history_item") or meta.get("progress_item")
    if isinstance(stored, Mapping):
        item = clean_mapping(stored)
    else:
        media_type = str(record.get("media_type") or "").strip().lower()
        ids = clean_mapping(_mapping(record.get("ids")))
        item = {
            "type": "episode" if media_type in {"episode", "anime_episode"} else "movie",
            "ids": ids,
            "title": record.get("episode_title") or record.get("title") or record.get("series_title"),
            "year": record.get("year"),
        }
        if item["type"] == "episode":
            item["show_ids"] = clean_mapping(_mapping(meta.get("show_ids"))) or ids
            item["series_title"] = record.get("series_title")
            item["season"] = record.get("season")
            item["episode"] = record.get("episode")
        item = clean_mapping(item)
    remote_id = str(record.get("remote_id") or "").strip()
    if remote_id and not item.get("_watchlo_playback_id"):
        item["_watchlo_playback_id"] = remote_id
    return item


class WatchloPlaybackAdapter(PlaybackProgressAdapter):
    provider = "watchlo"
    provider_label = "Watchlo"
    ops = OPS

    def capabilities(self, config_view: Mapping[str, Any], *, instance_id: str, instance_label: str) -> PlaybackCapabilities:
        try:
            configured = bool(OPS.is_configured({**config_view, "_cw_provider_instance": instance_id}))
        except Exception:
            configured = False
        caps = _mapping(OPS.capabilities())
        progress = _mapping(caps.get("progress"))
        history = _mapping(caps.get("history"))
        types = _mapping(progress.get("types"))
        reason = "" if configured else "Watchlo is not connected for this instance."
        return PlaybackCapabilities(
            provider=self.provider,
            provider_label=self.provider_label,
            instance_id=instance_id,
            instance_label=instance_label,
            configured=configured,
            read=bool(configured and progress.get("read")),
            remove_progress=bool(configured and progress.get("remove")),
            mark_watched=bool(configured and history.get("write")),
            update_progress=bool(configured and progress.get("upsert")),
            bulk_remove_progress=bool(configured and progress.get("remove")),
            bulk_mark_watched=bool(configured and history.get("write")),
            bulk_update_progress=bool(configured and progress.get("upsert")),
            supports_movies=bool(configured and types.get("movies")),
            supports_episodes=bool(configured and types.get("episodes")),
            supports_anime=False,
            reason=reason,
        )

    def list_progress(
        self,
        config_view: Mapping[str, Any],
        *,
        instance_id: str,
        instance_label: str,
        force_refresh: bool = False,
    ) -> PlaybackListResult:
        caps = self.capabilities(config_view, instance_id=instance_id, instance_label=instance_label)
        if not caps.read:
            return PlaybackListResult(False, self.provider, instance_id, error_code="unsupported" if caps.configured else "not_configured", message=caps.reason or "Watchlo does not support playback listing.")
        try:
            index = WATCHLOModule(config_view, instance_id).build_index("progress") or {}
        except WatchloSyncError as exc:
            return PlaybackListResult(False, self.provider, instance_id, error_code=exc.reason, message=str(exc) or "Watchlo progress request failed.", remote_status=exc.status_code or None, retryable=exc.status_code in (429, 500, 502, 503, 504) or bool(exc.retry_after))
        except Exception:
            return PlaybackListResult(False, self.provider, instance_id, error_code="provider_error", message="Watchlo progress request failed.", retryable=True)
        items = [self._record(key, item, instance_id, instance_label, caps) for key, item in dict(index).items() if isinstance(item, Mapping)]
        return PlaybackListResult(True, self.provider, instance_id, items=[item for item in items if item], refreshed_at=utc_now_iso())

    def _record(self, key: Any, item: Mapping[str, Any], instance_id: str, instance_label: str, caps: PlaybackCapabilities) -> PlaybackRecord | None:
        mini = id_minimal(item)
        typ = str(mini.get("type") or item.get("type") or "").strip().lower()
        media_type = "episode" if typ == "episode" else "movie"
        ids = clean_mapping(_mapping(mini.get("ids") or item.get("ids")))
        show_ids = clean_mapping(_mapping(mini.get("show_ids") or item.get("show_ids")))
        title = str(mini.get("title") or item.get("title") or item.get("series_title") or "").strip()
        series_title = str(mini.get("series_title") or item.get("series_title") or "").strip()
        progress = _float(item.get("progress_percent"))
        if progress is None:
            _, _, computed = progress_values(item)
            progress = computed
        if progress is not None:
            progress = round(max(0.0, min(100.0, progress)), 3)
        canonical = canonical_key(mini) or str(key or "")
        duration_ms = _num(item.get("duration_ms"))
        duration_seconds = round(duration_ms / 1000) if duration_ms and duration_ms > 0 else None
        if not canonical or progress is None:
            return None
        episode_title = title if media_type == "episode" and title != series_title else ""
        return PlaybackRecord(
            provider=self.provider,
            provider_label=self.provider_label,
            instance_id=instance_id,
            instance_label=instance_label,
            remote_id=str(item.get("_watchlo_playback_id") or key or ""),
            canonical_key=canonical,
            media_type=media_type,
            title=series_title or title,
            episode_title=episode_title,
            series_title=series_title,
            season=_num(mini.get("season") or item.get("season")),
            episode=_num(mini.get("episode") or item.get("episode")),
            year=_num(mini.get("year") or item.get("year")),
            ids=ids,
            progress_percent=progress,
            duration_seconds=duration_seconds,
            remaining_seconds=max(0, round(duration_seconds * (100 - progress) / 100)) if duration_seconds else None,
            progress_at=str(item.get("progress_at") or "").strip() or None,
            updated_at=str(item.get("progress_at") or "").strip() or None,
            source_app="Watchlo",
            can_remove_progress=bool(caps.remove_progress),
            can_mark_watched=bool(caps.mark_watched),
            can_update_progress=bool(caps.update_progress),
            capability_messages=[] if caps.configured else [caps.reason],
            provider_metadata={"history_item": clean_mapping(item), "show_ids": show_ids, "duration_ms": duration_ms or 0},
        )

    def remove_progress(self, config_view: Mapping[str, Any], record: Mapping[str, Any], *, instance_id: str, instance_label: str) -> PlaybackActionResult:
        return self._apply(config_view, record, instance_id=instance_id, operation="remove_progress")

    def _apply(self, config_view: Mapping[str, Any], record: Mapping[str, Any], *, instance_id: str, operation: str, progress_percent: float | None = None, watched_at: str | None = None) -> PlaybackActionResult:
        item = _progress_item(record)
        meta = _mapping(record.get("provider_metadata"))
        if operation == "update_progress":
            if progress_percent is None or not 0 < float(progress_percent) < 100:
                return public_failure(provider=self.provider, instance_id=instance_id, operation=operation, error_code="invalid_progress", message="A valid playback position is required.")
            duration_ms = _num(meta.get("duration_ms")) or _num(item.get("duration_ms"))
            if not duration_ms:
                duration_seconds = _num(record.get("duration_seconds"))
                duration_ms = duration_seconds * 1000 if duration_seconds else None
            percent = round(max(0.0, min(100.0, float(progress_percent))), 3)
            item["progress_percent"] = percent
            item["progress_at"] = utc_now_iso()
            if duration_ms and duration_ms > 0:
                item["duration_ms"] = duration_ms
                item["progress_ms"] = max(1, min(duration_ms - 1, round((percent / 100.0) * duration_ms)))
        elif operation == "mark_watched":
            item["watched_at"] = watched_at or utc_now_iso()
        try:
            module = WATCHLOModule(config_view, instance_id)
            if operation == "remove_progress":
                result = module.remove("progress", [item])
            else:
                result = module.add("progress" if operation == "update_progress" else "history", [item])
        except WatchloSyncError as exc:
            return public_failure(provider=self.provider, instance_id=instance_id, operation=operation, error_code=exc.reason, message=str(exc) or "Watchlo update failed.", remote_status=exc.status_code or None, retryable=exc.status_code in (429, 500, 502, 503, 504) or bool(exc.retry_after))
        ok = bool(result.get("ok"))
        failure = next(iter(result.get("unresolved") or []), {})
        return PlaybackActionResult(
            ok=ok,
            provider=self.provider,
            instance_id=instance_id,
            operation=operation,
            remote_id=str(record.get("remote_id") or ""),
            canonical_key=str(record.get("canonical_key") or ""),
            status="applied" if ok else "failed",
            message="Watchlo updated." if ok else str(failure.get("message") or failure.get("reason") or "Watchlo update failed."),
            error_code="" if ok else str(failure.get("reason") or "write_not_verified"),
            history_result=result if operation == "mark_watched" else None,
        )

    def mark_watched(self, config_view: Mapping[str, Any], record: Mapping[str, Any], *, instance_id: str, instance_label: str, watched_at: str | None = None) -> PlaybackActionResult:
        return self._apply(config_view, record, instance_id=instance_id, operation="mark_watched", watched_at=watched_at)

    def update_progress(self, config_view: Mapping[str, Any], record: Mapping[str, Any], progress_percent: float, *, instance_id: str, instance_label: str) -> PlaybackActionResult:
        return self._apply(config_view, record, instance_id=instance_id, operation="update_progress", progress_percent=progress_percent)


__all__ = ["WatchloPlaybackAdapter"]
