# providers/scrobble/watchlo/sink.py
# CrossWatch - Watchlo live scrobble sink
# Copyright (c) 2025-2026 CrossWatch / Cenodude (https://github.com/cenodude/CrossWatch)
from __future__ import annotations

import json
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from typing import Any

import requests

from cw_platform.config_base import load_config
from cw_platform.event_archive import record_watch
from cw_platform.provider_instances import normalize_instance_id
from providers.auth import _auth_WATCHLO as auth
from providers.scrobble._auto_remove_watchlist import remove_across_providers_by_ids
from providers.scrobble._episode_ids import episode_ids
from providers.scrobble._play_window import note_play, recent_play
from providers.scrobble._watched_gate import resolve_stop_action, scrobble_watch_policy
from providers.scrobble.routes import REWATCH_WINDOW_HOURS, progress_step
from providers.scrobble.scrobble import ScrobbleEvent, mask_account
from providers.sync._mod_WATCHLO import WATCHLOModule
from providers.sync.watchlo._common import (
    API_BASE,
    WatchloSyncError,
    _error_detail,
    _retry_after,
    _send,
    as_int,
    error_reason,
    media_ref,
    response_json,
)
from services.activity import record_scrobble_event

try:
    from _logging import log as BASE_LOG
except Exception:
    BASE_LOG = None

DEFAULT_WATCHED_AT = 90.0
STOP_SCROBBLE = {"marks_watched_percent": 80, "comparison": "gte", "recommended_percent": 90}
SCROBBLE_URL = f"{API_BASE}/scrobble"
SESSION_TTL_S = 21600
MAX_SESSIONS = 512
MAX_DURATION_MS = 86_400_000
WATCHLO_WATCH_SERVICES = frozenset({
    "netflix", "apple-tv", "apple-store", "itvx", "prime-video", "disney-plus",
    "bbc-iplayer", "channel-4", "channel-5", "now", "sky", "paramount-plus",
    "hbo-max", "hulu", "peacock", "crunchyroll", "mubi", "shudder", "tubi",
    "youtube", "plex", "jellyfin", "emby", "silo", "infuse", "stremio", "kodi",
    "vlc", "senplayer", "vidhub", "cinema", "disc", "tv", "other",
})


def _cfg() -> dict[str, Any]:
    try:
        return load_config() or {}
    except Exception:
        return {}


def _is_debug() -> bool:
    try:
        return bool((_cfg().get("runtime") or {}).get("debug"))
    except Exception:
        return False


def _log(msg: str, lvl: str = "INFO") -> None:
    level = str(lvl or "INFO").upper()
    if level == "DEBUG" and not _is_debug():
        return
    if BASE_LOG is not None:
        try:
            BASE_LOG(msg, level=level, module="WATCHLO-SINK")
            return
        except Exception:
            pass
    print(f"[WATCHLO-SINK:{level}] {msg}")


def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number else None


def _setting(cfg: Mapping[str, Any], key: str, default: float, *, watch: bool = False) -> float:
    sc = cfg.get("scrobble") or {}
    value = (sc.get("watch" if watch else "trakt") or {}).get(key, default)
    parsed = _number(value)
    return parsed if parsed is not None else default


def _watched_at(cfg: Mapping[str, Any]) -> float:
    try:
        sc = cfg.get("scrobble") if isinstance(cfg, Mapping) else {}
        value = ((sc or {}).get("watchlo") or {}).get("watched_at")
        if value is None:
            value = ((sc or {}).get("trakt") or {}).get("watched_at", DEFAULT_WATCHED_AT)
        return max(0.0, min(100.0, float(value)))
    except Exception:
        return DEFAULT_WATCHED_AT


def _media_name(event: ScrobbleEvent) -> str:
    title = event.title or "?"
    if event.media_type == "episode":
        return f"{title} S{int(event.season or 0):02d}E{int(event.number or 0):02d}"
    return f"{title} ({event.year})" if event.year else title


def _route_source(cfg: Mapping[str, Any]) -> tuple[str, str]:
    watch = ((cfg.get("scrobble") or {}).get("watch") or {}) if isinstance(cfg, Mapping) else {}
    source = str(watch.get("route_provider") or "watcher").strip().lower() or "watcher"
    source_instance = str(watch.get("route_provider_instance") or "default").strip() or "default"
    return source, source_instance


def _watch_service(cfg: Mapping[str, Any], event: ScrobbleEvent) -> str:
    watch = ((cfg.get("scrobble") or {}).get("watch") or {}) if isinstance(cfg, Mapping) else {}
    raw = event.raw if isinstance(event.raw, Mapping) else {}
    for candidate in (watch.get("route_provider"), raw.get("_cw_source_provider"), raw.get("provider"), raw.get("source")):
        value = str(candidate or "").strip().lower()
        if value in WATCHLO_WATCH_SERVICES:
            return value
    return "other"


def _find_int(raw: Any, keys: set[str], *, positive: bool = False) -> int | None:
    if isinstance(raw, Mapping):
        for key, value in raw.items():
            if str(key or "").strip().lower() in keys:
                number = as_int(value)
                if number is not None and number >= (1 if positive else 0):
                    return number
        for value in raw.values():
            found = _find_int(value, keys, positive=positive)
            if found is not None:
                return found
    elif isinstance(raw, list):
        for value in raw:
            found = _find_int(value, keys, positive=positive)
            if found is not None:
                return found
    return None


def _duration_ms(event: ScrobbleEvent) -> int | None:
    candidates = [
        as_int(event.duration_ms),
        _find_int(event.raw, {"duration_ms", "durationms", "runtime_ms", "totaltime"}, positive=True),
    ]
    for value in candidates:
        if value is not None and 0 < value <= MAX_DURATION_MS:
            return int(value)
    raw_duration = _find_int(event.raw, {"duration", "runtime"}, positive=True)
    if raw_duration is not None and 0 < raw_duration < 10_000:
        return int(raw_duration * 1000)
    if raw_duration is not None and 0 < raw_duration <= MAX_DURATION_MS:
        return int(raw_duration)
    return None


def _position_ms(event: ScrobbleEvent, progress: float, duration: int | None) -> int | None:
    candidates = [
        as_int(event.position_ms),
        _find_int(event.raw, {"viewoffset", "view_offset", "position", "position_ms", "positionms", "timeoffset"}),
    ]
    for value in candidates:
        if value is not None and value >= 0:
            position = int(value)
            if duration and duration > 0 and position > duration and position <= duration * 1000:
                position = int(position / 1000)
            return position
    if duration and duration > 0:
        return int(round((max(0.0, min(100.0, progress)) / 100.0) * duration))
    return None


def _timing(event: ScrobbleEvent, progress: float) -> dict[str, Any]:
    duration = _duration_ms(event)
    position = _position_ms(event, progress, duration)
    if duration and duration > 0 and position is not None and 0 < position < duration:
        return {"positionMs": int(position), "durationMs": int(duration)}
    return {"progress": round(max(0.0, min(100.0, progress)), 3)}


def _raw_ids(raw: Mapping[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    for key, value in (raw or {}).items():
        if value is None or isinstance(value, (Mapping, list, tuple, set, bool)):
            continue
        text = str(value).strip()
        if text:
            out[str(key).strip().lower()] = text
    return out


def _show_ids(ids: Mapping[str, str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for key, value in ids.items():
        if key.endswith("_show"):
            source = key[:-5]
        elif key.startswith("show_"):
            source = key[5:]
        else:
            continue
        if source in ("tmdb", "imdb", "tvdb", "trakt", "watchlo"):
            out[source] = value
    return out


def _movie_ids(ids: Mapping[str, str]) -> dict[str, str]:
    return {key: ids[key] for key in ("tmdb", "imdb", "trakt", "watchlo") if ids.get(key)}


def _event_item(event: ScrobbleEvent) -> dict[str, Any] | None:
    media_type = "episode" if str(event.media_type or "").lower() == "episode" else "movie"
    raw = _raw_ids(event.ids or {})
    if media_type == "movie":
        own = _movie_ids(raw)
        if not own:
            return None
        return {"type": "movie", "ids": own, "title": event.title, "year": event.year}
    show_ids = _show_ids(raw)
    own = episode_ids(raw, show_ids)
    season = as_int(event.season)
    number = as_int(event.number)
    has_coords = season is not None and number is not None and season >= 0 and number >= 1
    if (season is not None and season < 0) or (number is not None and number < 1):
        return None
    if not own and (not show_ids or not has_coords):
        return None
    item: dict[str, Any] = {"type": "episode", "show_ids": show_ids}
    if has_coords:
        item.update(season=season, episode=number)
    if own:
        item["ids"] = own
    if event.title:
        item["series_title"] = event.title
        item["title"] = event.title
    if event.year:
        item["year"] = event.year
    return item


def _event_tokens(event: ScrobbleEvent) -> set[str]:
    raw = _raw_ids(event.ids or {})
    if str(event.media_type or "").lower() == "episode":
        show_ids = _show_ids(raw)
        own = episode_ids(raw, show_ids)
        season, number = as_int(event.season), as_int(event.number)
        suffix = f":s{season}e{number}" if season is not None and number is not None else ""
        return (
            {f"show:{key}:{value}{suffix}" for key, value in show_ids.items() if value}
            | {f"episode:{key}:{value}{suffix}" for key, value in own.items() if value}
        )
    own = _movie_ids(raw)
    return {f"movie:{key}:{value}" for key, value in own.items() if value}


class WatchloSink:
    name = "watchlo"

    def __init__(self, cfg_provider: Callable[[], dict[str, Any]] | None = None, instance_id: Any = None) -> None:
        self._cfg_provider = cfg_provider or load_config
        self.instance_id = normalize_instance_id(instance_id)
        self._lock = threading.RLock()
        self._sessions: OrderedDict[str, dict[str, Any]] = OrderedDict()

    def _config(self, cfg: Mapping[str, Any] | None = None) -> dict[str, Any]:
        if isinstance(cfg, Mapping):
            return dict(cfg)
        try:
            current = self._cfg_provider()
            if isinstance(current, Mapping):
                return dict(current)
        except Exception:
            pass
        return _cfg()

    def _adapter(self, config: Mapping[str, Any]) -> Any:
        return WATCHLOModule(config, self.instance_id)

    def _session(self, key: str, scope: str, tokens: set[str], now: float) -> dict[str, Any]:
        for stale in [name for name, state in self._sessions.items() if now - float(state.get("seen") or 0) > SESSION_TTL_S]:
            self._sessions.pop(stale, None)
        existing = next(
            (name for name, state in self._sessions.items()
             if state.get("scope") == scope and state.get("tokens", set()) & tokens),
            key,
        )
        state = self._sessions.get(existing)
        if state is None:
            state = {"seen": now, "tokens": set()}
            self._sessions[existing] = state
        state["seen"] = now
        state["scope"] = scope
        state["tokens"] = set(state.get("tokens") or set()) | set(tokens)
        self._sessions.move_to_end(existing)
        while len(self._sessions) > MAX_SESSIONS:
            self._sessions.popitem(last=False)
        return state

    def _archive(
        self,
        event: ScrobbleEvent,
        cfg: Mapping[str, Any],
        action: str,
        progress: float,
        status: str,
        reason: str = "",
        reason_text: str | None = None,
    ) -> None:
        if event.action not in ("start", "stop") or (status == "ok" and action not in ("start", "stop")):
            return
        source, source_instance = _route_source(cfg)
        try:
            record_watch(
                event,
                action=action,
                source_provider=source,
                source_instance=source_instance,
                destination_provider="watchlo",
                destination_instance=self.instance_id,
                progress=progress,
                status=status,
                reason=reason,
                reason_text=reason_text,
            )
        except Exception:
            pass

    def _auto_remove(self, event: ScrobbleEvent, cfg: Mapping[str, Any]) -> None:
        sc = cfg.get("scrobble") or {}
        options = ((sc.get("watch") or {}).get("route_options") or {})
        mode = str(options.get("auto_remove_watchlist") or "inherit").strip().lower()
        types = sc.get("delete_plex_types") or []
        if isinstance(types, str):
            types = [types]
        if mode == "off" or (mode != "on" and not sc.get("delete_plex")):
            return
        if event.media_type not in {str(t).rstrip("s").lower() for t in types}:
            return
        try:
            remove_across_providers_by_ids(event.ids, event.media_type, scope=f"watchlo:{self.instance_id}")
        except Exception:
            pass

    def _handled(
        self,
        event: ScrobbleEvent,
        cfg: Mapping[str, Any],
        state: dict[str, Any],
        action: str,
        progress: float,
        answer: Mapping[str, Any],
        source: str,
        source_instance: str,
        now: float,
    ) -> dict[str, Any]:
        status = str(answer.get("status") or "").strip().lower()
        name = _media_name(event)
        user = mask_account(event.account)
        if action == "stop":
            if status == "stopped":
                state.update(action="stop", progress=progress, sent_at=now)
                _log(f"WATCHLO: stop below watched threshold, kept as resume point media={name!r}", "INFO")
                return {"ok": True, "action": "stop", "completed": False}
            if status == "duplicate":
                state.update(action="stop", progress=progress, sent_at=now, completed=True)
                self._archive(event, cfg, "stop", progress, "skipped", "duplicate")
                _log(f"WATCHLO: play already in history media={name!r}", "INFO")
                return {"ok": True, "log_status": "skipped", "reason": "duplicate", "skipped": True, "retryable": False, "completed": False}
            if status == "scrobbled":
                state.update(action="stop", progress=progress, sent_at=now, completed=True)
                note_play(self.name, self.instance_id, state.get("tokens") or set())
                self._archive(event, cfg, "stop", progress, "ok")
                try:
                    record_scrobble_event(
                        event,
                        source=source,
                        source_instance=source_instance,
                        target="watchlo",
                        target_instance=self.instance_id,
                        progress=progress,
                    )
                except Exception:
                    pass
                self._auto_remove(event, cfg)
                _log(f"WATCHLO: scrobble stop user='{user}' p={progress:.1f}% media={name!r}", "INFO")
                return {"ok": True, "action": "stop", "completed": True}
            self._archive(event, cfg, "stop", progress, "fail", "watchlo_invalid_response")
            _log(f"WATCHLO: unexpected stop response status={status or '-'} media={name!r}", "WARN")
            return {"ok": False, "error": "watchlo_invalid_response", "retryable": False}

        expected = "playing" if action == "start" else "paused"
        if status and status not in {expected, "playing", "paused"}:
            self._archive(event, cfg, action, progress, "fail", "watchlo_invalid_response")
            _log(f"WATCHLO: unexpected {action} response status={status} media={name!r}", "WARN")
            return {"ok": False, "error": "watchlo_invalid_response", "retryable": False}
        state.update(action=action, progress=progress, sent_at=now)
        if action == "start":
            self._archive(event, cfg, "start", progress, "ok")
        _log(f"WATCHLO: scrobble {action} user='{user}' p={progress:.1f}% media={name!r}", "DEBUG" if action == "pause" else "INFO")
        return {"ok": True, "action": action}

    def send(self, event: ScrobbleEvent, cfg: Mapping[str, Any] | None = None) -> dict[str, Any]:
        config = self._config(cfg)
        block = auth.provider_block(config, self.instance_id)
        if not auth.is_configured(block):
            return {"ok": True, "log_status": "skipped", "reason": "not_configured", "skipped": True, "retryable": False}
        action = str(getattr(event, "action", "") or "").strip().lower()
        if action not in ("start", "pause", "stop"):
            return {"ok": False, "error": "invalid_action", "retryable": False}
        progress = _number(getattr(event, "progress", None))
        if progress is None or not 0 <= progress <= 100:
            return {"ok": False, "error": "invalid_progress", "retryable": False}
        item = _event_item(event)
        ref = media_ref(item) if item is not None else None
        if ref is None:
            self._archive(event, config, action, progress, "skipped", "missing_external_ids")
            return {"ok": True, "log_status": "skipped", "reason": "missing_external_ids", "skipped": True, "retryable": False}

        source, source_instance = _route_source(config)
        state_key = json.dumps(
            [self.instance_id, source, source_instance, str(event.server_uuid or ""), str(event.account or ""), str(event.session_key or ""), ref],
            sort_keys=True,
        )
        scope = json.dumps(
            [self.instance_id, source, source_instance, str(event.server_uuid or ""), str(event.account or ""), str(event.session_key or "")],
            sort_keys=True,
        )
        tokens = _event_tokens(event)
        policy = scrobble_watch_policy(self.name)
        threshold = max(float(policy["minimum"] or 0.0), _watched_at(config))
        seek = bool((event.raw or {}).get("_cw_seek"))
        keep_stop = seek or bool((event.raw or {}).get("_cw_preserve_stop"))
        name = _media_name(event)
        with self._lock:
            now = time.time()
            state = self._session(state_key, scope, tokens, now)
            if action == "start" and progress <= 2 and state.get("completed"):
                state.clear()
                state.update(seen=now, scope=scope, tokens=set(tokens))
            if state.get("completed"):
                return {"ok": True, "log_status": "skipped", "reason": "session_completed", "skipped": True, "retryable": False}

            request_action = action
            send_progress = progress
            if action == "stop":
                request_action = resolve_stop_action(progress, threshold, policy["provider_min"])
                previous = _number(state.get("progress"))
                if (
                    not keep_stop
                    and progress >= 98
                    and previous is not None
                    and previous < _setting(config, "stop_pause_threshold", 85)
                    and progress - previous >= 30
                ):
                    request_action = "pause"
                    send_progress = max(0.0, min(100.0, previous))
                if request_action == "stop" and progress >= threshold and recent_play(self.name, self.instance_id, state.get("tokens") or set()):
                    state["completed"] = True
                    self._archive(event, config, "stop", progress, "skipped", "rewatch_window")
                    _log(f"WATCHLO: play skipped, another one within {REWATCH_WINDOW_HOURS}h media={name!r}", "INFO")
                    return {
                        "ok": True,
                        "log_status": "skipped",
                        "reason": "rewatch_window",
                        "skipped": True,
                        "retryable": False,
                        "rewatch_window_hours": REWATCH_WINDOW_HOURS,
                    }

            if request_action == "start":
                if send_progress >= _setting(config, "suppress_start_at", 99, watch=True):
                    return {"ok": True, "log_status": "skipped", "reason": "start_suppressed", "skipped": True, "retryable": False}
                step = progress_step(_setting(config, "progress_step", 25))
                previous = _number(state.get("progress"))
                if (
                    state.get("action") == "start"
                    and not seek
                    and previous is not None
                    and abs(send_progress - previous) < step
                    and now - float(state.get("sent_at") or 0) < 3600
                ):
                    return {
                        "ok": True,
                        "log_status": "skipped",
                        "reason": "progress_step",
                        "skipped": True,
                        "retryable": False,
                        "previous_progress": previous,
                        "progress_step": step,
                    }

            if (
                request_action == "pause"
                and state.get("action") == "pause"
                and state.get("progress") == send_progress
                and now - float(state.get("sent_at") or 0) < _setting(config, "pause_debounce_seconds", 5, watch=True)
            ):
                return {"ok": True, "log_status": "skipped", "reason": "debounced", "skipped": True, "retryable": False}

            body: dict[str, Any] = {"item": ref, "watchService": _watch_service(config, event), **_timing(event, send_progress)}
            url = f"{SCROBBLE_URL}/{request_action}"
            adapter = self._adapter(config)
            _log(f"intent action={request_action} media={json.dumps(ref, sort_keys=True)} p={send_progress:.1f}", "DEBUG")
            try:
                response = _send(adapter, "POST", url, json=body)
            except WatchloSyncError as exc:
                retryable = exc.status_code == 0 or exc.status_code in (408, 429) or exc.status_code >= 500
                self._archive(event, config, request_action, send_progress, "fail", exc.reason)
                _log(f"WATCHLO: {request_action} failed reason={exc.reason} media={name!r}", "WARN")
                return {"ok": False, "error": exc.reason, "retryable": retryable, "retry_after": exc.retry_after}
            except requests.RequestException as exc:
                self._archive(event, config, request_action, send_progress, "fail", "request_failed")
                _log(f"WATCHLO: {request_action} failed error={type(exc).__name__} media={name!r}", "WARN")
                return {"ok": False, "error": "request_failed", "retryable": True}

            status_code = int(getattr(response, "status_code", 0) or 0)
            answer = response_json(response)
            if not 200 <= status_code < 300:
                reason = error_reason(response, answer)
                detail, _ = _error_detail(answer)
                retryable = status_code in (408, 429) or status_code >= 500
                self._archive(event, config, request_action, send_progress, "fail", reason, detail or None)
                _log(
                    f"WATCHLO: {request_action} failed status={status_code} reason={reason}"
                    f"{f' detail={detail}' if detail else ''} media={name!r}",
                    "WARN",
                )
                return {
                    "ok": False,
                    "error": reason,
                    "retryable": retryable,
                    "retry_after": _retry_after(response),
                    "detail": detail or None,
                }
            return self._handled(
                event,
                config,
                state,
                request_action,
                send_progress,
                answer if isinstance(answer, Mapping) else {},
                source,
                source_instance,
                now,
            )


__all__ = ["WatchloSink", "STOP_SCROBBLE", "SCROBBLE_URL"]
