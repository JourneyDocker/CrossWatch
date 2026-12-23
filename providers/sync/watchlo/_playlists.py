# providers/sync/watchlo/_playlists.py
# CrossWatch - Watchlo lists as playlists
# Copyright (c) 2025-2026 CrossWatch / Cenodude (https://github.com/cenodude/CrossWatch)
from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from cw_platform.id_map import canonical_key, minimal as id_minimal
from cw_platform.interactive_reads import retained_read
from cw_platform.playlists import (
    PLAYLIST_KIND_REGULAR,
    PlaylistItem,
    PlaylistReadOnlyError,
    PlaylistResource,
    PlaylistSnapshot,
    PlaylistUnavailableError,
)
from cw_platform.run_control import raise_if_cancelled

from .._playlist_memo import memo_drop, memo_get, memo_put
from ._common import (
    LIST_ITEMS_PUT_MAX,
    REMOVE_BATCH_SIZE,
    URL_LIST,
    URL_LIST_ITEMS,
    URL_LISTS,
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

FEATURE = "playlists"
PROVIDER = "WATCHLO"
MEDIA_TYPES = ("movies", "shows", "seasons", "episodes")
_BUILTIN = {"watchlist", "binge-queue"}
_MEMO_MAX_AGE = 6 * 3600.0


def _instance_id(adapter: Any) -> str:
    return str(getattr(adapter, "instance_id", None) or "default")


def _first(*values: Any) -> Any:
    for value in values:
        if value not in (None, "", [], {}):
            return value
    return None


def _list_id(row: Mapping[str, Any]) -> str:
    slug = str(row.get("slug") or "").strip().lower()
    raw = _first(row.get("id"), row.get("listId"), row.get("list_id"), row.get("slug"))
    if slug in _BUILTIN:
        return slug
    return str(raw or "").strip()


def _resource_from_row(adapter: Any, row: Mapping[str, Any]) -> PlaylistResource | None:
    if not isinstance(row, Mapping):
        return None
    list_id = _list_id(row)
    if not list_id:
        return None
    slug = str(row.get("slug") or "").strip().lower()
    builtin = list_id in _BUILTIN or slug in _BUILTIN
    name = str(_first(row.get("name"), row.get("title"), list_id) or list_id).strip()
    count = row.get("itemCount") if row.get("itemCount") is not None else row.get("item_count")
    try:
        item_count = int(count) if count is not None else None
    except (TypeError, ValueError):
        item_count = None
    extra: dict[str, Any] = {
        "endpoint_type": "playlist",
        "raw_id": str(_first(row.get("id"), list_id)),
        "slug": slug,
        "description": str(row.get("description") or "").strip(),
        "privacy": str(row.get("privacy") or "private").strip().lower() or "private",
        "auto_remove_watched": bool(row.get("autoRemoveWatched", row.get("auto_remove_watched", False))),
        "updated_at": str(row.get("updatedAt") or row.get("updated_at") or "").strip(),
        "builtin": builtin,
        "can_rename": True,
        "can_delete": not builtin,
    }
    if item_count is not None:
        extra["item_count"] = item_count
    return PlaylistResource(
        provider=PROVIDER,
        id=list_id,
        name=name,
        instance=_instance_id(adapter),
        kind=PLAYLIST_KIND_REGULAR,
        can_read=True,
        can_add=True,
        can_remove=True,
        can_reorder=True,
        media_types=MEDIA_TYPES,
        extra=extra,
    )


@retained_read
def list_resources(adapter: Any) -> list[PlaylistResource]:
    rows = fetch_rows(adapter, URL_LISTS, keys=("lists", "items", "data", "results"), what="playlists_resources")
    out: list[PlaylistResource] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        res = _resource_from_row(adapter, row)
        if res is not None:
            out.append(res)
    _log(FEATURE, "info", "list_resources_done", count=len(out))
    return out


def _find_resource(adapter: Any, playlist_id: Any) -> PlaylistResource | None:
    lid = str(playlist_id or "").strip()
    if not lid:
        return None
    for res in list_resources(adapter):
        if res.id == lid or str(res.extra.get("slug") or "").lower() == lid.lower():
            return res
    return None


def _detail(adapter: Any, list_id: str) -> PlaylistResource:
    try:
        response = request(adapter, "GET", URL_LIST.format(id=list_id))
        body = body_of(response)
    except WatchloSyncError as exc:
        if exc.status_code in (400, 403, 404):
            raise PlaylistUnavailableError(f"The Watchlo list {list_id} is private or no longer exists") from None
        raise PlaylistUnavailableError(f"Watchlo list lookup failed: {exc.reason}") from None
    row = body.get("list") if isinstance(body, Mapping) and isinstance(body.get("list"), Mapping) else body
    res = _resource_from_row(adapter, row) if isinstance(row, Mapping) else None
    if res is None:
        res = _find_resource(adapter, list_id)
    if res is None:
        raise PlaylistUnavailableError(f"The Watchlo list {list_id} is private or no longer exists")
    return res


def _items(adapter: Any, list_id: str) -> list[PlaylistItem]:
    rows = fetch_rows(adapter, URL_LIST_ITEMS.format(id=list_id), keys=("items", "data", "results"), what="playlists_items")
    items: list[PlaylistItem] = []
    for index, row in enumerate(rows):
        if not isinstance(row, Mapping):
            continue
        item, list_item_id = list_row_to_item(row, index=index)
        if not item:
            continue
        position = item.get("_watchlo_position")
        if not isinstance(position, int) or position <= 0:
            position = len(items) + 1
        items.append(PlaylistItem.from_media(
            item,
            playlist_item_id=list_item_id or None,
            position=position,
            provider_media_id=str(item.get("_watchlo_media_id") or list_item_id or ""),
        ))
    return items


def _stamp(resource: PlaylistResource) -> tuple[str, Any] | None:
    updated = str(resource.extra.get("updated_at") or "").strip()
    if not updated:
        return None
    return (updated, resource.extra.get("item_count"))


def get_snapshot(adapter: Any, playlist_id: Any) -> PlaylistSnapshot:
    lid = str(playlist_id or "").strip()
    if not lid:
        raise PlaylistUnavailableError("Missing Watchlo list id")
    resource = _find_resource(adapter, lid) or _detail(adapter, lid)
    stamp = _stamp(resource)
    cached = memo_get("watchlo", _instance_id(adapter), resource.id, stamp, max_age=_MEMO_MAX_AGE)
    if cached is not None:
        _log(FEATURE, "info", "snapshot_unchanged", list_id=resource.id, count=len(cached))
        return PlaylistSnapshot(resource=resource, items=cached, checkpoint=None)
    items = _items(adapter, resource.id)
    memo_put("watchlo", _instance_id(adapter), resource.id, stamp, items)
    _log(FEATURE, "info", "snapshot_done", list_id=resource.id, count=len(items))
    return PlaylistSnapshot(resource=resource, items=items, checkpoint=None)


def create(
    adapter: Any,
    name: str,
    *,
    media_type: str | None = None,
    items: Sequence[Mapping[str, Any]] | None = None,
    privacy: str | None = None,
    dry_run: bool = False,
) -> PlaylistResource:
    title = str(name or "").strip()[:100]
    if not title:
        raise ValueError("playlist name required")
    visibility = "public" if str(privacy or "").strip().lower() == "public" else "private"
    if dry_run:
        return PlaylistResource(
            provider=PROVIDER,
            id="",
            name=title,
            instance=_instance_id(adapter),
            can_add=True,
            can_remove=True,
            can_reorder=True,
            media_types=MEDIA_TYPES,
            extra={"privacy": visibility, "endpoint_type": "playlist"},
        )
    response = request(adapter, "POST", URL_LISTS, json={"name": title, "privacy": visibility})
    body = body_of(response)
    row = body.get("list") if isinstance(body, Mapping) and isinstance(body.get("list"), Mapping) else body
    resource = _resource_from_row(adapter, row) if isinstance(row, Mapping) else None
    if resource is None:
        raise RuntimeError("Watchlo did not return the new list")
    if items:
        add(adapter, resource.id, items)
    _log(FEATURE, "info", "create_done", list_id=resource.id)
    return resource


def _writable(adapter: Any, playlist_id: Any) -> PlaylistResource:
    resource = _find_resource(adapter, playlist_id) or _detail(adapter, str(playlist_id or "").strip())
    if not resource.can_add and not resource.can_remove:
        raise PlaylistReadOnlyError(f"The Watchlo list {resource.name or resource.id} is read only")
    return resource


def rename(adapter: Any, playlist_id: Any, name: str, *, dry_run: bool = False) -> PlaylistResource:
    title = str(name or "").strip()[:100]
    if not title:
        raise ValueError("playlist name required")
    resource = _writable(adapter, playlist_id)
    if dry_run:
        return PlaylistResource(
            provider=PROVIDER,
            id=resource.id,
            name=title,
            instance=resource.instance,
            kind=resource.kind,
            can_add=resource.can_add,
            can_remove=resource.can_remove,
            can_reorder=resource.can_reorder,
            media_types=resource.media_types,
            extra=dict(resource.extra),
        )
    response = request(adapter, "PATCH", URL_LIST.format(id=resource.id), json={"name": title})
    body = body_of(response)
    row = body.get("list") if isinstance(body, Mapping) and isinstance(body.get("list"), Mapping) else body
    updated = _resource_from_row(adapter, row) if isinstance(row, Mapping) else None
    memo_drop("watchlo", _instance_id(adapter), resource.id)
    _log(FEATURE, "info", "rename_done", list_id=resource.id)
    return updated or resource


def set_privacy(adapter: Any, playlist_id: Any, privacy: str, *, dry_run: bool = False) -> PlaylistResource:
    visibility = "public" if str(privacy or "").strip().lower() == "public" else "private"
    resource = _writable(adapter, playlist_id)
    if dry_run:
        updated = PlaylistResource(
            provider=PROVIDER,
            id=resource.id,
            name=resource.name,
            instance=resource.instance,
            kind=resource.kind,
            can_add=resource.can_add,
            can_remove=resource.can_remove,
            can_reorder=resource.can_reorder,
            media_types=resource.media_types,
            extra={**resource.extra, "privacy": visibility},
        )
        return updated
    response = request(adapter, "PATCH", URL_LIST.format(id=resource.id), json={"privacy": visibility})
    body = body_of(response)
    row = body.get("list") if isinstance(body, Mapping) and isinstance(body.get("list"), Mapping) else body
    updated = _resource_from_row(adapter, row) if isinstance(row, Mapping) else None
    if updated is None:
        updated = PlaylistResource(
            provider=PROVIDER,
            id=resource.id,
            name=resource.name,
            instance=resource.instance,
            kind=resource.kind,
            can_add=resource.can_add,
            can_remove=resource.can_remove,
            can_reorder=resource.can_reorder,
            media_types=resource.media_types,
            extra={**resource.extra, "privacy": visibility},
        )
    memo_drop("watchlo", _instance_id(adapter), resource.id)
    return updated


def delete(adapter: Any, playlist_id: Any, *, dry_run: bool = False) -> dict[str, Any]:
    resource = _find_resource(adapter, playlist_id)
    lid = resource.id if resource is not None else str(playlist_id or "").strip()
    if not lid:
        raise PlaylistUnavailableError("Missing Watchlo list id")
    if lid in _BUILTIN or (resource is not None and resource.extra.get("builtin") is True):
        raise PlaylistReadOnlyError(f"The Watchlo list {lid} cannot be deleted")
    if dry_run:
        return {"ok": True, "dry_run": True, "status": 200}
    try:
        response = request(adapter, "DELETE", URL_LIST.format(id=lid))
        status = int(getattr(response, "status_code", 0) or 0)
    except WatchloSyncError as exc:
        if exc.status_code == 404:
            status = 404
        else:
            raise
    memo_drop("watchlo", _instance_id(adapter), lid)
    _log(FEATURE, "info", "delete_done", list_id=lid)
    return {"ok": True, "status": status}


def _accepted(adapter: Any, items: Sequence[Mapping[str, Any]]) -> tuple[list[tuple[str, dict[str, Any]]], list[dict[str, Any]]]:
    accepted: list[tuple[str, dict[str, Any]]] = []
    unresolved: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in items or []:
        if not isinstance(raw, Mapping):
            continue
        media = id_minimal(raw)
        key = key_of(media)
        if not key or key in seen:
            continue
        seen.add(key)
        try:
            payload = write_list_ref(adapter, media)
        except WatchloSyncError as exc:
            unresolved.append({"key": key, "item": media, "hint": exc.reason, "reason": exc.reason})
            continue
        if payload is None:
            unresolved.append({"key": key, "item": media, "hint": "missing_supported_id", "reason": "missing_supported_id"})
            continue
        accepted.append((key, payload))
    return accepted, unresolved


def add(adapter: Any, playlist_id: Any, items: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    resource = _writable(adapter, playlist_id)
    accepted, unresolved = _accepted(adapter, items)
    result = post_batch(adapter, URL_LIST_ITEMS.format(id=resource.id), accepted, feature=FEATURE) if accepted else {
        "ok": True, "count": 0, "confirmed_keys": [], "unresolved_keys": [], "unresolved": []
    }
    memo_drop("watchlo", _instance_id(adapter), resource.id)
    out = {
        "ok": bool(result.get("ok")) and not unresolved,
        "count": int(result.get("count") or 0),
        "confirmed_keys": result.get("confirmed_keys") or [],
        "unresolved_keys": list(dict.fromkeys([*(row.get("key") for row in unresolved if row.get("key")), *(result.get("unresolved_keys") or [])])),
        "unresolved": unresolved + list(result.get("unresolved") or []),
    }
    _log(FEATURE, "info", "write_items_done", action="add", list_id=resource.id, confirmed=out["count"], unresolved=len(out["unresolved_keys"]))
    return out


def _coerce_id(value: Any) -> Any:
    text = str(value or "").strip()
    return int(text) if text.isdigit() else text


def remove(adapter: Any, playlist_id: Any, items: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    resource = _writable(adapter, playlist_id)
    snapshot = get_snapshot(adapter, resource.id)
    by_key: dict[str, str] = {}
    for entry in snapshot.items:
        if entry.key and entry.playlist_item_id:
            by_key.setdefault(entry.key, str(entry.playlist_item_id))
    confirmed: list[str] = []
    unresolved_keys: list[str] = []
    unresolved: list[dict[str, Any]] = []
    targets: dict[str, list[str]] = {}
    for raw in items or []:
        if not isinstance(raw, Mapping):
            continue
        key = key_of(raw)
        if not key:
            continue
        item_id = str(raw.get("_watchlo_list_item_id") or by_key.get(key) or "").strip()
        if not item_id:
            unresolved_keys.append(key)
            unresolved.append({"key": key, "item": id_minimal(raw), "reason": "not_in_playlist", "hint": "not_in_playlist"})
            continue
        targets.setdefault(item_id, []).append(key)
    if targets:
        ids = list(targets.keys())
        for start in range(0, len(ids), REMOVE_BATCH_SIZE):
            batch = ids[start:start + REMOVE_BATCH_SIZE]
            keys: list[str] = []
            for item_id in batch:
                keys.extend(targets[item_id])
            raise_if_cancelled()
            try:
                request(adapter, "DELETE", URL_LIST_ITEMS.format(id=resource.id), json={"itemIds": [_coerce_id(value) for value in batch]})
                confirmed.extend(keys)
            except WatchloSyncError as exc:
                unresolved_keys.extend(keys)
                unresolved.extend({"key": key, "reason": exc.reason, "status": exc.reason, "error": str(exc) or None} for key in keys)
                _log(FEATURE, "warn", "write_items_failed", action="remove", list_id=resource.id, reason=exc.reason)
    memo_drop("watchlo", _instance_id(adapter), resource.id)
    out = {
        "ok": not unresolved_keys,
        "count": len(dict.fromkeys(confirmed)),
        "confirmed_keys": list(dict.fromkeys(confirmed)),
        "unresolved_keys": list(dict.fromkeys(unresolved_keys)),
        "unresolved": unresolved,
    }
    _log(FEATURE, "info", "write_items_done", action="remove", list_id=resource.id, confirmed=out["count"], unresolved=len(out["unresolved_keys"]))
    return out


def reorder(adapter: Any, playlist_id: Any, ordered_keys: Sequence[str]) -> dict[str, Any]:
    resource = _writable(adapter, playlist_id)
    snapshot = get_snapshot(adapter, resource.id)
    by_key = {entry.key: entry for entry in snapshot.items if entry.key}
    wanted = [key for key in dict.fromkeys(str(k or "").strip() for k in ordered_keys or []) if key in by_key]
    rest = [entry.key for entry in snapshot.items if entry.key and entry.key not in set(wanted)]
    order = wanted + rest
    if not order or order == [entry.key for entry in snapshot.items if entry.key]:
        return {"ok": True, "count": 0, "reordered": 0}
    if len(order) > LIST_ITEMS_PUT_MAX:
        return {"ok": False, "count": 0, "reordered": 0, "error": "list_full", "unresolved": []}
    rows: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    for key in order:
        entry = by_key[key]
        try:
            ref = write_list_ref(adapter, entry.item)
        except WatchloSyncError as exc:
            failed.append({"key": key, "item": entry.item, "reason": exc.reason})
            continue
        if ref is None:
            failed.append({"key": key, "item": entry.item, "reason": "missing_supported_id"})
            continue
        rows.append(ref)
    if failed:
        return {"ok": False, "count": 0, "reordered": 0, "error": "missing_supported_id", "unresolved": failed}
    try:
        request(adapter, "PUT", URL_LIST_ITEMS.format(id=resource.id), json={"items": rows})
    except WatchloSyncError as exc:
        return {"ok": False, "count": 0, "reordered": 0, "error": exc.reason, "unresolved": []}
    memo_drop("watchlo", _instance_id(adapter), resource.id)
    _log(FEATURE, "info", "reorder_done", list_id=resource.id, moved=len(rows))
    return {"ok": True, "count": len(rows), "reordered": len(rows)}
