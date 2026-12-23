# providers/sync/watchlo/_common.py
# CrossWatch - Watchlo API requests, pagination, media parsing and write helpers
# Copyright (c) 2025-2026 CrossWatch / Cenodude (https://github.com/cenodude/CrossWatch)
from __future__ import annotations

import math
import re
import time
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timezone
from typing import Any, Callable

import requests

from cw_platform.history_events import history_epoch_from_item, history_sync_key
from cw_platform.id_map import canonical_key, minimal as id_minimal
from cw_platform.run_control import raise_if_cancelled
from providers.auth import _auth_WATCHLO as auth
from providers.scrobble._episode_ids import episode_ids as episode_public_ids
from providers.sync._log import log as cw_log
from providers.sync._pagination import PageGuard

PROVIDER = "WATCHLO"
API_BASE = auth.API_BASE
ME_URL = auth.ME_URL
URL_SEARCH = f"{API_BASE}/search"
URL_RESOLVE = f"{API_BASE}/media/resolve"
URL_HISTORY = f"{API_BASE}/history"
URL_HISTORY_REMOVE = f"{API_BASE}/history/remove"
URL_RATINGS = f"{API_BASE}/ratings"
URL_RATINGS_REMOVE = f"{API_BASE}/ratings/remove"
URL_LISTS = f"{API_BASE}/lists"
URL_LIST = f"{API_BASE}/lists/{{id}}"
URL_LIST_ITEMS = f"{API_BASE}/lists/{{id}}/items"
URL_WATCHLIST_ITEMS = f"{API_BASE}/lists/watchlist/items"
URL_PLAYBACK = f"{API_BASE}/playback"
URL_PLAYBACK_ITEM = f"{API_BASE}/playback/{{id}}"

PAGE_LIMIT = 500
MAX_PAGE_LIMIT = 1000
WRITE_BATCH_SIZE = 200
REMOVE_BATCH_SIZE = 1000
LIST_ITEMS_PUT_MAX = 5000
DEFAULT_TIMEOUT = 20.0
DEFAULT_GET_PER_SEC = 5.0
DEFAULT_POST_PER_SEC = 2.0
ID_SOURCES = ("tmdb", "imdb", "tvdb", "watchlo", "trakt")
DEFAULT_WATCHLIST = "watchlist"

_SUCCESS_STATUSES = frozenset({
    "added", "duplicate", "unchanged", "existing", "set", "removed", "not_rated",
    "skipped", "ok", "success", "updated",
})
_FAILURE_STATUSES = frozenset({"failed", "error", "invalid", "rejected", "denied", "not_found"})


class WatchloSyncError(RuntimeError):
    def __init__(self, reason: str, *, status_code: int = 0, retry_after: float = 0.0, detail: str = "", message: str = "", missing_scopes: Sequence[str] | None = None):
        super().__init__(message or (f"{reason}: {detail}" if detail else reason))
        self.reason = reason
        self.status_code = int(status_code or 0)
        self.retry_after = float(retry_after or 0.0)
        self.detail = str(detail or "")
        self.missing_scopes = list(missing_scopes or [])


def _log(feature: str, level: str, event: str, **fields: Any) -> None:
    cw_log(PROVIDER, feature, level, event, **fields)


def cfg_section(adapter: Any) -> Mapping[str, Any]:
    return provider_block(adapter)


def provider_block(adapter: Any) -> dict[str, Any]:
    cfg = getattr(adapter, "config", None) or {}
    return auth.provider_block(cfg, getattr(adapter, "instance_id", None))


def instance_id(adapter: Any) -> str:
    return str(getattr(adapter, "instance_id", None) or "default")


def cfg_float(data: Mapping[str, Any], key: str, default: float) -> float:
    try:
        value = float(data.get(key, default))
    except (TypeError, ValueError):
        return default
    return value if math.isfinite(value) else default


def as_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        text = str(value).strip()
        if not text or "." in text:
            number = float(text)
            return int(number) if number == number and number.is_integer() else None
        return int(text)
    except (TypeError, ValueError, OverflowError):
        return None


def positive_int(value: Any) -> int | None:
    out = as_int(value)
    return out if out is not None and out > 0 else None


def as_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def iso_z(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            secs = float(value) / 1000.0 if float(value) > 1e11 else float(value)
            return datetime.fromtimestamp(secs, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        except Exception:
            return None
    text = str(value).strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00").replace(" ", "T"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    except Exception:
        return None


def epoch_of(value: Any) -> int | None:
    text = iso_z(value)
    if not text:
        return None
    try:
        return int(datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp())
    except Exception:
        return None


def not_future(value: Any) -> str | None:
    text = iso_z(value)
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except Exception:
        return text
    now = datetime.now(timezone.utc)
    return now.strftime("%Y-%m-%dT%H:%M:%S.000Z") if dt > now else text


def response_json(response: Any) -> Any:
    text = str(getattr(response, "text", "") or "")
    if not text.strip():
        return {}
    try:
        return response.json()
    except (TypeError, ValueError):
        return {}


def body_of(response: Any) -> Any:
    text = str(getattr(response, "text", "") or "")
    if not text.strip():
        return {}
    try:
        return response.json()
    except (TypeError, ValueError) as exc:
        raise WatchloSyncError("watchlo_invalid_response", status_code=int(getattr(response, "status_code", 0) or 0)) from exc


def _header(response: Any, name: str) -> str:
    headers = getattr(response, "headers", {}) or {}
    try:
        return str(headers.get(name) or headers.get(name.lower()) or headers.get(name.upper()) or "")
    except Exception:
        return ""


def _retry_after(response: Any) -> float:
    value = _header(response, "Retry-After").strip()
    if not value:
        return 0.0
    try:
        return max(0.0, float(value))
    except ValueError:
        return 0.0


def _error_detail(body: Any) -> tuple[str, list[str]]:
    if not isinstance(body, Mapping):
        return "", []
    error = str(body.get("error") or body.get("message") or "").strip()
    missing = body.get("missingScopes")
    scopes = [str(x).strip() for x in missing if str(x).strip()] if isinstance(missing, list) else []
    return error, scopes


def error_reason(response: Any, body: Any = None) -> str:
    status = int(getattr(response, "status_code", 0) or 0)
    detail, _scopes = _error_detail(body if body is not None else response_json(response))
    if status == 401:
        return "watchlo_reconnect_required"
    if status == 403:
        return "watchlo_permission_denied"
    if status == 429:
        return "watchlo_rate_limited"
    if status >= 500:
        return "watchlo_request_failed"
    if status in (400, 404, 409, 413, 422):
        return "watchlo_request_rejected"
    return "watchlo_request_failed" if detail else "watchlo_request_rejected"


def _send(adapter: Any, method: str, path: str, **kwargs: Any) -> requests.Response:
    url = path if str(path).startswith("http") else f"{API_BASE}/{str(path or '').lstrip('/')}"
    block = provider_block(adapter)
    timeout = kwargs.pop("timeout", cfg_float(block, "timeout", DEFAULT_TIMEOUT))
    retries = as_int(kwargs.pop("max_retries", block.get("max_retries"))) or 2
    session = getattr(adapter, "session", None) or requests.Session()
    raise_if_cancelled()
    try:
        return auth.request_with_auth(
            session,
            method,
            url,
            cfg=getattr(adapter, "config", None) or {},
            instance_id=instance_id(adapter),
            timeout=timeout,
            max_retries=max(1, retries),
            **kwargs,
        )
    except auth.WatchloAuthError as exc:
        reason = str(exc) or "watchlo_request_failed"
        if reason == "reconnect_required":
            raise WatchloSyncError("watchlo_reconnect_required", status_code=401, message="Watchlo token missing or rejected; connect again in Settings") from None
        if reason == "invalid_api_url":
            raise WatchloSyncError("invalid_api_path") from None
        raise WatchloSyncError("watchlo_request_failed", message=str(exc)) from None
    except requests.RequestException as exc:
        raise WatchloSyncError("watchlo_request_failed", detail=type(exc).__name__, message="Could not reach Watchlo, try again later") from None


def request(adapter: Any, method: str, path: str, **kwargs: Any) -> requests.Response:
    response = _send(adapter, method, path, **kwargs)
    status = int(getattr(response, "status_code", 0) or 0)
    if 200 <= status < 300:
        return response
    body = response_json(response)
    detail, scopes = _error_detail(body)
    reason = error_reason(response, body)
    message = ""
    if reason == "watchlo_reconnect_required":
        message = "Watchlo rejected the API token; connect again in Settings"
    elif reason == "watchlo_permission_denied":
        scope_text = f" ({', '.join(scopes)})" if scopes else ""
        message = f"Watchlo token lacks permission{scope_text}; use a Full access token"
    elif reason == "watchlo_rate_limited":
        message = "Watchlo request limit reached, try again later"
    _log("http", "warn", "request_rejected", method=str(method).upper(), path=str(path).split("?")[0], status=status, reason=reason, detail=detail or None)
    raise WatchloSyncError(reason, status_code=status, retry_after=_retry_after(response), detail=detail, message=message, missing_scopes=scopes)


def extract_rows(data: Any, keys: Sequence[str]) -> list[Any] | None:
    if isinstance(data, list):
        return data
    if isinstance(data, Mapping):
        for key in keys:
            value = data.get(key)
            if isinstance(value, list):
                return value
            if isinstance(value, Mapping):
                for inner in ("items", "results", "data"):
                    nested = value.get(inner)
                    if isinstance(nested, list):
                        return nested
    return None


def _pagination(data: Any) -> Mapping[str, Any]:
    if not isinstance(data, Mapping):
        return {}
    nodes: list[Mapping[str, Any]] = [data]
    for wrapper in ("data", "result", "list", "meta"):
        inner = data.get(wrapper)
        if isinstance(inner, Mapping):
            nodes.append(inner)
    for node in nodes:
        pagination = node.get("pagination")
        if isinstance(pagination, Mapping) and pagination:
            return pagination
    flat_nodes: list[Mapping[str, Any]] = [data]
    for wrapper in ("data", "result"):
        inner = data.get(wrapper)
        if isinstance(inner, Mapping):
            flat_nodes.append(inner)
    for node in flat_nodes:
        if any(key in node for key in ("totalPages", "total_pages", "hasMore", "nextPage")):
            return node
        if "page" in node and any(key in node for key in ("total", "limit")):
            return node
    return {}


def _total_hint(data: Any, pagination: Mapping[str, Any]) -> int | None:
    if isinstance(pagination, Mapping):
        for key in ("total", "totalItems", "total_items", "count"):
            total = positive_int(pagination.get(key))
            if total is not None:
                return total
    if not isinstance(data, Mapping):
        return None
    for wrapper in ("list", "meta", "data", "result"):
        inner = data.get(wrapper)
        if not isinstance(inner, Mapping):
            continue
        for key in ("itemCount", "item_count", "totalItems", "total_items"):
            total = positive_int(inner.get(key))
            if total is not None:
                return total
    for key in ("itemCount", "item_count", "totalItems", "total_items"):
        total = positive_int(data.get(key))
        if total is not None:
            return total
    return None


def fetch_rows(
    adapter: Any,
    path: str,
    *,
    keys: Sequence[str],
    params: Mapping[str, Any] | None = None,
    page_size: int = PAGE_LIMIT,
    what: str = "list",
) -> list[Any]:
    out: list[Any] = []
    page = 1
    per_page = max(1, min(as_int(page_size) or PAGE_LIMIT, MAX_PAGE_LIMIT))
    guard = PageGuard(WatchloSyncError, f"watchlo_{what}_repeated_page")
    total_pages: int | None = None
    total_expected: int | None = None
    mode = "page"
    while page <= 10000:
        raise_if_cancelled()
        base_params = dict(params or {})
        if mode == "offset":
            query = {**base_params, "offset": (page - 1) * per_page, "limit": per_page}
        else:
            query = {**base_params, "page": page, "limit": per_page}
        response = request(adapter, "GET", path, params=query)
        data = body_of(response)
        rows = extract_rows(data, keys)
        if rows is None:
            raise WatchloSyncError("watchlo_invalid_response", status_code=int(getattr(response, "status_code", 0) or 0))
        pagination = _pagination(data)
        hint = _total_hint(data, pagination)
        if hint is not None:
            total_expected = hint if total_expected is None else total_expected
        try:
            guard.check(rows)
        except WatchloSyncError as exc:
            if not str(exc.reason).endswith("_repeated_page"):
                raise
            if mode == "page" and page > 1:
                mode = "offset"
                continue
            if total_expected is not None and len(out) < total_expected:
                raise
            _log(what, "warn", "repeated_page_stopped", page=page, count=len(out))
            break
        out.extend(rows)
        current_total = positive_int(pagination.get("totalPages") if pagination else None)
        if current_total is not None:
            if total_pages is not None and current_total != total_pages:
                raise WatchloSyncError("watchlo_invalid_response", detail="pagination_changed")
            total_pages = current_total
        if total_expected is not None and len(out) >= total_expected:
            break
        if total_pages is not None:
            if page >= total_pages:
                break
        elif len(rows) < per_page:
            break
        if not rows:
            break
        page += 1
    return out


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _first_present(*values: Any) -> Any:
    for value in values:
        if value not in (None, "", [], {}):
            return value
    return None


def _clean_text(value: Any) -> str:
    if isinstance(value, (Mapping, list, tuple, set, bool)):
        return ""
    return str(value or "").strip()


def _normalize_imdb(value: Any) -> str | None:
    text = str(value or "").strip().lower()
    if not text:
        return None
    if not text.startswith("tt"):
        digits = re.sub(r"\D+", "", text)
        if not digits:
            return None
        text = f"tt{digits}"
    return text if text[2:].isdigit() else None


def _normalize_numeric(value: Any) -> str | None:
    if isinstance(value, bool):
        return None
    text = str(value or "").strip()
    if not text or text.lower() in {"none", "null", "undefined", "0"}:
        return None
    number = as_int(text)
    if number is not None and number > 0:
        return str(number)
    digits = re.sub(r"\D+", "", text)
    return digits if digits and digits != "0" else None


def _add_ids(out: dict[str, str], source: Any, *, include_watchlo_id: bool = False) -> None:
    src = _mapping(source)
    if not src:
        return
    nested = _mapping(src.get("ids"))
    if nested:
        _add_ids(out, nested, include_watchlo_id=False)
    for key, names in (
        ("tmdb", ("tmdb", "tmdbId", "tmdb_id", "tmdbID")),
        ("imdb", ("imdb", "imdbId", "imdb_id", "imdbID")),
        ("tvdb", ("tvdb", "tvdbId", "tvdb_id", "tvdbID")),
        ("trakt", ("trakt", "traktId", "trakt_id", "traktID")),
        ("watchlo", ("watchlo", "watchloId", "watchlo_id", "watchloID")),
    ):
        for name in names:
            value = src.get(name)
            if value in (None, "", False):
                continue
            normalized = _normalize_imdb(value) if key == "imdb" else _normalize_numeric(value)
            if normalized:
                out[key] = normalized
                break
    if include_watchlo_id:
        value = src.get("id")
        if value not in (None, "", False):
            normalized = _normalize_numeric(value)
            if normalized:
                out["watchlo"] = normalized


def ids_from_watchlo(source: Any, *, include_watchlo_id: bool = False) -> dict[str, str]:
    out: dict[str, str] = {}
    _add_ids(out, source, include_watchlo_id=include_watchlo_id)
    return out


def _norm_type(value: Any, default: str | None = None) -> str | None:
    text = str(value or "").strip().lower()
    if text in {"movie", "movies", "film"}:
        return "movie"
    if text in {"show", "shows", "series", "tv"}:
        return "show"
    if text in {"season", "seasons"}:
        return "season"
    if text in {"episode", "episodes"}:
        return "episode"
    return default


def _year_from(*sources: Mapping[str, Any]) -> int | None:
    for source in sources:
        if not isinstance(source, Mapping):
            continue
        for key in ("year", "releaseYear", "release_year", "firstAirYear", "first_air_year"):
            year = as_int(source.get(key))
            if year and 1800 <= year <= 2200:
                return year
        for key in ("releaseDate", "release_date", "firstAirDate", "first_air_date", "airDate", "air_date"):
            value = _clean_text(source.get(key))
            match = re.match(r"^(\d{4})", value)
            if match:
                year = int(match.group(1))
                if 1800 <= year <= 2200:
                    return year
    return None


def _title_from(*sources: Mapping[str, Any]) -> str:
    for source in sources:
        if not isinstance(source, Mapping):
            continue
        for key in ("title", "name", "originalTitle", "original_title"):
            text = _clean_text(source.get(key))
            if text:
                return text
    return ""


def _series_title_from(row: Mapping[str, Any], show: Mapping[str, Any]) -> str:
    explicit = _clean_text(_first_present(
        row.get("seriesTitle"), row.get("series_title"), row.get("showTitle"), row.get("show_title"),
    ))
    if explicit:
        return explicit
    if show:
        return _title_from(show)
    return _title_from(row)


def _show_ids_from(row: Mapping[str, Any], show: Mapping[str, Any]) -> dict[str, str]:
    ids: dict[str, str] = {}
    if show:
        ids.update(ids_from_watchlo(show, include_watchlo_id=True))
    nested_show = _mapping(row.get("show"))
    if nested_show and nested_show is not show:
        ids.update(ids_from_watchlo(nested_show, include_watchlo_id=True))
    show_tmdb = _normalize_numeric(_first_present(row.get("showTmdbId"), row.get("show_tmdb_id"), row.get("tmdb_show")))
    if show_tmdb:
        ids.setdefault("tmdb", show_tmdb)
    show_imdb = _normalize_imdb(_first_present(row.get("showImdbId"), row.get("show_imdb_id"), row.get("imdb_show")))
    if show_imdb:
        ids.setdefault("imdb", show_imdb)
    show_id = _normalize_numeric(_first_present(row.get("showId"), row.get("show_id")))
    if show_id:
        ids.setdefault("watchlo", show_id)
    return ids


def _season_from(row: Mapping[str, Any], *objects: Mapping[str, Any]) -> int | None:
    for source in (row, *objects):
        if not isinstance(source, Mapping):
            continue
        for key in ("seasonNumber", "season_number"):
            value = as_int(source.get(key))
            if value is not None:
                return value
        season_obj = source.get("season")
        if isinstance(season_obj, Mapping):
            value = as_int(_first_present(season_obj.get("number"), season_obj.get("seasonNumber"), season_obj.get("season")))
            if value is not None:
                return value
        elif season_obj is not None:
            value = as_int(season_obj)
            if value is not None:
                return value
        for key in ("season",):
            if key in source and not isinstance(source.get(key), Mapping):
                value = as_int(source.get(key))
                if value is not None:
                    return value
    return None


def _episode_from(row: Mapping[str, Any], *objects: Mapping[str, Any]) -> int | None:
    for source in (row, *objects):
        if not isinstance(source, Mapping):
            continue
        for key in ("episodeNumber", "episode_number", "number"):
            if isinstance(key, str) and key == "number" and source is row and "episode" in row:
                continue
            value = as_int(source.get(key))
            if value is not None:
                return value
        ep_obj = source.get("episode")
        if isinstance(ep_obj, Mapping):
            value = as_int(_first_present(ep_obj.get("number"), ep_obj.get("episodeNumber"), ep_obj.get("episode")))
            if value is not None:
                return value
        elif ep_obj is not None:
            value = as_int(ep_obj)
            if value is not None:
                return value
    return None


def parse_media_row(row: Any, default_type: str | None = None, *, seasons: bool = False) -> dict[str, Any] | None:
    if not isinstance(row, Mapping):
        return None
    if not any(key in row for key in ("mediaType", "media_type", "movie", "show", "episode", "tmdbId", "tmdb_id", "movieId", "showId", "ids")):
        for wrapper in ("item", "media"):
            inner = row.get(wrapper)
            if isinstance(inner, Mapping):
                return parse_media_row(inner, default_type, seasons=seasons)
    raw_type = _first_present(row.get("mediaType"), row.get("media_type"), row.get("type"))
    media_type = _norm_type(raw_type, _norm_type(default_type, "movie"))
    movie = _mapping(row.get("movie"))
    show = _mapping(row.get("show"))
    episode = _mapping(row.get("episode"))
    season_obj = _mapping(row.get("season"))

    if not raw_type:
        if movie:
            media_type = "movie"
        elif episode:
            media_type = "episode"
        elif show:
            if seasons:
                se = _season_from(row, show)
                media_type = "season" if se is not None else "show"
            else:
                media_type = "show"

    if media_type == "movie":
        media = movie or row
        ids = ids_from_watchlo(media, include_watchlo_id=bool(movie))
        if not movie:
            movie_id = _normalize_numeric(_first_present(row.get("movieId"), row.get("movie_id")))
            if movie_id:
                ids.setdefault("watchlo", movie_id)
        if not ids:
            return None
        item: dict[str, Any] = {"type": "movie", "ids": ids}
        title = _title_from(media, row)
        if title:
            item["title"] = title
        year = _year_from(media, row)
        if year:
            item["year"] = year
        if movie and movie.get("id") not in (None, ""):
            item["_watchlo_media_id"] = positive_int(movie.get("id")) or str(movie.get("id"))
        return id_minimal(item)

    if media_type == "show":
        media = show or row
        ids = ids_from_watchlo(media, include_watchlo_id=bool(show))
        if not show:
            show_id = _normalize_numeric(_first_present(row.get("showId"), row.get("show_id")))
            if show_id:
                ids.setdefault("watchlo", show_id)
        if not ids:
            return None
        item = {"type": "show", "ids": ids}
        title = _title_from(media, row)
        if title:
            item["title"] = title
        year = _year_from(media, row)
        if year:
            item["year"] = year
        if show and show.get("id") not in (None, ""):
            item["_watchlo_media_id"] = positive_int(show.get("id")) or str(show.get("id"))
        return id_minimal(item)

    if media_type == "season":
        show_ids = _show_ids_from(row, show if show else {})
        season_no = _season_from(row, season_obj, show)
        if season_no is None or season_no < 0:
            return None
        own_ids = ids_from_watchlo(season_obj, include_watchlo_id=bool(season_obj)) if season_obj else {}
        if not show_ids:
            fallback = ids_from_watchlo(row, include_watchlo_id=False)
            if fallback:
                show_ids = {"watchlo": fallback["watchlo"], **{k: v for k, v in fallback.items() if k != "watchlo"}} if fallback.get("watchlo") else dict(fallback)
                own_ids = {}
        if not show_ids:
            return None
        series_title = _title_from(show, row)
        item = {"type": "season", "show_ids": show_ids, "season": season_no}
        if own_ids:
            item["ids"] = own_ids
        if series_title:
            item["series_title"] = series_title
            item["title"] = f"{series_title} - Season {season_no}"
        year = _year_from(show, row)
        if year:
            item["year"] = year
        if show and show.get("id") not in (None, ""):
            item["_watchlo_media_id"] = positive_int(show.get("id")) or str(show.get("id"))
        return id_minimal(item)

    if media_type == "episode":
        show_source = show if show else _mapping(row.get("show"))
        show_ids = _show_ids_from(row, show_source)
        ep_source = episode if episode else {}
        season_no = _season_from(row, ep_source, season_obj, show_source)
        episode_no = _episode_from(row, ep_source, show_source)
        if season_no is None or episode_no is None or season_no < 0 or episode_no < 1:
            return None
        own_ids = ids_from_watchlo(ep_source, include_watchlo_id=bool(ep_source)) if ep_source else {}
        if not ep_source:
            own_ids = ids_from_watchlo(row, include_watchlo_id=False)
            ep_id = _normalize_numeric(_first_present(row.get("episodeId"), row.get("episode_id")))
            if ep_id:
                own_ids.setdefault("watchlo", ep_id)
            # Flat rows without a show object usually carry show-level ids.
            if not show_ids and own_ids:
                show_ids = dict(own_ids)
                own_ids = {}
        if not show_ids and own_ids:
            show_ids = dict(own_ids)
            own_ids = {}
        if not show_ids:
            return None
        series_title = _series_title_from(row, show_source)
        episode_title = _clean_text(_first_present(
            ep_source.get("title") if ep_source else None,
            ep_source.get("name") if ep_source else None,
            row.get("episode_title"),
            row.get("episodeTitle"),
            row.get("title") if row.get("title") != series_title else None,
            row.get("name") if row.get("name") != series_title else None,
        ))
        item = {"type": "episode", "show_ids": show_ids, "season": season_no, "episode": episode_no}
        if own_ids:
            item["ids"] = own_ids
        if episode_title:
            item["title"] = episode_title
        if series_title:
            item["series_title"] = series_title
        if not episode_title and series_title:
            item["title"] = f"{series_title} - S{season_no:02d}E{episode_no:02d}"
        year = _year_from(show_source, row)
        if year:
            item["year"] = year
        if show_source and show_source.get("id") not in (None, ""):
            item["_watchlo_media_id"] = positive_int(show_source.get("id")) or str(show_source.get("id"))
        return id_minimal(item)

    return None


def key_of(item: Mapping[str, Any]) -> str:
    try:
        return str(canonical_key(id_minimal(item)) or "").strip()
    except Exception:
        return ""


def item_key(adapter: Any, feature: str, item: Mapping[str, Any]) -> str:
    if feature == "history":
        return history_sync_key(item, item.get("_cw_event_key"), event_mode=bool((getattr(adapter, "config", None) or {}).get("_cw_history_rewatches")))
    return key_of(item)


def _item_type(item: Mapping[str, Any]) -> str:
    return _norm_type(item.get("type"), "movie") or "movie"


def _item_ids(item: Mapping[str, Any]) -> dict[str, str]:
    return ids_from_watchlo(item, include_watchlo_id=False)


def _item_show_ids(item: Mapping[str, Any], *, fallback: bool = True) -> dict[str, str]:
    show_ids = ids_from_watchlo(item.get("show_ids")) if isinstance(item.get("show_ids"), Mapping) else {}
    if not show_ids and fallback:
        show_ids = _item_ids(item)
    return show_ids


def _media_id_value(source: Mapping[str, Any], key: str) -> int | str | None:
    raw = source.get(key)
    if isinstance(raw, bool) or raw in (None, ""):
        return None
    number = positive_int(raw)
    if number is not None:
        return number
    text = str(raw).strip()
    return text or None


def _ids_object(ids: Mapping[str, str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key in ("tmdb", "watchlo", "trakt"):
        value = ids.get(key)
        if value and str(value).isdigit():
            out[key] = int(str(value))
    if ids.get("imdb"):
        out["imdb"] = ids["imdb"]
    return out


def _episode_ids_object(ids: Mapping[str, str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    tmdb = positive_int(ids.get("tmdb"))
    if tmdb:
        out["tmdb"] = tmdb
    tvdb = positive_int(ids.get("tvdb"))
    if tvdb:
        out["tvdb"] = tvdb
    imdb = _normalize_imdb(ids.get("imdb"))
    if imdb:
        out["imdb"] = imdb
    return out


def resolve_show_id(adapter: Any, show_ids: Mapping[str, Any]) -> int:
    ids = ids_from_watchlo(show_ids)
    if ids.get("watchlo"):
        value = positive_int(ids["watchlo"])
        if value:
            return value
    cache = getattr(adapter, "_watchlo_show_ids", None)
    if not isinstance(cache, dict):
        cache = {}
        try:
            setattr(adapter, "_watchlo_show_ids", cache)
        except Exception:
            pass
    token = "|".join(f"{k}:{ids[k]}" for k in ("tmdb", "imdb", "trakt", "watchlo") if ids.get(k))
    if token and cache.get(token):
        return int(cache[token])
    payload: dict[str, Any] = {"mediaType": "show", "syncEpisodes": True}
    if ids.get("tmdb") and str(ids["tmdb"]).isdigit():
        payload["tmdbId"] = int(ids["tmdb"])
    elif ids.get("imdb"):
        payload["imdbId"] = ids["imdb"]
    else:
        raise WatchloSyncError("missing_tmdb_id", message="Watchlo needs the show's TMDB or IMDb id to resolve the show")
    response = request(adapter, "POST", "/media/resolve", json=payload)
    body = body_of(response)
    media = _mapping(_mapping(body).get("media")) if isinstance(body, Mapping) else {}
    if not media:
        media = _mapping(body.get("item")) if isinstance(body, Mapping) else {}
    resolved = _normalize_numeric(_first_present(media.get("id"), _mapping(media.get("ids")).get("watchlo")))
    if not resolved:
        raise WatchloSyncError("resolve_failed", message="Watchlo did not return an id for this show")
    value = int(resolved)
    if token:
        cache[token] = value
    return value


def media_ref(
    item: Mapping[str, Any],
    *,
    list_mode: bool = False,
    resolve_show: Callable[[Mapping[str, Any]], int] | None = None,
) -> dict[str, Any] | None:
    typ = _item_type(item)
    ids = _item_ids(item)
    if typ in ("movie", "show"):
        media_type = typ
        watchlo = positive_int(_first_present(ids.get("watchlo"), item.get("_watchlo_media_id")))
        tmdb = positive_int(ids.get("tmdb"))
        imdb = ids.get("imdb")
        trakt = positive_int(ids.get("trakt"))
        out: dict[str, Any] = {"mediaType": media_type}
        if tmdb:
            out["tmdbId"] = tmdb
        elif watchlo:
            out["movieId" if media_type == "movie" else "showId"] = watchlo
        elif imdb:
            out["imdbId"] = imdb
        elif trakt:
            out["ids"] = {"trakt": trakt}
        else:
            return None
        return out

    if typ == "season":
        season_no = as_int(_first_present(item.get("season"), item.get("season_number")))
        if season_no is None or season_no < 0:
            return None
        show_ids = _item_show_ids(item)
        if list_mode:
            if resolve_show is None:
                return None
            try:
                show_id = int(resolve_show(show_ids))
            except WatchloSyncError:
                return None
            return {"mediaType": "season", "showId": show_id, "seasonNumber": season_no}
        tmdb = positive_int(show_ids.get("tmdb"))
        if tmdb:
            return {"mediaType": "season", "showTmdbId": tmdb, "seasonNumber": season_no}
        w_show = _ids_object(show_ids)
        if w_show:
            return {"mediaType": "season", "show": {"ids": w_show}, "seasonNumber": season_no}
        return None

    if typ == "episode":
        season_no = as_int(_first_present(item.get("season"), item.get("season_number")))
        episode_no = as_int(_first_present(item.get("episode"), item.get("episode_number")))
        has_coords = season_no is not None and episode_no is not None and season_no >= 0 and episode_no >= 1
        show_ids = _item_show_ids(item, fallback=False)
        if list_mode:
            if not has_coords or resolve_show is None:
                return None
            try:
                show_id = int(resolve_show(show_ids))
            except WatchloSyncError:
                return None
            return {"mediaType": "episode", "showId": show_id, "seasonNumber": season_no, "episodeNumber": episode_no}
        own = _item_ids(item)
        episode_public = episode_public_ids(own, show_ids)
        episode_object = _episode_ids_object(episode_public)
        show_object = _ids_object(show_ids)
        if episode_object:
            if "tmdb" in episode_object and not show_object:
                episode_object.pop("tmdb")
            if episode_object:
                ref: dict[str, Any] = {"mediaType": "episode", "ids": episode_object}
                if show_object:
                    ref["show"] = {"ids": show_object}
                if has_coords:
                    ref.update(season=season_no, episode=episode_no)
                return ref
        episode_id = positive_int(own.get("watchlo"))
        if episode_id:
            return {"mediaType": "episode", "episodeId": episode_id}
        if not has_coords:
            return None
        tmdb = positive_int(show_ids.get("tmdb"))
        if tmdb:
            return {"mediaType": "episode", "showTmdbId": tmdb, "seasonNumber": season_no, "episodeNumber": episode_no}
        if show_object:
            return {"mediaType": "episode", "show": {"ids": show_object}, "season": season_no, "episode": episode_no}
        return None

    return None


def write_list_ref(adapter: Any, item: Mapping[str, Any]) -> dict[str, Any] | None:
    typ = _item_type(item)
    if typ in ("season", "episode"):
        return media_ref(item, list_mode=True, resolve_show=lambda show_ids: resolve_show_id(adapter, show_ids))
    return media_ref(item, list_mode=True)


def watched_at(item: Mapping[str, Any]) -> str | None:
    from cw_platform.history_dates import is_unknown_watch

    if is_unknown_watch(item):
        return None
    stamp = history_epoch_from_item(item)
    if stamp is None:
        stamp = epoch_of(_first_present(item.get("watchedAt"), item.get("watched_at"), item.get("last_watched_at")))
    if stamp is None:
        return None
    try:
        return datetime.fromtimestamp(stamp, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    except Exception:
        return None


def rating_value(value: Any) -> int | None:
    raw = as_float(value)
    if raw is None:
        return None
    if raw > 10 and raw <= 100:
        raw = raw / 10.0
    if raw <= 0 or raw > 10:
        return None
    return int(round(raw))


def progress_values(item: Mapping[str, Any]) -> tuple[int | None, int | None, float | None]:
    duration = positive_int(_first_present(item.get("duration_ms"), item.get("durationMs")))
    position = as_int(_first_present(item.get("progress_ms"), item.get("progressMs"), item.get("position_ms"), item.get("positionMs")))
    percent = as_float(_first_present(item.get("progress_percent"), item.get("progressPercent"), item.get("percent"), item.get("progress")))
    if percent is not None:
        percent = max(0.0, min(100.0, percent))
    if position is not None and duration and duration > 0:
        computed = max(0.0, min(100.0, (position / float(duration)) * 100.0))
        if percent is None or abs(computed - percent) > 0.5:
            percent = computed
    if position is None and percent is not None and duration and duration > 0:
        position = int(round((percent / 100.0) * float(duration)))
    return position, duration, percent


def _error_index(body: Any) -> int | None:
    if not isinstance(body, Mapping):
        return None
    idx = as_int(body.get("index"))
    if idx is not None:
        return idx
    errors = body.get("errors")
    if isinstance(errors, list) and errors:
        first = errors[0]
        if isinstance(first, Mapping):
            return as_int(_first_present(first.get("index"), first.get("path") if isinstance(first.get("path"), int) else None))
    if isinstance(errors, Mapping):
        return as_int(errors.get("index"))
    return None


def _row_reason(row: Mapping[str, Any], fallback: str = "watchlo_request_rejected") -> tuple[str, str]:
    status = str(row.get("status") or "").strip().lower()
    detail = str(_first_present(row.get("error"), row.get("reason"), row.get("message"), status) or "").strip()
    if status in {"failed", "error", "invalid", "rejected", "denied"}:
        if "permission" in detail.lower() or "scope" in detail.lower():
            return "watchlo_permission_denied", detail
        if "limit" in detail.lower() or "rate" in detail.lower():
            return "watchlo_rate_limited", detail
        if "not found" in detail.lower() or status == "not_found":
            return "not_found", detail
        return "watchlo_request_rejected", detail
    return fallback, detail


def _classify_batch(batch: list[tuple[str, dict[str, Any]]], body: Any) -> tuple[list[str], list[str], list[dict[str, Any]]]:
    confirmed: list[str] = []
    unresolved_keys: list[str] = []
    unresolved: list[dict[str, Any]] = []
    results = None
    if isinstance(body, Mapping):
        for key in ("results", "items", "itemsResults"):
            if isinstance(body.get(key), list):
                results = body[key]
                break
    if results is not None and results:
        by_index: dict[int, Mapping[str, Any]] = {}
        for row in results:
            if isinstance(row, Mapping):
                idx = as_int(row.get("index"))
                if idx is not None:
                    by_index[idx] = row
        for idx, (key, _payload) in enumerate(batch):
            row = by_index.get(idx)
            if row is None:
                # Some endpoints return only counters without per-item rows.
                confirmed.append(key)
                continue
            status = str(row.get("status") or "").strip().lower()
            if status in _SUCCESS_STATUSES or (not status and not _FAILURE_STATUSES):
                confirmed.append(key)
                continue
            reason, detail = _row_reason(row)
            unresolved_keys.append(key)
            unresolved.append({"key": key, "reason": reason, "status": status or reason, "error": detail or None})
        return confirmed, unresolved_keys, unresolved
    if isinstance(body, Mapping) and isinstance(body.get("error"), str) and body.get("error"):
        reason, detail = _row_reason(body)
        for key, _payload in batch:
            unresolved_keys.append(key)
            unresolved.append({"key": key, "reason": reason, "status": reason, "error": detail or None})
        return confirmed, unresolved_keys, unresolved
    return [key for key, _ in batch], unresolved_keys, unresolved


def post_batch(
    adapter: Any,
    path: str,
    rows: Sequence[tuple[str, Mapping[str, Any]]],
    *,
    feature: str,
    ok_statuses: Sequence[str] | None = None,
) -> dict[str, Any]:
    accepted = [(str(key), dict(payload)) for key, payload in rows if str(key or "").strip()]
    confirmed: list[str] = []
    unresolved_keys: list[str] = []
    unresolved: list[dict[str, Any]] = []
    if not accepted:
        return {"ok": True, "count": 0, "confirmed_keys": [], "unresolved_keys": [], "unresolved": []}
    stop_reason = ""
    for start in range(0, len(accepted), WRITE_BATCH_SIZE):
        chunk = accepted[start:start + WRITE_BATCH_SIZE]
        if stop_reason:
            for key, _ in chunk:
                unresolved_keys.append(key)
                unresolved.append({"key": key, "reason": stop_reason, "status": stop_reason})
            continue
        while chunk:
            raise_if_cancelled()
            try:
                response = _send(adapter, "POST", path, json={"items": [payload for _, payload in chunk]})
            except WatchloSyncError as exc:
                stop_reason = exc.reason
                for key, _ in chunk:
                    unresolved_keys.append(key)
                    unresolved.append({"key": key, "reason": exc.reason, "status": exc.reason, "error": str(exc) or None})
                break
            status = int(getattr(response, "status_code", 0) or 0)
            body = response_json(response)
            if 200 <= status < 300:
                yes, misses, rows_out = _classify_batch(chunk, body)
                confirmed.extend(yes)
                unresolved_keys.extend(misses)
                unresolved.extend(rows_out)
                break
            idx = _error_index(body)
            reason = error_reason(response, body)
            detail, _ = _error_detail(body)
            if status in (400, 404, 409, 413, 422) and idx is not None and 0 <= idx < len(chunk):
                key = chunk[idx][0]
                unresolved_keys.append(key)
                unresolved.append({"key": key, "reason": "watchlo_request_rejected", "status": "rejected", "error": detail or None})
                chunk = [row for pos, row in enumerate(chunk) if pos != idx]
                if not chunk:
                    break
                continue
            for key, _ in chunk:
                unresolved_keys.append(key)
                unresolved.append({"key": key, "reason": reason, "status": reason, "error": detail or None})
            if status in (401, 403, 429) or status >= 500:
                stop_reason = reason
            break
    _log(feature, "debug", "batch_write_done", path=str(path).split("?")[0], confirmed=len(confirmed), unresolved=len(unresolved_keys))
    return {
        "ok": not unresolved_keys,
        "count": len(confirmed),
        "confirmed_keys": list(dict.fromkeys(confirmed)),
        "unresolved_keys": list(dict.fromkeys(unresolved_keys)),
        "unresolved": unresolved,
    }


def write_result(rows: Sequence[tuple[str, Mapping[str, Any]]], result: Mapping[str, Any] | None = None) -> dict[str, Any]:
    data = dict(result or {})
    confirmed = [str(k) for k in (data.get("confirmed_keys") or []) if str(k or "").strip()]
    unresolved = list(data.get("unresolved") or [])
    unresolved_keys = [str(k) for k in (data.get("unresolved_keys") or []) if str(k or "").strip()]
    if not unresolved_keys:
        unresolved_keys = [str(row.get("key")) for row in unresolved if isinstance(row, Mapping) and row.get("key")]
    return {
        "ok": bool(data.get("ok", not unresolved)) and not unresolved,
        "count": int(data.get("count") if data.get("count") is not None else len(confirmed)),
        "confirmed_keys": list(dict.fromkeys(confirmed)),
        "unresolved_keys": list(dict.fromkeys(unresolved_keys)),
        "unresolved": unresolved,
    }


def search(adapter: Any, query: str, entity: str = "movie", *, limit: int = 20) -> list[dict[str, Any]]:
    typ = "show" if _norm_type(entity) == "show" else "movie"
    response = request(adapter, "GET", "/search", params={"q": str(query or "").strip(), "type": typ, "limit": max(1, min(int(limit or 20), 50))})
    data = body_of(response)
    rows = extract_rows(data, ("results", "items", "data", "search"))
    if rows is None:
        return []
    out: list[dict[str, Any]] = []
    for row in rows:
        item = parse_media_row(row, default_type=typ)
        if not item:
            continue
        media_id = _mapping(_mapping(row).get("media")) or _mapping(row)
        title = str(_first_present(item.get("title"), _title_from(media_id)) or "").strip()
        year = item.get("year") or _year_from(media_id)
        ids = dict(item.get("ids") or {})
        if row and isinstance(row, Mapping) and row.get("mediaType") is None:
            row_obj = _mapping(row.get("media")) or _mapping(row)
            ids.update(ids_from_watchlo(row_obj, include_watchlo_id=bool(row_obj.get("id") and row_obj.get("ids"))))
        out.append({"title": title, "year": year, "ids": ids})
    return out


def _window_tokens(item: Mapping[str, Any]) -> set[str]:
    typ = _item_type(item)
    ids = _item_ids(item)
    if typ == "movie":
        return {f"movie|{name}:{str(value).lower()}" for name, value in ids.items() if value}
    if typ != "episode":
        return set()
    season = as_int(item.get("season"))
    episode = as_int(item.get("episode"))
    show_ids = _item_show_ids(item)
    if season is None or episode is None:
        return set()
    out = {f"episode|{name}:{str(value).lower()}#{season}x{episode}" for name, value in show_ids.items() if value}
    own = _item_ids(item)
    for name, value in own.items():
        if show_ids.get(name) != value:
            out.add(f"episode|{name}:{str(value).lower()}#{season}x{episode}")
    return out


def same_watch_adds(adapter: Any, items: Sequence[Mapping[str, Any]], window: int) -> tuple[list[Mapping[str, Any]], list[Mapping[str, Any]]]:
    if window <= 0 or not items:
        return list(items), []
    from . import _history

    plays: dict[str, list[int]] = {}
    for row in _history.build_index(adapter).values():
        epoch = history_epoch_from_item(row)
        if epoch is None:
            continue
        for token in _window_tokens(row):
            plays.setdefault(token, []).append(epoch)
    merged: set[int] = set()
    for position in sorted(range(len(items)), key=lambda n: history_epoch_from_item(items[n]) or 0):
        item = items[position]
        epoch = history_epoch_from_item(item)
        if epoch is None:
            continue
        tokens = _window_tokens(item)
        if any(abs(epoch - other) < window for token in tokens for other in plays.get(token, ())):
            merged.add(position)
        else:
            for token in tokens:
                plays.setdefault(token, []).append(epoch)
    if not merged:
        return list(items), []
    return ([item for n, item in enumerate(items) if n not in merged],
            [item for n, item in enumerate(items) if n in merged])


def list_item_id_from_row(row: Mapping[str, Any]) -> str:
    if not isinstance(row, Mapping):
        return ""
    explicit = _first_present(
        row.get("itemId"), row.get("item_id"), row.get("listItemId"), row.get("list_item_id"),
        row.get("entryId"), row.get("entry_id"),
    )
    if explicit not in (None, ""):
        return str(explicit).strip()
    nested = any(isinstance(row.get(key), Mapping) for key in ("movie", "show", "episode", "media", "item"))
    if nested or "mediaType" in row or "media_type" in row:
        value = _first_present(row.get("id"), row.get("list_id"))
        return str(value).strip() if value not in (None, "") else ""
    value = _first_present(row.get("id"))
    return str(value).strip() if value not in (None, "") else ""


def list_row_to_item(row: Mapping[str, Any], *, index: int = 0) -> tuple[dict[str, Any] | None, str]:
    if not isinstance(row, Mapping):
        return None, ""
    item = parse_media_row(row)
    if not item:
        return None, ""
    list_id = list_item_id_from_row(row)
    if list_id:
        item["_watchlo_list_item_id"] = list_id
    added = _first_present(row.get("addedAt"), row.get("added_at"), row.get("listedAt"), row.get("createdAt"))
    if added:
        stamp = iso_z(added)
        if stamp:
            item["added_at"] = stamp
    position = as_int(_first_present(row.get("position"), row.get("order"), row.get("index")))
    item["_watchlo_position"] = position if position is not None else index + 1
    return id_minimal(item), list_id


__all__ = [
    "API_BASE",
    "DEFAULT_GET_PER_SEC",
    "DEFAULT_POST_PER_SEC",
    "DEFAULT_TIMEOUT",
    "DEFAULT_WATCHLIST",
    "ID_SOURCES",
    "LIST_ITEMS_PUT_MAX",
    "MAX_PAGE_LIMIT",
    "ME_URL",
    "PAGE_LIMIT",
    "PROVIDER",
    "REMOVE_BATCH_SIZE",
    "URL_HISTORY",
    "URL_HISTORY_REMOVE",
    "URL_LIST",
    "URL_LIST_ITEMS",
    "URL_LISTS",
    "URL_PLAYBACK",
    "URL_PLAYBACK_ITEM",
    "URL_RATINGS",
    "URL_RATINGS_REMOVE",
    "URL_RESOLVE",
    "URL_SEARCH",
    "URL_WATCHLIST_ITEMS",
    "WRITE_BATCH_SIZE",
    "WatchloSyncError",
    "as_float",
    "as_int",
    "body_of",
    "cfg_float",
    "cfg_section",
    "epoch_of",
    "error_reason",
    "extract_rows",
    "fetch_rows",
    "ids_from_watchlo",
    "instance_id",
    "iso_z",
    "item_key",
    "key_of",
    "list_item_id_from_row",
    "list_row_to_item",
    "media_ref",
    "not_future",
    "now_iso",
    "parse_media_row",
    "positive_int",
    "post_batch",
    "progress_values",
    "provider_block",
    "rating_value",
    "request",
    "resolve_show_id",
    "response_json",
    "same_watch_adds",
    "search",
    "watched_at",
    "write_list_ref",
    "write_result",
    "_log",
    "_send",
    "_error_detail",
    "_first_present",
    "_ids_object",
    "_item_ids",
    "_item_show_ids",
    "_item_type",
    "_mapping",
    "_norm_type",
    "_retry_after",
    "_window_tokens",
]
