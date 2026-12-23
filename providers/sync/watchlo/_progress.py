# providers/sync/watchlo/_progress.py
# CrossWatch - Watchlo playback resume points
# Copyright (c) 2025-2026 CrossWatch / Cenodude (https://github.com/cenodude/CrossWatch)
from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from cw_platform.run_control import raise_if_cancelled
from providers.sync._mod_common import build_op_result
from providers.sync._progress_policy import as_epoch

from ._common import (
    URL_PLAYBACK,
    URL_PLAYBACK_ITEM,
    WatchloSyncError,
    _log,
    fetch_rows,
    iso_z,
    key_of,
    media_ref,
    parse_media_row,
    progress_values,
    request,
)

FEATURE = "progress"


def _row_to_item(row: Mapping[str, Any]) -> dict[str, Any] | None:
    item = parse_media_row(row)
    if not item or item.get("type") not in ("movie", "episode"):
        return None
    position, duration, percent = progress_values(row)
    if percent is None or percent <= 0 or percent >= 100:
        return None
    if position is not None and position > 0:
        item["progress_ms"] = int(position)
    if duration is not None and duration > 0:
        item["duration_ms"] = int(duration)
    item["progress_percent"] = round(float(percent), 3)
    updated = iso_z(row.get("updatedAt") or row.get("updated_at") or row.get("progressAt") or row.get("progress_at"))
    if updated:
        item["progress_at"] = updated
    playback_id = row.get("id") if row.get("playbackId") in (None, "") else row.get("playbackId")
    if playback_id not in (None, ""):
        item["_watchlo_playback_id"] = str(playback_id).strip()
    return item


def build_index(adapter: Any) -> dict[str, dict[str, Any]]:
    rows = fetch_rows(adapter, URL_PLAYBACK, keys=("playback", "items", "data", "results"), what="progress")
    out: dict[str, dict[str, Any]] = {}
    skipped = 0
    for row in rows:
        if not isinstance(row, Mapping):
            skipped += 1
            continue
        item = _row_to_item(row)
        if not item:
            skipped += 1
            continue
        key = key_of(item)
        if not key:
            skipped += 1
            continue
        previous = out.get(key)
        if previous is not None:
            if (as_epoch(item.get("progress_at")) or 0) < (as_epoch(previous.get("progress_at")) or 0):
                continue
        out[key] = item
    _log(FEATURE, "info", "index_done", count=len(out), skipped=skipped)
    return out


def _payload(item: Mapping[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    if str(item.get("type") or "").strip().lower() not in ("movie", "episode"):
        return None, "unsupported_type"
    ref = media_ref(item, list_mode=False)
    if ref is None:
        return None, "missing_supported_id"
    position, duration, percent = progress_values(item)
    if duration is None or duration <= 0:
        return None, "missing_duration"
    if position is None or position <= 0:
        if percent is not None and percent > 0 and duration:
            position = int(round((percent / 100.0) * float(duration)))
        else:
            return None, "missing_position"
    if position <= 0:
        return None, "missing_position"
    return {"item": ref, "positionMs": int(min(position, duration)), "durationMs": int(duration)}, None


def add(adapter: Any, items: Iterable[Mapping[str, Any]], *, dry_run: bool = False) -> dict[str, Any]:
    confirmed: list[str] = []
    unresolved_keys: list[str] = []
    unresolved: list[dict[str, Any]] = []
    prepared: list[tuple[str, dict[str, Any]]] = []
    seen: set[str] = set()
    for raw in items or []:
        if not isinstance(raw, Mapping):
            continue
        key = key_of(raw)
        if not key or key in seen:
            continue
        seen.add(key)
        payload, hint = _payload(raw)
        if payload is None:
            unresolved_keys.append(key)
            unresolved.append({"key": key, "reason": hint or "invalid_item", "status": hint or "invalid_item"})
            continue
        prepared.append((key, payload))
    if dry_run:
        return build_op_result(
            ok=not unresolved_keys,
            count=len(prepared),
            confirmed_keys=[key for key, _ in prepared],
            unresolved_keys=unresolved_keys,
            unresolved=unresolved,
            dry_run=True,
        )
    stop_reason = ""
    for index, (key, payload) in enumerate(prepared):
        if stop_reason:
            unresolved_keys.append(key)
            unresolved.append({"key": key, "reason": stop_reason, "status": stop_reason})
            continue
        raise_if_cancelled()
        try:
            request(adapter, "PUT", URL_PLAYBACK, json=payload)
            confirmed.append(key)
        except WatchloSyncError as exc:
            unresolved_keys.append(key)
            unresolved.append({"key": key, "reason": exc.reason, "status": exc.reason, "error": str(exc) or None})
            if exc.status_code in (401, 403, 429) or exc.status_code >= 500:
                stop_reason = exc.reason
            _log(FEATURE, "warn", "write_failed", action="add", key=key, reason=exc.reason)
    result = build_op_result(
        ok=not unresolved_keys,
        count=len(confirmed),
        confirmed_keys=confirmed,
        unresolved_keys=list(dict.fromkeys(unresolved_keys)),
        unresolved=unresolved,
    )
    _log(FEATURE, "info", "write_done", action="add", sent=len(prepared), confirmed=len(confirmed), unresolved=len(result["unresolved_keys"]))
    return result


def remove(adapter: Any, items: Iterable[Mapping[str, Any]], *, dry_run: bool = False) -> dict[str, Any]:
    sources = [item for item in items or [] if isinstance(item, Mapping)]
    if dry_run:
        return build_op_result(
            ok=True,
            count=len(sources),
            confirmed_keys=[key_of(item) for item in sources if key_of(item)],
            unresolved_keys=[],
            unresolved=[],
            dry_run=True,
        )
    current: dict[str, dict[str, Any]] | None = None
    confirmed: list[str] = []
    unresolved_keys: list[str] = []
    unresolved: list[dict[str, Any]] = []
    for raw in sources:
        key = key_of(raw)
        if not key:
            continue
        playback_id = str(raw.get("_watchlo_playback_id") or "").strip()
        if not playback_id:
            if current is None:
                current = build_index(adapter)
            hit = current.get(key)
            if hit is None:
                confirmed.append(key)
                continue
            playback_id = str(hit.get("_watchlo_playback_id") or "").strip()
        if not playback_id:
            unresolved_keys.append(key)
            unresolved.append({"key": key, "reason": "missing_remote_item_id", "status": "missing_remote_item_id"})
            continue
        raise_if_cancelled()
        try:
            request(adapter, "DELETE", URL_PLAYBACK_ITEM.format(id=playback_id))
            confirmed.append(key)
        except WatchloSyncError as exc:
            if exc.status_code == 404:
                confirmed.append(key)
                continue
            unresolved_keys.append(key)
            unresolved.append({"key": key, "reason": exc.reason, "status": exc.reason, "error": str(exc) or None})
            _log(FEATURE, "warn", "write_failed", action="remove", key=key, reason=exc.reason)
    result = build_op_result(
        ok=not unresolved_keys,
        count=len(dict.fromkeys(confirmed)),
        confirmed_keys=confirmed,
        unresolved_keys=list(dict.fromkeys(unresolved_keys)),
        unresolved=unresolved,
    )
    _log(FEATURE, "info", "write_done", action="remove", confirmed=int(result.get("count") or 0), unresolved=len(result["unresolved_keys"]))
    return result
