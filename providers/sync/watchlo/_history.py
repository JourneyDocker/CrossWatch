# providers/sync/watchlo/_history.py
# CrossWatch - Watchlo watch history sync
# Copyright (c) 2025-2026 CrossWatch / Cenodude (https://github.com/cenodude/CrossWatch)
from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from cw_platform.history_dates import is_unknown_watch, unknown_watch
from cw_platform.history_events import history_epoch_from_item, history_sync_key, minimal_history_item
from cw_platform.run_control import raise_if_cancelled
from providers.sync._mod_common import build_op_result

from ._common import (
    REMOVE_BATCH_SIZE,
    URL_HISTORY,
    URL_HISTORY_REMOVE,
    WatchloSyncError,
    _log,
    body_of,
    fetch_rows,
    iso_z,
    key_of,
    media_ref,
    not_future,
    parse_media_row,
    post_batch,
    request,
    watched_at,
)

FEATURE = "history"


def _row_to_item(row: Mapping[str, Any]) -> dict[str, Any] | None:
    item = parse_media_row(row)
    if not item:
        return None
    if item.get("type") not in ("movie", "episode"):
        return None
    if row.get("id") not in (None, ""):
        item["_watchlo_history_id"] = str(row.get("id")).strip()
    stamp = iso_z(row.get("watchedAt"))
    if row.get("dateUnknown") is True or not stamp:
        item = unknown_watch(item)
    else:
        item["watched_at"] = stamp
        item["watched"] = True
    return minimal_history_item(item, event_mode=True)


def _key(adapter: Any, item: Mapping[str, Any]) -> str:
    event_mode = bool((getattr(adapter, "config", None) or {}).get("_cw_history_rewatches"))
    return history_sync_key(item, item.get("_cw_event_key"), event_mode=event_mode)


def build_index(adapter: Any) -> dict[str, dict[str, Any]]:
    event_mode = bool((getattr(adapter, "config", None) or {}).get("_cw_history_rewatches"))
    rows = fetch_rows(adapter, URL_HISTORY, keys=("history", "items", "data", "results"), what="history")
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
        item = minimal_history_item(item, event_mode=event_mode)
        key = history_sync_key(item, item.get("_cw_event_key"), event_mode=event_mode)
        if not key:
            skipped += 1
            continue
        if key in out:
            if event_mode:
                suffix = str(item.get("_watchlo_history_id") or len(out))
                key = f"{key}~{suffix}"
                if key in out:
                    skipped += 1
                    continue
                item["_cw_event_key"] = key
            else:
                previous = history_epoch_from_item(out[key])
                current = history_epoch_from_item(item)
                if previous is None or (current is not None and current >= previous):
                    out[key] = item
                continue
        out[key] = item
    _log(FEATURE, "info", "index_done", count=len(out), skipped=skipped, rewatches=event_mode)
    return out


def _payload(item: Mapping[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    typ = str(item.get("type") or "").strip().lower()
    if typ not in ("movie", "episode"):
        return None, "unsupported_type"
    if is_unknown_watch(item):
        return None, "watchlo_unknown_date_unsupported"
    stamp = not_future(watched_at(item))
    if not stamp:
        return None, "missing_watched_at"
    ref = media_ref(item, list_mode=False)
    if ref is None:
        return None, "missing_supported_id"
    return {**ref, "watchedAt": stamp}, None


def _accepted(adapter: Any, items: Iterable[Mapping[str, Any]]) -> tuple[list[tuple[str, dict[str, Any]]], list[str], list[dict[str, Any]]]:
    accepted: list[tuple[str, dict[str, Any]]] = []
    unresolved_keys: list[str] = []
    unresolved: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in items or []:
        if not isinstance(raw, Mapping):
            continue
        key = _key(adapter, raw)
        if not key:
            continue
        if key in seen:
            continue
        seen.add(key)
        payload, hint = _payload(raw)
        if payload is None:
            unresolved_keys.append(key)
            unresolved.append({"key": key, "reason": hint or "invalid_item", "status": hint or "invalid_item"})
            continue
        accepted.append((key, payload))
    return accepted, unresolved_keys, unresolved


def add(adapter: Any, items: Iterable[Mapping[str, Any]], *, dry_run: bool = False) -> dict[str, Any]:
    accepted, unresolved_keys, unresolved = _accepted(adapter, items)
    if dry_run:
        return build_op_result(
            ok=not unresolved_keys,
            count=len(accepted),
            confirmed_keys=[key for key, _ in accepted],
            unresolved_keys=unresolved_keys,
            unresolved=unresolved,
            dry_run=True,
        )
    result = post_batch(adapter, URL_HISTORY, accepted, feature=FEATURE)
    result["unresolved_keys"] = list(dict.fromkeys([*unresolved_keys, *(result.get("unresolved_keys") or [])]))
    result["unresolved"] = unresolved + list(result.get("unresolved") or [])
    result["ok"] = bool(result.get("ok")) and not unresolved
    _log(FEATURE, "info", "write_done", action="add", sent=len(accepted), confirmed=int(result.get("count") or 0), unresolved=len(result["unresolved_keys"]))
    return build_op_result(
        ok=bool(result["ok"]),
        count=int(result.get("count") or 0),
        confirmed_keys=result.get("confirmed_keys") or [],
        unresolved_keys=result["unresolved_keys"],
        unresolved=result["unresolved"],
    )


def _entries(adapter: Any) -> list[dict[str, Any]]:
    rows = fetch_rows(adapter, URL_HISTORY, keys=("history", "items", "data", "results"), what="history")
    out: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        item = _row_to_item(row)
        if not item:
            continue
        history_id = str(item.get("_watchlo_history_id") or row.get("id") or "").strip()
        out.append({"item": item, "id": history_id, "base": key_of(item), "epoch": history_epoch_from_item(item)})
    return out


def remove(adapter: Any, items: Iterable[Mapping[str, Any]], *, dry_run: bool = False) -> dict[str, Any]:
    sources = [item for item in items or [] if isinstance(item, Mapping)]
    if dry_run:
        return build_op_result(
            ok=True,
            count=len(sources),
            confirmed_keys=[_key(adapter, item) for item in sources if _key(adapter, item)],
            unresolved_keys=[],
            unresolved=[],
            dry_run=True,
        )
    event_mode = bool((getattr(adapter, "config", None) or {}).get("_cw_history_rewatches"))
    entries = _entries(adapter)
    by_base: dict[str, list[dict[str, Any]]] = {}
    for entry in entries:
        if entry["base"]:
            by_base.setdefault(entry["base"], []).append(entry)

    confirmed: list[str] = []
    unresolved_keys: list[str] = []
    unresolved: list[dict[str, Any]] = []
    key_ids: dict[str, list[str]] = {}
    for item in sources:
        key = _key(adapter, item)
        if not key:
            continue
        explicit = str(item.get("_watchlo_history_id") or "").strip()
        ids: list[str] = []
        if explicit:
            ids.append(explicit)
        else:
            base = key_of(item)
            matches = list(by_base.get(base, []))
            if not matches:
                confirmed.append(key)
                continue
            if event_mode:
                epoch = history_epoch_from_item(item)
                if epoch is None:
                    unresolved_keys.append(key)
                    unresolved.append({"key": key, "reason": "missing_remote_item_id", "status": "missing_remote_item_id"})
                    continue
                exact = [entry for entry in matches if entry.get("epoch") == epoch]
                if exact:
                    matches = exact
                else:
                    near = sorted((entry for entry in matches if entry.get("epoch") is not None),
                                  key=lambda entry: abs(int(entry["epoch"]) - epoch))
                    matches = [entry for entry in near if abs(int(entry["epoch"]) - epoch) <= 600][:1]
                if not matches:
                    unresolved_keys.append(key)
                    unresolved.append({"key": key, "reason": "missing_remote_item_id", "status": "missing_remote_item_id"})
                    continue
            for entry in matches:
                if entry.get("id"):
                    ids.append(str(entry["id"]))
        ids = [value for value in dict.fromkeys(ids) if value]
        if not ids:
            unresolved_keys.append(key)
            unresolved.append({"key": key, "reason": "missing_remote_item_id", "status": "missing_remote_item_id"})
            continue
        key_ids[key] = ids

    flat_ids: list[str] = []
    for ids in key_ids.values():
        for value in ids:
            if value not in flat_ids:
                flat_ids.append(value)
    failed_keys: set[str] = set()
    for start in range(0, len(flat_ids), REMOVE_BATCH_SIZE):
        batch_ids = flat_ids[start:start + REMOVE_BATCH_SIZE]
        batch_keys = [key for key, ids in key_ids.items() if set(ids) & set(batch_ids)]
        raise_if_cancelled()
        try:
            response = request(adapter, "POST", URL_HISTORY_REMOVE, json={"ids": [_coerce_id(value) for value in batch_ids]})
            body = body_of(response)
            if not isinstance(body, Mapping):
                body = {}
        except WatchloSyncError as exc:
            failed_keys.update(batch_keys)
            unresolved_keys.extend(batch_keys)
            unresolved.extend({"key": key, "reason": exc.reason, "status": exc.reason, "error": str(exc) or None} for key in batch_keys)
            _log(FEATURE, "warn", "write_failed", action="remove", keys=len(batch_keys), reason=exc.reason)
            continue
        for key in batch_keys:
            if key not in failed_keys:
                confirmed.append(key)
    result = build_op_result(
        ok=not unresolved_keys,
        count=len(dict.fromkeys(confirmed)),
        confirmed_keys=confirmed,
        unresolved_keys=list(dict.fromkeys(unresolved_keys)),
        unresolved=unresolved,
    )
    _log(FEATURE, "info", "write_done", action="remove", confirmed=int(result.get("count") or 0), unresolved=len(result["unresolved_keys"]))
    return result


def _coerce_id(value: str) -> int | str:
    text = str(value or "").strip()
    return int(text) if text.isdigit() else text
