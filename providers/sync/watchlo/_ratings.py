# providers/sync/watchlo/_ratings.py
# CrossWatch - Watchlo ratings sync
# Copyright (c) 2025-2026 CrossWatch / Cenodude (https://github.com/cenodude/CrossWatch)
from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from providers.sync._mod_common import build_op_result

from ._common import (
    URL_RATINGS,
    URL_RATINGS_REMOVE,
    WatchloSyncError,
    _log,
    fetch_rows,
    iso_z,
    key_of,
    media_ref,
    parse_media_row,
    post_batch,
    rating_value,
)

FEATURE = "ratings"


def _row_to_item(row: Mapping[str, Any]) -> dict[str, Any] | None:
    item = parse_media_row(row, seasons=True)
    if not item or item.get("type") not in ("movie", "show", "season", "episode"):
        return None
    rating = rating_value(row.get("rating"))
    if rating is None:
        return None
    item["rating"] = rating
    rated_at = iso_z(row.get("ratedAt") or row.get("rated_at"))
    if rated_at:
        item["rated_at"] = rated_at
    return item


def build_index(adapter: Any) -> dict[str, dict[str, Any]]:
    rows = fetch_rows(adapter, URL_RATINGS, keys=("ratings", "items", "data", "results"), what="ratings")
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
        if key:
            out[key] = item
        else:
            skipped += 1
    _log(FEATURE, "info", "index_done", count=len(out), skipped=skipped)
    return out


def _payload(item: Mapping[str, Any], *, remove: bool) -> tuple[dict[str, Any] | None, str | None]:
    ref = media_ref(item, list_mode=False)
    if ref is None:
        return None, "missing_supported_id"
    payload = dict(ref)
    if remove:
        return payload, None
    rating = rating_value(item.get("rating"))
    if rating is None:
        return None, "missing_or_invalid_rating"
    payload["rating"] = rating
    rated_at = iso_z(item.get("rated_at") or item.get("ratedAt"))
    if rated_at:
        payload["ratedAt"] = rated_at
    return payload, None


def _accepted(items: Iterable[Mapping[str, Any]], *, remove: bool) -> tuple[list[tuple[str, dict[str, Any]]], list[str], list[dict[str, Any]]]:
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
        payload, hint = _payload(raw, remove=remove)
        if payload is None:
            unresolved_keys.append(key)
            unresolved.append({"key": key, "reason": hint or "invalid_item", "status": hint or "invalid_item"})
            continue
        accepted.append((key, payload))
    return accepted, unresolved_keys, unresolved


def _write(adapter: Any, items: Iterable[Mapping[str, Any]], *, remove: bool, dry_run: bool = False) -> dict[str, Any]:
    accepted, unresolved_keys, unresolved = _accepted(items, remove=remove)
    if dry_run:
        return build_op_result(
            ok=not unresolved_keys,
            count=len(accepted),
            confirmed_keys=[key for key, _ in accepted],
            unresolved_keys=unresolved_keys,
            unresolved=unresolved,
            dry_run=True,
        )
    path = URL_RATINGS_REMOVE if remove else URL_RATINGS
    result = post_batch(adapter, path, accepted, feature=FEATURE)
    result["unresolved_keys"] = list(dict.fromkeys([*unresolved_keys, *(result.get("unresolved_keys") or [])]))
    result["unresolved"] = unresolved + list(result.get("unresolved") or [])
    result["ok"] = bool(result.get("ok")) and not unresolved
    _log(FEATURE, "info", "write_done", action="remove" if remove else "add", sent=len(accepted), confirmed=int(result.get("count") or 0), unresolved=len(result["unresolved_keys"]))
    return build_op_result(
        ok=bool(result["ok"]),
        count=int(result.get("count") or 0),
        confirmed_keys=result.get("confirmed_keys") or [],
        unresolved_keys=result["unresolved_keys"],
        unresolved=result["unresolved"],
    )


def add(adapter: Any, items: Iterable[Mapping[str, Any]], *, dry_run: bool = False) -> dict[str, Any]:
    return _write(adapter, items, remove=False, dry_run=dry_run)


def remove(adapter: Any, items: Iterable[Mapping[str, Any]], *, dry_run: bool = False) -> dict[str, Any]:
    return _write(adapter, items, remove=True, dry_run=dry_run)
