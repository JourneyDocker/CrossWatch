# CrossWatch Watchlo provider tests
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest


class _Resp:
    def __init__(self, status_code: int = 200, payload: Any = None, headers: dict[str, str] | None = None) -> None:
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.text = json.dumps(self._payload)
        self.headers = dict(headers or {})

    def json(self) -> Any:
        return self._payload


class FakeWatchlo:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.scrobble_replies: dict[str, Any] = {}

    def request_with_auth(self, session: Any, method: str, url: str, **kwargs: Any) -> _Resp:
        self.calls.append({"method": method, "url": url, **kwargs})
        path = url.split("https://watchlo.tv/api/v1", 1)[-1]
        payload = kwargs.get("json") or {}
        params = kwargs.get("params") or {}
        if method == "POST" and path.startswith("/scrobble/"):
            action = path.rsplit("/", 1)[-1]
            progress = payload.get("progress")
            if progress is None and payload.get("durationMs"):
                progress = round(float(payload.get("positionMs") or 0) / float(payload["durationMs"]) * 100, 3)
            reply = self.scrobble_replies.get(action)
            if callable(reply):
                reply = reply(payload)
            if isinstance(reply, _Resp):
                return reply
            default_status = {"start": "playing", "pause": "paused"}.get(
                action, "scrobbled" if float(progress or 0) >= 80 else "stopped",
            )
            body: dict[str, Any] = {"status": default_status, "progress": progress}
            if action == "stop" and default_status == "scrobbled":
                body["historyId"] = 726305
            if isinstance(reply, dict):
                body.update(reply)
            return _Resp(200, body)
        if method == "GET" and path == "/me":
            return _Resp(200, {"id": 7, "username": "watchlo_user", "email": "u@example.com", "permissions": ["read:history", "write:history"]})
        if method == "GET" and path == "/me?bad":
            return _Resp(401, {"error": "unauthorized"})
        if method == "POST" and path == "/media/resolve":
            if payload.get("mediaType") == "movie":
                return _Resp(200, {"media": {"id": 5, "mediaType": "movie", "title": "Fight Club", "year": 1999,
                                             "ids": {"watchlo": 5, "tmdb": 550, "imdb": "tt0137523"}}})
            return _Resp(200, {"media": {"id": 123, "mediaType": "show", "title": "Game of Thrones", "ids": {"watchlo": 123, "tmdb": 1399}}})
        if method == "GET" and path == "/shows/123/seasons":
            return _Resp(200, {"show": {"id": 123, "title": "Game of Thrones"}, "seasons": [
                {"seasonNumber": 1, "episodes": [
                    {"id": 101850, "episodeNumber": 1, "title": "Winter Is Coming", "runtime": 62, "ids": {"watchlo": 101850}},
                    {"id": 101851, "episodeNumber": 2, "title": "The Kingsroad"},
                ]},
            ]})
        if method == "GET" and path == "/lists/watchlist/items":
            return _Resp(200, {"list": {"id": "watchlist", "name": "Watchlist"}, "items": [
                {"id": 501, "position": 1, "mediaType": "movie", "movie": {"id": 5, "title": "Fight Club", "year": 1999, "ids": {"watchlo": 5, "tmdb": 550, "imdb": "tt0137523"}}},
                {"id": 502, "position": 2, "mediaType": "show", "show": {"id": 6, "title": "Severance", "year": 2022, "ids": {"watchlo": 6, "tmdb": 95396}}},
            ], "pagination": {"page": 1, "limit": 500, "total": 2, "totalPages": 1}})
        if method == "GET" and path == "/history":
            page = int(params.get("page") or 1)
            if page == 1:
                return _Resp(200, {"history": [
                    {"id": 900, "mediaType": "movie", "watchedAt": "2026-01-02T03:04:05.000Z", "dateUnknown": False,
                     "movie": {"id": 5, "title": "Fight Club", "year": 1999, "ids": {"watchlo": 5, "tmdb": 550, "imdb": "tt0137523"}}},
                    {"id": 901, "mediaType": "episode", "watchedAt": "2026-01-03T03:04:05.000Z", "dateUnknown": False,
                     "show": {"id": 123, "title": "Game of Thrones", "year": 2011, "ids": {"watchlo": 123, "tmdb": 1399, "imdb": "tt0944947"}},
                     "episode": {"id": 101850, "season": 1, "number": 1, "title": "Winter Is Coming", "ids": {"watchlo": 101850, "trakt": None}}},
                ], "pagination": {"page": 1, "limit": 500, "total": 2, "totalPages": 1}})
            return _Resp(200, {"history": [], "pagination": {"page": page, "limit": 500, "total": 2, "totalPages": 1}})
        if method == "POST" and path == "/history":
            items = payload.get("items") or []
            results = [{"index": i, "status": "added", "historyId": 1000 + i} for i, _ in enumerate(items)]
            return _Resp(200, {"added": len(items), "duplicates": 0, "failed": 0, "results": results})
        if method == "POST" and path == "/history/remove":
            ids = payload.get("ids") or []
            return _Resp(200, {"deleted": len(ids), "notFound": []})
        if method == "GET" and path == "/ratings":
            return _Resp(200, {"ratings": [
                {"mediaType": "movie", "rating": 9, "ratedAt": "2026-01-02T03:04:05.000Z",
                 "movie": {"id": 5, "title": "Fight Club", "year": 1999, "ids": {"watchlo": 5, "tmdb": 550}}},
                {"mediaType": "episode", "rating": 8, "ratedAt": "2026-01-03T03:04:05.000Z",
                 "show": {"id": 123, "title": "Game of Thrones", "ids": {"watchlo": 123, "tmdb": 1399}},
                 "episode": {"id": 101850, "season": 1, "number": 1, "title": "Winter Is Coming", "ids": {"watchlo": 101850}}},
            ], "pagination": {"page": 1, "limit": 500, "total": 2, "totalPages": 1}})
        if method == "POST" and path == "/ratings":
            items = payload.get("items") or []
            return _Resp(200, {"results": [{"index": i, "status": "set"} for i, _ in enumerate(items)]})
        if method == "POST" and path == "/ratings/remove":
            items = payload.get("items") or []
            return _Resp(200, {"results": [{"index": i, "status": "removed"} for i, _ in enumerate(items)]})
        if method == "GET" and path == "/playback":
            return _Resp(200, {"playback": [
                {"id": "pb-1", "mediaType": "movie", "positionMs": 600000, "durationMs": 8160000, "progress": 7.4, "updatedAt": "2026-01-02T03:04:05.000Z",
                 "movie": {"id": 5, "title": "Fight Club", "year": 1999, "ids": {"watchlo": 5, "tmdb": 550}}},
                {"id": "pb-2", "mediaType": "episode", "positionMs": 300000, "durationMs": 3600000, "progress": 8.3, "updatedAt": "2026-01-03T03:04:05.000Z",
                 "show": {"id": 123, "title": "Game of Thrones", "ids": {"watchlo": 123, "tmdb": 1399}},
                 "episode": {"id": 101850, "season": 1, "number": 1, "title": "Winter Is Coming", "ids": {"watchlo": 101850}}},
            ], "pagination": {"page": 1, "limit": 500, "total": 2, "totalPages": 1}})
        if method == "PUT" and path == "/playback":
            return _Resp(200, {"ok": True})
        if method == "DELETE" and path.startswith("/playback/"):
            return _Resp(200, {"ok": True})
        if method == "GET" and path == "/lists":
            return _Resp(200, {"lists": [
                {"id": "watchlist", "slug": "watchlist", "name": "Watchlist", "privacy": "private", "itemCount": 2, "updatedAt": "2026-01-03T03:04:05.000Z"},
                {"id": 42, "slug": "favorites-list", "name": "Favorites List", "privacy": "private", "itemCount": 1, "updatedAt": "2026-01-03T03:04:05.000Z"},
            ], "pagination": {"page": 1, "limit": 500, "total": 2, "totalPages": 1}})
        if method == "GET" and path == "/lists/42":
            return _Resp(200, {"list": {"id": 42, "slug": "favorites-list", "name": "Favorites List", "privacy": "private", "updatedAt": "2026-01-03T03:04:05.000Z"}})
        if method == "GET" and path == "/lists/42/items":
            return _Resp(200, {"list": {"id": 42}, "items": [
                {"id": 701, "position": 1, "mediaType": "movie", "movie": {"id": 5, "title": "Fight Club", "year": 1999, "ids": {"watchlo": 5, "tmdb": 550}}},
            ], "pagination": {"page": 1, "limit": 500, "total": 1, "totalPages": 1}})
        if method == "POST" and path == "/lists":
            return _Resp(200, {"list": {"id": 43, "name": payload.get("name"), "privacy": payload.get("privacy"), "itemCount": 0}})
        if method == "PATCH" and path.startswith("/lists/42"):
            return _Resp(200, {"list": {"id": 42, "name": payload.get("name", "Favorites List"), "privacy": payload.get("privacy", "private")}})
        if method == "DELETE" and path == "/lists/42":
            return _Resp(200, {"ok": True})
        if method == "POST" and path.endswith("/items"):
            items = payload.get("items") or []
            return _Resp(200, {"items": [{"index": i, "status": "added"} for i, _ in enumerate(items)]})
        if method == "PUT" and path.endswith("/items"):
            return _Resp(200, {"ok": True})
        if method == "DELETE" and path.endswith("/items"):
            return _Resp(200, {"removed": len(payload.get("itemIds") or []), "notFound": []})
        if method == "GET" and path == "/search":
            return _Resp(200, {"results": [
                {"id": 603, "mediaType": "movie", "title": "The Matrix", "year": 1999, "ids": {"watchlo": 603, "tmdb": 603, "imdb": "tt0133093"}},
            ]})
        return _Resp(404, {"error": "not_found"})


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeWatchlo:
    from providers.auth import _auth_WATCHLO as auth

    f = FakeWatchlo()
    monkeypatch.setattr(auth, "request_with_auth", f.request_with_auth)
    return f


class Adapter:
    def __init__(self, cfg: dict[str, Any] | None = None) -> None:
        self.config = cfg or {"watchlo": {"api_token": "wlo_test", "auth_error": ""}}
        self.instance_id = "default"
        self.session = None


def test_manifest_registers_watchlo_and_matches_ui_features() -> None:
    from cw_platform.modules_registry import MODULES, load_sync_ops, sync_provider_names, sync_provider_supports_feature
    from providers.sync._mod_WATCHLO import OPS, WATCHLOModule, __VERSION__, get_manifest

    manifest = dict(get_manifest())
    features = dict(manifest["features"])
    assert manifest["name"] == "WATCHLO"
    assert manifest["label"] == "Watchlo"
    assert manifest["version"] == __VERSION__
    assert features == {"watchlist": True, "ratings": True, "history": True, "progress": True, "playlists": True}
    assert manifest["capabilities"]["scrobble"]["write"] is True
    assert manifest["capabilities"]["scrobble"]["actions"] == ["start", "pause", "stop"]
    assert manifest["capabilities"]["progress"]["completion_policy"]["stop_scrobble"]["marks_watched_percent"] == 80
    assert OPS.features() == features
    assert MODULES["SYNC"]["_mod_WATCHLO"] == "providers.sync._mod_WATCHLO"
    assert "WATCHLO" in sync_provider_names()
    assert load_sync_ops("WATCHLO") is OPS
    assert sync_provider_supports_feature("WATCHLO", "progress") is True
    assert OPS.is_configured({"watchlo": {"api_token": "wlo_test"}}) is True
    assert OPS.is_configured({"watchlo": {}}) is False
    assert WATCHLOModule({"watchlo": {"api_token": "wlo_test"}}).manifest()["name"] == "WATCHLO"

    meta = Path("assets/helpers/provider-meta.js").read_text(encoding="utf-8")
    line = next(ln for ln in meta.splitlines() if "WATCHLO: { key:" in ln)
    for name, enabled in features.items():
        found = re.search(rf"\b{name}: (true|false)\b", line)
        assert found and (found.group(1) == "true") is bool(enabled), name


def test_auth_validation_and_account_info(monkeypatch: pytest.MonkeyPatch) -> None:
    from providers.auth import _auth_WATCHLO as auth

    class _Get:
        def get(self, url: str, **kwargs: Any) -> _Resp:
            assert url == auth.ME_URL
            assert kwargs["headers"]["Authorization"] == "Bearer wlo_test"
            return _Resp(200, {"user": {"id": 7, "username": "watchlo_user", "email": "u@example.com", "permissions": ["read:history", "write:history"]}})

    monkeypatch.setattr(auth.requests, "get", _Get().get)
    ok, reason, info = auth.validate_token("wlo_test")
    assert ok and reason == ""
    assert info["username"] == "watchlo_user"
    assert info["user_id"] == "7"
    assert info["write_access"] is True
    assert auth.is_configured({"api_token": "wlo_test", "auth_error": ""}) is True
    assert auth.is_configured({"api_token": "wlo_test", "auth_error": "reconnect_required"}) is True
    assert auth.needs_reconnect({"api_token": "wlo_test", "auth_error": "reconnect_required"}) is True
    assert auth.status_for_block({"api_token": "wlo_test", "auth_error": "reconnect_required"})["connected"] is False


def test_config_normalizes_watchlo_block(config_base) -> None:
    from cw_platform.config_base import DEFAULT_CFG, _normalize_watchlo

    cfg = {"watchlo": {"api_token": "  wlo_test  ", "permissions": ["read:history"], "timeout": 500, "rate_limit": {"get_per_sec": 99, "post_per_sec": 0}}}
    _normalize_watchlo(cfg)
    block = cfg["watchlo"]
    assert block["api_token"] == "wlo_test"
    assert block["auth_method"] == "api_key"
    assert block["timeout"] == 120.0
    assert block["rate_limit"]["get_per_sec"] == 99.0
    assert block["rate_limit"]["post_per_sec"] == 0.0
    assert DEFAULT_CFG["watchlo"]["api_token"] == ""


def test_history_and_ratings_and_progress_read(fake: FakeWatchlo) -> None:
    from providers.sync.watchlo import _history, _progress, _ratings

    hist = _history.build_index(Adapter())
    assert set(hist) == {"tmdb:550", "tmdb:1399#s01e01"}
    movie = hist["tmdb:550"]
    assert movie["_watchlo_history_id"] == "900"
    assert movie["watched_at"] == "2026-01-02T03:04:05.000Z"
    ep = hist["tmdb:1399#s01e01"]
    assert ep["_watchlo_history_id"] == "901"
    assert ep["show_ids"]["tmdb"] == "1399"
    assert ep["season"] == 1 and ep["episode"] == 1
    assert ep["title"] == "Winter Is Coming"

    ratings = _ratings.build_index(Adapter())
    assert set(ratings) == {"tmdb:550", "tmdb:1399#s01e01"}
    assert ratings["tmdb:550"]["rating"] == 9
    assert ratings["tmdb:1399#s01e01"]["rating"] == 8

    progress = _progress.build_index(Adapter())
    assert set(progress) == {"tmdb:550", "tmdb:1399#s01e01"}
    assert progress["tmdb:550"]["progress_percent"] == pytest.approx(7.35, abs=0.1)
    assert progress["tmdb:550"]["_watchlo_playback_id"] == "pb-1"


def test_fetch_rows_handles_ignored_page_and_total_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    from providers.auth import _auth_WATCHLO as auth
    from providers.sync.watchlo._common import WatchloSyncError, fetch_rows

    calls: list[dict[str, Any]] = []

    def fake_request(session: Any, method: str, url: str, **kwargs: Any) -> _Resp:
        params = dict(kwargs.get("params") or {})
        calls.append(params)
        if "offset" in params:
            offset = int(params["offset"])
            rows = [{"id": offset + i} for i in range(50)] if offset == 500 else [{"id": offset + i} for i in range(50)]
            return _Resp(200, {"items": rows})
        page = int(params.get("page") or 1)
        if page == 1:
            return _Resp(200, {"items": [{"id": i} for i in range(500)]})
        if page == 2:
            # Broken server ignored page=2 and returned page 1 again.
            return _Resp(200, {"items": [{"id": i} for i in range(500)]})
        return _Resp(200, {"items": []})

    monkeypatch.setattr(auth, "request_with_auth", fake_request)
    rows = fetch_rows(Adapter(), "https://watchlo.tv/api/v1/lists/watchlist/items", keys=("items",), what="watchlist")
    assert len(rows) == 550
    assert [call.get("page") for call in calls[:2]] == [1, 2]
    assert calls[2] == {"offset": 500, "limit": 500}

    calls.clear()

    def all_items_request(session: Any, method: str, url: str, **kwargs: Any) -> _Resp:
        calls.append(dict(kwargs.get("params") or {}))
        return _Resp(200, {
            "list": {"id": "watchlist", "itemCount": 550},
            "items": [{"id": i} for i in range(550)],
            "pagination": {"page": 1, "limit": 500, "total": 550, "totalPages": 2},
        })

    monkeypatch.setattr(auth, "request_with_auth", all_items_request)
    rows = fetch_rows(Adapter(), "https://watchlo.tv/api/v1/lists/watchlist/items", keys=("items",), what="watchlist")
    assert len(rows) == 550 and len(calls) == 1

    calls.clear()

    def repeated_request(session: Any, method: str, url: str, **kwargs: Any) -> _Resp:
        params = dict(kwargs.get("params") or {})
        calls.append(params)
        body = {"items": [{"id": i} for i in range(500)]}
        if "pagination" not in params and len(calls) == 1:
            body["pagination"] = {"page": 1, "limit": 500, "total": 600, "totalPages": 2}
        return _Resp(200, body)

    monkeypatch.setattr(auth, "request_with_auth", repeated_request)
    with pytest.raises(WatchloSyncError) as exc:
        fetch_rows(Adapter(), "https://watchlo.tv/api/v1/lists/watchlist/items", keys=("items",), what="watchlist")
    assert str(exc.value.reason) == "watchlo_watchlist_repeated_page"


def test_watchlist_read_and_episode_add_resolves_show(fake: FakeWatchlo) -> None:
    from providers.sync.watchlo import _watchlist

    idx = _watchlist.build_index(Adapter())
    assert set(idx) == {"tmdb:550", "tmdb:95396#show"}
    assert idx["tmdb:550"]["_watchlo_list_item_id"] == "501"

    res = _watchlist.add(Adapter(), [
        {"type": "movie", "ids": {"tmdb": "603"}},
        {"type": "episode", "show_ids": {"tmdb": "1399"}, "season": 1, "episode": 1},
    ])
    assert res["ok"] and res["count"] == 2
    resolve = next(call for call in fake.calls if call["method"] == "POST" and call["url"].endswith("/media/resolve"))
    assert resolve["json"]["mediaType"] == "show" and resolve["json"]["tmdbId"] == 1399
    add = next(call for call in fake.calls if call["method"] == "POST" and call["url"].endswith("/lists/watchlist/items"))
    assert add["json"]["items"] == [
        {"mediaType": "movie", "tmdbId": 603},
        {"mediaType": "episode", "showId": 123, "seasonNumber": 1, "episodeNumber": 1},
    ]


def test_watchlist_remove_uses_item_ids(fake: FakeWatchlo) -> None:
    from providers.sync.watchlo import _watchlist

    res = _watchlist.remove(Adapter(), [{"type": "movie", "ids": {"tmdb": "550"}}])
    assert res["ok"] and res["count"] == 1
    call = next(call for call in fake.calls if call["method"] == "DELETE" and call["url"].endswith("/lists/watchlist/items"))
    assert call["json"]["itemIds"] == [501]


def test_history_add_and_remove(fake: FakeWatchlo) -> None:
    from providers.sync.watchlo import _history

    res = _history.add(Adapter(), [
        {"type": "movie", "ids": {"tmdb": "550"}, "watched_at": "2026-01-02T03:04:05Z"},
        {"type": "episode", "show_ids": {"tmdb": "1399"}, "season": 1, "episode": 1, "title": "Winter Is Coming", "watched_at": "2026-01-03T03:04:05Z"},
    ])
    assert res["ok"] and res["count"] == 2
    add = next(call for call in fake.calls if call["method"] == "POST" and call["url"].endswith("/history"))
    assert add["json"]["items"] == [
        {"mediaType": "movie", "tmdbId": 550, "watchedAt": "2026-01-02T03:04:05.000Z"},
        {"mediaType": "episode", "showTmdbId": 1399, "seasonNumber": 1, "episodeNumber": 1, "watchedAt": "2026-01-03T03:04:05.000Z"},
    ]
    fake.calls.clear()
    res2 = _history.remove(Adapter(), [{"type": "movie", "ids": {"tmdb": "550"}}])
    assert res2["ok"] and res2["count"] == 1
    remove = next(call for call in fake.calls if call["method"] == "POST" and call["url"].endswith("/history/remove"))
    assert remove["json"]["ids"] == [900]


def test_history_unknown_date_is_skipped() -> None:
    from providers.sync.watchlo import _history

    res = _history.add(Adapter(), [{"type": "movie", "ids": {"tmdb": "550"}}])
    assert not res["ok"]
    assert res["unresolved"][0]["reason"] in {"watchlo_unknown_date_unsupported", "missing_watched_at"}


def test_ratings_write_and_remove(fake: FakeWatchlo) -> None:
    from providers.sync.watchlo import _ratings

    res = _ratings.add(Adapter(), [
        {"type": "movie", "ids": {"tmdb": "550"}, "rating": 9.2, "rated_at": "2026-01-02T03:04:05Z"},
        {"type": "episode", "show_ids": {"tmdb": "1399"}, "season": 1, "episode": 1, "rating": 7.6},
    ])
    assert res["ok"] and res["count"] == 2
    add = next(call for call in fake.calls if call["method"] == "POST" and call["url"].endswith("/ratings"))
    assert add["json"]["items"][0] == {"mediaType": "movie", "tmdbId": 550, "rating": 9, "ratedAt": "2026-01-02T03:04:05.000Z"}
    assert add["json"]["items"][1] == {"mediaType": "episode", "showTmdbId": 1399, "seasonNumber": 1, "episodeNumber": 1, "rating": 8}

    fake.calls.clear()
    res2 = _ratings.remove(Adapter(), [{"type": "movie", "ids": {"tmdb": "550"}}])
    assert res2["ok"] and res2["count"] == 1
    remove = next(call for call in fake.calls if call["method"] == "POST" and call["url"].endswith("/ratings/remove"))
    assert remove["json"]["items"] == [{"mediaType": "movie", "tmdbId": 550}]


def test_progress_write_and_remove(fake: FakeWatchlo) -> None:
    from providers.sync.watchlo import _progress

    res = _progress.add(Adapter(), [
        {"type": "movie", "ids": {"tmdb": "550"}, "progress_ms": 600000, "duration_ms": 8160000},
        {"type": "episode", "show_ids": {"tmdb": "1399"}, "season": 1, "episode": 1, "progress_percent": 25, "duration_ms": 3600000},
    ])
    assert res["ok"] and res["count"] == 2
    puts = [call for call in fake.calls if call["method"] == "PUT" and call["url"].endswith("/playback")]
    assert [call["json"] for call in puts] == [
        {"item": {"mediaType": "movie", "tmdbId": 550}, "positionMs": 600000, "durationMs": 8160000},
        {"item": {"mediaType": "episode", "showTmdbId": 1399, "seasonNumber": 1, "episodeNumber": 1}, "positionMs": 900000, "durationMs": 3600000},
    ]
    fake.calls.clear()
    res2 = _progress.remove(Adapter(), [{"type": "movie", "ids": {"tmdb": "550"}}])
    assert res2["ok"] and res2["count"] == 1
    delete = next(call for call in fake.calls if call["method"] == "DELETE")
    assert delete["url"].endswith("/playback/pb-1")


def test_playlists_read_write_reorder(fake: FakeWatchlo) -> None:
    from providers.sync.watchlo import _playlists

    resources = _playlists.list_resources(Adapter())
    assert [r.id for r in resources] == ["watchlist", "42"]
    snap = _playlists.get_snapshot(Adapter(), "42")
    assert snap.resource.name == "Favorites List"
    assert [it.key for it in snap.items] == ["tmdb:550"]
    assert snap.items[0].playlist_item_id == "701"

    created = _playlists.create(Adapter(), "My List", privacy="public")
    assert created.id == "43" and created.name == "My List"
    renamed = _playlists.rename(Adapter(), "42", "New Name")
    assert renamed.name == "New Name"
    add = _playlists.add(Adapter(), "42", [{"type": "movie", "ids": {"tmdb": "603"}}])
    assert add["ok"] and add["count"] == 1
    removed = _playlists.remove(Adapter(), "42", [{"type": "movie", "ids": {"tmdb": "550"}}])
    assert removed["ok"] and removed["count"] == 1
    reorder = _playlists.reorder(Adapter(), "42", ["tmdb:550"])
    assert reorder["ok"] and reorder["reordered"] == 0  # already in that order
    with pytest.raises(Exception):
        _playlists.delete(Adapter(), "watchlist")


def test_catalog_layout_and_movie_lookup(fake: FakeWatchlo) -> None:
    from services import catalog_lookup as lookup

    assert lookup.LABELS["WATCHLO"] == "Watchlo"
    assert "WATCHLO" in lookup.FETCHERS and "WATCHLO" in lookup.MOVIES
    cfg = {"watchlo": {"api_token": "wlo_test", "auth_error": ""}}
    layout = lookup._watchlo(None, cfg, "default", {"tmdb": "1399"}, {1})
    assert layout["title"] == "Game of Thrones" and layout["counts"] == {1: 2}
    assert layout["seasons"][1] == [
        dict(episode=1, title="Winter Is Coming", ids={"watchlo": "101850"}, runtime=62),
        dict(episode=2, title="The Kingsroad", ids={"watchlo": "101851"}, runtime=None),
    ]
    resolve = next(call for call in fake.calls if call["method"] == "POST" and call["url"].endswith("/media/resolve"))
    assert resolve["json"] == {"mediaType": "show", "syncEpisodes": True, "tmdbId": 1399}
    seasons = next(call for call in fake.calls if call["method"] == "GET" and call["url"].endswith("/shows/123/seasons"))
    assert seasons["params"] == {"includeEpisodes": "true"}

    movie = lookup._watchlo_movie(None, cfg, "default", {"imdb": "tt0137523"})
    assert movie == dict(title="Fight Club", year=1999, ids={"watchlo": "5", "tmdb": "550", "imdb": "tt0137523"})


def test_search_catalog_and_ui_lists() -> None:
    from services.interactive_sync_catalogs import PROVIDERS, destination_rows
    from providers.auth import _auth_WATCHLO as auth

    assert "WATCHLO" in PROVIDERS
    f = FakeWatchlo()
    real = auth.request_with_auth
    auth.request_with_auth = f.request_with_auth
    try:
        rows = destination_rows(None, {"watchlo": {"api_token": "wlo_test"}}, {"provider": "WATCHLO", "instance": "default"}, {"api_token": "wlo_test"}, "matrix", "movie")
    finally:
        auth.request_with_auth = real
    assert rows == [{"title": "The Matrix", "year": 1999, "ids": {"watchlo": "603", "tmdb": "603", "imdb": "tt0133093"}}]


def test_playback_progress_adapter_registers_watchlo(config_base, monkeypatch: pytest.MonkeyPatch) -> None:
    from services.playback_progress.service import PHASE1_PROVIDERS, PlaybackProgressService
    from services.playback_progress.adapters.watchlo import WatchloPlaybackAdapter

    assert "watchlo" in PHASE1_PROVIDERS
    service = PlaybackProgressService()
    assert isinstance(service.adapters.get("watchlo"), WatchloPlaybackAdapter)

    from providers.auth import _auth_WATCHLO as auth

    fake = FakeWatchlo()
    monkeypatch.setattr(auth, "request_with_auth", fake.request_with_auth)
    result = service.adapters["watchlo"].list_progress(
        {"watchlo": {"api_token": "wlo_test", "auth_error": ""}},
        instance_id="default", instance_label="Watchlo Default",
    )
    assert result.ok and len(result.items) == 2
    assert result.items[0].provider == "watchlo"
    assert result.items[0].progress_percent == pytest.approx(7.35, abs=0.1)


def test_scrobble_and_rating_forwarding_surface_is_enabled() -> None:
    import providers.webhooks.plex as wh
    from providers.scrobble.plex.ratings_sync import OPS_RATING_SINKS, RATING_SINKS
    from providers.scrobble.route_ratings import EPISODE_SINKS, OPS_SINKS
    from providers.scrobble.routes import ROUTE_RATING_SINKS, ROUTE_SINKS
    from providers.scrobble.watch_manager import _make_sink
    from providers.scrobble.watchlo.sink import WatchloSink
    from providers.sync._mod_WATCHLO import get_manifest
    from providers.webhooks.config import _SINK_CREDENTIALS, sink_configured, webhook_sinks
    from providers.webhooks.dispatch import _make_sink as make_webhook_sink

    root = Path(__file__).resolve().parents[1]
    assert "watchlo" in ROUTE_SINKS and "watchlo" in ROUTE_RATING_SINKS
    assert "watchlo" in OPS_RATING_SINKS and "watchlo" in RATING_SINKS
    assert "watchlo" in OPS_SINKS and "watchlo" in EPISODE_SINKS
    assert get_manifest()["capabilities"]["scrobble"]["write"] is True
    assert _SINK_CREDENTIALS.get("watchlo") == ("api_token",)
    cfg = {"watchlo": {"api_token": "wlo_test", "auth_error": ""}}
    assert sink_configured(cfg, "watchlo", "default") is True
    assert isinstance(_make_sink("watchlo", lambda: cfg, "default"), WatchloSink)
    assert isinstance(make_webhook_sink("watchlo", "default", lambda: cfg), WatchloSink)
    assert "watchlo" in webhook_sinks({**cfg, "scrobble": {"webhook": {"sinks": ["watchlo"]}}}, "plex", "default")
    assert "plex_watchlo_ratings" in wh._DEF_WEBHOOK
    assert 'enable_watchlo = "watchlo" in custom_targets' in (root / "providers" / "scrobble" / "plex" / "watch.py").read_text(encoding="utf-8")
    assert '"watchlo": bool(watch.get("plex_watchlo_ratings"))' in (root / "api" / "scrobblerManagementAPI.py").read_text(encoding="utf-8")
    meta = (root / "assets" / "helpers" / "provider-meta.js").read_text(encoding="utf-8")
    line = next(ln for ln in meta.splitlines() if "WATCHLO: { key:" in ln)
    assert "scrobblerSink: true" in line
    for rel, prefix in (
        ("assets/js/scrobbler.js", "const plexRatingSinks ="),
        ("assets/js/modals/scrobbler-route/index.js", "const sinks ="),
        ("assets/js/modals/scrobbler-route/index.js", "const ratingSinks ="),
        ("assets/js/modals/scrobbler-webhook/index.js", "const sinks ="),
        ("assets/js/modals/scrobbler-webhook/index.js", "const ratingSinks ="),
    ):
        text = (root / rel).read_text(encoding="utf-8")
        candidate = next(ln for ln in text.splitlines() if prefix in ln)
        assert '"watchlo"' in candidate


def _scrobble_event(**changes: Any):
    from providers.scrobble.scrobble import ScrobbleEvent

    base = {
        "action": "start",
        "media_type": "movie",
        "ids": {"tmdb": "550", "imdb": "tt0137523"},
        "title": "Fight Club",
        "year": 1999,
        "season": None,
        "number": None,
        "progress": 10.0,
        "account": "tester",
        "server_uuid": "server",
        "session_key": "session",
        "raw": {},
    }
    base.update(changes)
    return ScrobbleEvent(**base)


def test_watchlo_sink_uses_official_scrobble_endpoints(fake: FakeWatchlo, monkeypatch: pytest.MonkeyPatch) -> None:
    from providers.scrobble.watchlo import sink as ws

    archived: list[dict[str, Any]] = []
    completed: list[dict[str, Any]] = []
    monkeypatch.setattr(ws, "record_watch", lambda *a, **k: archived.append(k))
    monkeypatch.setattr(ws, "record_scrobble_event", lambda *a, **k: completed.append(k))
    cfg = {"watchlo": {"api_token": "wlo_test", "auth_error": ""},
           "scrobble": {"trakt": {"watched_at": 90}, "watch": {"route_provider": "plex"}}}
    scrobble = ws.WatchloSink(lambda: cfg)

    res = scrobble.send(_scrobble_event(action="start", progress=12.5, position_ms=1_000_000, duration_ms=8_000_000))
    assert res == {"ok": True, "action": "start"}
    call = fake.calls[-1]
    assert call["method"] == "POST" and call["url"].endswith("/scrobble/start")
    assert call["json"] == {
        "item": {"mediaType": "movie", "tmdbId": 550},
        "watchService": "plex",
        "positionMs": 1_000_000,
        "durationMs": 8_000_000,
    }

    fake.calls.clear()
    res = scrobble.send(_scrobble_event(action="pause", progress=45.25, ids={"tmdb": "550"}, session_key="pause"))
    assert res == {"ok": True, "action": "pause"}
    call = fake.calls[-1]
    assert call["url"].endswith("/scrobble/pause")
    assert call["json"] == {
        "item": {"mediaType": "movie", "tmdbId": 550},
        "watchService": "plex",
        "progress": 45.25,
    }

    fake.calls.clear()
    res = scrobble.send(_scrobble_event(action="start", progress=0.0, position_ms=0, duration_ms=8_000_000, ids={"tmdb": "550"}, session_key="zero"))
    assert res == {"ok": True, "action": "start"}
    assert fake.calls[-1]["json"] == {
        "item": {"mediaType": "movie", "tmdbId": 550},
        "watchService": "plex",
        "progress": 0.0,
    }

    fake.calls.clear()
    episode = _scrobble_event(
        media_type="episode",
        ids={"tmdb_show": "1399", "tmdb": "101850"},
        season=1,
        number=1,
        progress=20.0,
        session_key="episode",
    )
    assert scrobble.send(episode)["action"] == "start"
    assert fake.calls[-1]["json"]["item"] == {
        "mediaType": "episode",
        "ids": {"tmdb": 101850},
        "show": {"ids": {"tmdb": 1399}},
        "season": 1,
        "episode": 1,
    }

    fake.calls.clear()
    res = scrobble.send(_scrobble_event(action="stop", progress=95.0, ids={"tmdb": "550"}, session_key="done"))
    assert res == {"ok": True, "action": "stop", "completed": True}
    assert fake.calls[-1]["url"].endswith("/scrobble/stop")
    assert completed and completed[-1]["target"] == "watchlo" and completed[-1]["progress"] == 95.0

    fake.calls.clear()
    res = scrobble.send(_scrobble_event(action="stop", progress=85.0, ids={"tmdb": "550"}, session_key="held"))
    assert res == {"ok": True, "action": "pause"}
    assert fake.calls[-1]["url"].endswith("/scrobble/pause")
    assert len(completed) == 1

    fake.calls.clear()
    res = scrobble.send(_scrobble_event(action="stop", progress=50.0, ids={"tmdb": "550"}, session_key="early"))
    assert res["ok"] is True and res["completed"] is False and res["action"] == "stop"
    assert fake.calls[-1]["url"].endswith("/scrobble/stop")
    assert len(completed) == 1


def test_watchlo_sink_sends_dev_episode_ids_example(fake: FakeWatchlo, monkeypatch: pytest.MonkeyPatch) -> None:
    from providers.scrobble.watchlo import sink as ws

    monkeypatch.setattr(ws, "record_watch", lambda *a, **k: None)
    cfg = {"watchlo": {"api_token": "wlo_test", "auth_error": ""},
           "scrobble": {"trakt": {"watched_at": 90}, "watch": {"route_provider": "plex"}}}
    scrobble = ws.WatchloSink(lambda: cfg)
    ev = _scrobble_event(
        media_type="episode",
        ids={"tmdb": "1146416", "tvdb": "361955", "imdb": "tt0975812", "tmdb_show": "37854"},
        season=2,
        number=1,
        progress=20.0,
    )
    assert scrobble.send(ev)["ok"]
    assert fake.calls[-1]["json"] == {
        "item": {
            "mediaType": "episode",
            "ids": {"tmdb": 1146416, "tvdb": 361955, "imdb": "tt0975812"},
            "show": {"ids": {"tmdb": 37854}},
            "season": 2,
            "episode": 1,
        },
        "watchService": "plex",
        "progress": 20.0,
    }


def test_watchlo_sink_sends_kodi_style_episode_ids(fake: FakeWatchlo, monkeypatch: pytest.MonkeyPatch) -> None:
    from providers.scrobble.watchlo import sink as ws

    monkeypatch.setattr(ws, "record_watch", lambda *a, **k: None)
    cfg = {"watchlo": {"api_token": "wlo_test", "auth_error": ""},
           "scrobble": {"trakt": {"watched_at": 90}, "watch": {"route_provider": "kodi"}}}
    scrobble = ws.WatchloSink(lambda: cfg)
    ev = _scrobble_event(
        media_type="episode",
        ids={"tmdb_episode": "5978363", "tvdb_episode": "8000", "imdb_episode": "tt1234567",
             "tmdb_show": "95396", "tvdb_show": "371980"},
        season=1,
        number=1,
    )
    assert scrobble.send(ev)["ok"]
    item = fake.calls[-1]["json"]["item"]
    assert item == {
        "mediaType": "episode",
        "ids": {"tmdb": 5978363, "tvdb": 8000, "imdb": "tt1234567"},
        "show": {"ids": {"tmdb": 95396}},
        "season": 1,
        "episode": 1,
    }


def test_watchlo_sink_sends_tvdb_imdb_episode_ids_without_show_or_numbers(fake: FakeWatchlo, monkeypatch: pytest.MonkeyPatch) -> None:
    from providers.scrobble.watchlo import sink as ws

    monkeypatch.setattr(ws, "record_watch", lambda *a, **k: None)
    cfg = {"watchlo": {"api_token": "wlo_test", "auth_error": ""},
           "scrobble": {"trakt": {"watched_at": 90}, "watch": {"route_provider": "plex"}}}
    scrobble = ws.WatchloSink(lambda: cfg)
    ev = _scrobble_event(media_type="episode", ids={"tvdb": "361955", "imdb": "tt0975812"}, season=None, number=None)
    assert scrobble.send(ev)["ok"]
    assert fake.calls[-1]["json"]["item"] == {
        "mediaType": "episode",
        "ids": {"tvdb": 361955, "imdb": "tt0975812"},
    }


def test_watchlo_sink_keeps_compact_ref_when_episode_has_no_own_ids(fake: FakeWatchlo, monkeypatch: pytest.MonkeyPatch) -> None:
    from providers.scrobble.watchlo import sink as ws

    monkeypatch.setattr(ws, "record_watch", lambda *a, **k: None)
    cfg = {"watchlo": {"api_token": "wlo_test", "auth_error": ""},
           "scrobble": {"trakt": {"watched_at": 90}, "watch": {"route_provider": "plex"}}}
    scrobble = ws.WatchloSink(lambda: cfg)
    ev = _scrobble_event(media_type="episode", ids={"tmdb_show": "1399"}, season=1, number=1)
    assert scrobble.send(ev)["ok"]
    assert fake.calls[-1]["json"]["item"] == {
        "mediaType": "episode",
        "showTmdbId": 1399,
        "seasonNumber": 1,
        "episodeNumber": 1,
    }


def test_watchlo_media_ref_sends_episode_ids_from_sync_item() -> None:
    from providers.sync.watchlo._common import media_ref

    assert media_ref({
        "type": "episode",
        "ids": {"tmdb": "1146416", "tvdb": "361955", "imdb": "tt0975812"},
        "show_ids": {"tmdb": "37854"},
        "season": 2,
        "episode": 1,
    }) == {
        "mediaType": "episode",
        "ids": {"tmdb": 1146416, "tvdb": 361955, "imdb": "tt0975812"},
        "show": {"ids": {"tmdb": 37854}},
        "season": 2,
        "episode": 1,
    }


@pytest.mark.parametrize("source,expected", [
    ("plex", "plex"),
    ("jellyfin", "jellyfin"),
    ("emby", "emby"),
    ("kodi", "kodi"),
    ("stremio", "stremio"),
    ("silo", "silo"),
    ("scrob", "other"),
    ("tofa", "other"),
    ("watcher", "other"),
    ("", "other"),
])
def test_watchlo_sink_maps_source_to_supported_watch_service(fake: FakeWatchlo, monkeypatch: pytest.MonkeyPatch, source, expected) -> None:
    from providers.scrobble.watchlo import sink as ws

    monkeypatch.setattr(ws, "record_watch", lambda *a, **k: None)
    cfg = {"watchlo": {"api_token": "wlo_test", "auth_error": ""},
           "scrobble": {"trakt": {"watched_at": 90}, "watch": {"route_provider": source}}}
    scrobble = ws.WatchloSink(lambda: cfg)
    assert scrobble.send(_scrobble_event(action="start", progress=10.0))["ok"]
    assert fake.calls[-1]["json"]["watchService"] == expected


def test_watchlo_sink_uses_event_source_provider_when_route_has_none(fake: FakeWatchlo, monkeypatch: pytest.MonkeyPatch) -> None:
    from providers.scrobble.watchlo import sink as ws

    monkeypatch.setattr(ws, "record_watch", lambda *a, **k: None)
    cfg = {"watchlo": {"api_token": "wlo_test", "auth_error": ""},
           "scrobble": {"trakt": {"watched_at": 90}}}
    scrobble = ws.WatchloSink(lambda: cfg)
    assert scrobble.send(_scrobble_event(action="start", progress=10.0, raw={"_cw_source_provider": "jellyfin"}))["ok"]
    assert fake.calls[-1]["json"]["watchService"] == "jellyfin"


def test_watchlo_sink_handles_duplicates_rewatch_window_and_errors(fake: FakeWatchlo, monkeypatch: pytest.MonkeyPatch) -> None:
    from providers.scrobble.watchlo import sink as ws

    completed: list[dict[str, Any]] = []
    archived: list[dict[str, Any]] = []
    monkeypatch.setattr(ws, "record_watch", lambda *a, **k: archived.append(k))
    monkeypatch.setattr(ws, "record_scrobble_event", lambda *a, **k: completed.append(k))
    monkeypatch.setattr(ws, "recent_play", lambda *a, **k: False)
    cfg = {"watchlo": {"api_token": "wlo_test", "auth_error": ""}, "scrobble": {"trakt": {"watched_at": 90}}}
    scrobble = ws.WatchloSink(lambda: cfg)

    assert scrobble.send(_scrobble_event(), {"watchlo": {}})["reason"] == "not_configured"

    fake.scrobble_replies["stop"] = {"status": "duplicate"}
    res = scrobble.send(_scrobble_event(action="stop", progress=95.0, ids={"tmdb": "550"}, session_key="dup"))
    assert res["ok"] is True and res["reason"] == "duplicate" and res["completed"] is False
    assert completed == []
    calls = len(fake.calls)
    assert scrobble.send(_scrobble_event(action="stop", progress=96.0, ids={"tmdb": "550"}, session_key="dup"))["reason"] == "session_completed"
    assert len(fake.calls) == calls

    fake.scrobble_replies.pop("stop", None)
    monkeypatch.setattr(ws, "recent_play", lambda *a, **k: True)
    calls = len(fake.calls)
    res = scrobble.send(_scrobble_event(action="stop", progress=95.0, ids={"tmdb": "550"}, session_key="rewatch"))
    assert res["ok"] is True and res["reason"] == "rewatch_window"
    assert len(fake.calls) == calls
    assert archived[-1]["reason"] == "rewatch_window"

    monkeypatch.setattr(ws, "recent_play", lambda *a, **k: False)
    fake.scrobble_replies["start"] = _Resp(503, {"error": "unavailable"})
    res = scrobble.send(_scrobble_event(action="start", progress=10.0, ids={"tmdb": "550"}, session_key="err"))
    assert res["ok"] is False and res["retryable"] is True
    assert res["error"] == "watchlo_request_failed"
