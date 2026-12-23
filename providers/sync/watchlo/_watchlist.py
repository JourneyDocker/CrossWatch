# providers/sync/watchlo/_watchlist.py
# CrossWatch - Watchlo watchlist sync
# Copyright (c) 2025-2026 CrossWatch / Cenodude (https://github.com/cenodude/CrossWatch)
from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from cw_platform.run_control import raise_if_cancelled
from providers.sync._mod_common import build_op_result

from ._common import (
    REMOVE_BATCH_SIZE,
    URL_WATCHLIST_ITEMS,
    WatchloSyncError,
    _log,
    body_of,
    fetch_rows,
    key_of,
    list_row_to_item,
    post_batch,
    request,
    write_list_ref,
)

FEATURE = "watchlist"


def _rows(adapter: Any) -> list[Mapping[str, Any]]:
    rows = fetch_rows(adapter, URL_WATCHLIST_ITEMS, keys=("items", "watchlist", "data", "results"), what="watchlist")
    return [row for row in rows if isinstance(row, Mapping)]


def build_index(adapter: Any) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    skipped = 0
    for index, row in enumerate(_rows(adapter)):
        item, _list_id = list_row_to_item(row, index=index)
        if not item:
            skipped += 1
            continue
        key = key_of(item)
        if not key:
            skipped += 1
            continue
        out[key] = item
    _log(FEATURE, "info", "index_done", count=len(out), skipped=skipped)
    return out


def _accepted(adapter: Any, items: Iterable[Mapping[str, Any]]) -> tuple[list[tuple[str, dict[str, Any]]], list[str], list[dict[str, Any]]]:
    accepted: list[tuple[str, dict[str, Any]]] = []
    unresolved_keys: list[str] = []
    unresolved: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in items or []:
        if not isinstance(raw, Mapping):
            continue
        key = key_of(raw)
        if not key:
            continue
        if key in seen:
            continue
        seen.add(key)
        try:
            payload = write_list_ref(adapter, raw)
        except WatchloSyncError as exc:
            unresolved_keys.append(key)
            unresolved.append({"key": key, "reason": exc.reason, "status": exc.reason, "error": str(exc) or None})
            continue
        if payload is None:
            unresolved_keys.append(key)
            unresolved.append({"key": key, "reason": "missing_supported_id", "status": "missing_supported_id"})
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
    result = post_batch(adapter, URL_WATCHLIST_ITEMS, accepted, feature=FEATURE)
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


def _remote_ids(adapter: Any) -> dict[str, str]:
    out: dict[str, str] = {}
    for index, row in enumerate(_rows(adapter)):
        item, list_id = list_row_to_item(row, index=index)
        if not item:
            continue
        key = key_of(item)
        if key and list_id:
            out.setdefault(key, list_id)
    return out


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
    remote = _remote_ids(adapter)
    confirmed: list[str] = []
    unresolved_keys: list[str] = []
    unresolved: list[dict[str, Any]] = []
    targets: dict[str, list[str]] = {}
    for item in sources:
        key = key_of(item)
        if not key:
            continue
        explicit = str(item.get("_watchlo_list_item_id") or "").strip()
        item_id = explicit or remote.get(key, "")
        if not item_id:
            if key in remote:
                unresolved_keys.append(key)
                unresolved.append({"key": key, "reason": "missing_remote_item_id", "status": "missing_remote_item_id"})
            else:
                # Nothing matching the title in the remote list means it is already gone.
                confirmed.append(key)
            continue
        targets.setdefault(item_id, []).append(key)
    if targets:
        ids = list(targets.keys())
        for start in range(0, len(ids), REMOVE_BATCH_SIZE):
            batch_ids = ids[start:start + REMOVE_BATCH_SIZE]
            keys = []
            for item_id in batch_ids:
                keys.extend(targets[item_id])
            raise_if_cancelled()
            try:
                response = request(adapter, "DELETE", URL_WATCHLIST_ITEMS, json={"itemIds": [_coerce_id(item_id) for item_id in batch_ids]})
                body = body_of(response)
                if not isinstance(body, Mapping):
                    body = {}
            except WatchloSyncError as exc:
                unresolved_keys.extend(keys)
                unresolved.extend({"key": key, "reason": exc.reason, "status": exc.reason, "error": str(exc) or None} for key in keys)
                _log(FEATURE, "warn", "write_failed", action="remove", keys=len(keys), reason=exc.reason)
                continue
            not_found = body.get("notFound") if isinstance(body.get("notFound"), list) else []
            # notFound ids are already absent, which is the desired end state.
            _ = not_found
            confirmed.extend(keys)
    result = build_op_result(
        ok=not unresolved_keys,
        count=len(confirmed),
        confirmed_keys=confirmed,
        unresolved_keys=list(dict.fromkeys(unresolved_keys)),
        unresolved=unresolved,
    )
    _log(FEATURE, "info", "write_done", action="remove", confirmed=len(confirmed), unresolved=len(result["unresolved_keys"]))
    return result


def _coerce_id(value: str) -> int | str:
    text = str(value or "").strip()
    return int(text) if text.isdigit() else text
