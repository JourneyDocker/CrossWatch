# tests/test_mdblist_pause_watched_clamp.py
# CrossWatch - MDBList pause and watched-threshold route option tests
# Copyright (c) 2025-2026 CrossWatch / Cenodude (https://github.com/cenodude/CrossWatch)
from __future__ import annotations

from dataclasses import replace
from importlib import import_module
from typing import Any

import pytest

from providers.scrobble.scrobble import Dispatcher, ScrobbleEvent


def event(**changes):
    return replace(
        ScrobbleEvent(
            "pause",
            "movie",
            {"tmdb": "123"},
            "Test movie",
            2020,
            None,
            None,
            85,
            "test-user",
            "test-server",
            "test-session",
            {},
        ),
        **changes,
    )


@pytest.fixture()
def mdblist(monkeypatch):
    module = import_module("providers.scrobble.mdblist.sink")
    sink = module.MDBListSink()
    calls: list[tuple[str, dict]] = []

    monkeypatch.setattr(sink, "_note_watch", lambda *a, **kw: None)
    monkeypatch.setattr(module, "record_scrobble_event", lambda *a, **kw: None)
    monkeypatch.setattr(module, "_auto_remove_across", lambda *a, **kw: None)

    def send_http(path, body, *args):
        calls.append((path, dict(body)))
        return {"ok": True, "status": 201, "resp": {"action": path.rsplit("/", 1)[-1]}}

    monkeypatch.setattr(sink, "_send_http", send_http)

    cfg = {
        "mdblist": {"api_key": "test-key"},
        "scrobble": {"trakt": {"watched_at": 90}, "watch": {"pause_debounce_seconds": 1}},
    }
    return sink, cfg, calls


@pytest.mark.parametrize("progress", [80, 85, 90, 99, 100])
def test_genuine_pause_keeps_its_progress_by_default(mdblist, progress):
    sink, cfg, calls = mdblist

    sink.send(event(progress=progress), cfg)

    assert calls and calls[-1][0] == "/scrobble/pause"
    assert calls[-1][1]["progress"] == float(int(progress))


@pytest.mark.parametrize("progress", [1, 45, 79])
def test_pause_below_80_keeps_its_progress(mdblist, progress):
    sink, cfg, calls = mdblist

    sink.send(event(progress=progress), cfg)

    assert calls and calls[-1][0] == "/scrobble/pause"
    assert calls[-1][1]["progress"] == float(int(progress))


def test_stop_held_below_watched_at_sends_pause_at_its_progress(mdblist):
    sink, cfg, calls = mdblist

    sink.send(event(action="stop", progress=85), cfg)

    assert calls and calls[-1][0] == "/scrobble/pause"
    assert calls[-1][1]["progress"] == 85.0


def test_stop_at_or_above_watched_at_still_sends_stop(mdblist):
    sink, cfg, calls = mdblist

    sink.send(event(action="stop", progress=95), cfg)

    assert calls and calls[-1][0] == "/scrobble/stop"
    assert calls[-1][1]["progress"] == 95.0


def test_pause_keeps_real_session_progress(mdblist):
    sink, cfg, calls = mdblist

    sink.send(event(progress=95), cfg)
    assert calls[-1][1]["progress"] == 95.0

    sink.send(event(action="stop", progress=96), cfg)

    assert calls[-1][0] == "/scrobble/stop"
    assert calls[-1][1]["progress"] == 96.0


def _mdblist_cfg(**options) -> dict[str, Any]:
    return {
        "mdblist": {"api_key": "test-key"},
        "scrobble": {
            "trakt": {"watched_at": 90},
            "watch": {"pause_debounce_seconds": 1, "route_options": options},
        },
    }


@pytest.mark.parametrize("progress", [80, 85, 89])
def test_force_option_clamps_genuine_pause_below_route_watched(mdblist, progress):
    sink, _cfg, calls = mdblist

    sink.send(event(action="pause", progress=progress), _mdblist_cfg(force_pause_below_threshold=True))

    assert calls and calls[-1][0] == "/scrobble/pause"
    assert calls[-1][1]["progress"] == 79.0


@pytest.mark.parametrize("progress", [90, 95])
def test_force_option_leaves_pauses_at_or_above_route_watched(mdblist, progress):
    sink, _cfg, calls = mdblist

    sink.send(event(action="pause", progress=progress), _mdblist_cfg(force_pause_below_threshold=True))

    assert calls and calls[-1][0] == "/scrobble/pause"
    assert calls[-1][1]["progress"] == float(int(progress))


def test_force_option_uses_route_watched_threshold(mdblist):
    sink, _cfg, calls = mdblist
    route = _mdblist_cfg(force_pause_below_threshold=True)
    route["scrobble"]["trakt"]["watched_at"] = 80
    route["scrobble"]["watch"]["route_options"]["scrobble"] = {"watched_at": 95}

    sink.send(event(action="stop", progress=90), route)

    assert calls and calls[-1][0] == "/scrobble/pause"
    assert calls[-1][1]["progress"] == 79.0


def test_force_option_falls_back_to_global_watched_threshold(mdblist):
    sink, _cfg, calls = mdblist
    route = _mdblist_cfg(force_pause_below_threshold=True)
    route["scrobble"]["trakt"]["watched_at"] = 95

    sink.send(event(action="stop", progress=90), route)

    assert calls and calls[-1][0] == "/scrobble/pause"
    assert calls[-1][1]["progress"] == 79.0


def test_force_option_respects_preserve_stop(mdblist):
    sink, _cfg, calls = mdblist

    sink.send(event(action="stop", progress=85, raw={"_cw_preserve_stop": True}),
              _mdblist_cfg(force_pause_below_threshold=True))

    assert calls and calls[-1][0] == "/scrobble/pause"
    assert calls[-1][1]["progress"] == 85.0


def test_skip_start_tracks_progress_so_final_stop_is_not_demoted(mdblist):
    sink, _cfg, calls = mdblist
    cfg = _mdblist_cfg(skip_start=True)

    sink.send(event(action="pause", progress=6), cfg)
    for progress in (25, 50, 75, 95):
        result = sink.send(event(action="start", progress=progress), cfg)
        assert result["reason"] == "start_skipped_by_option"
    seek = sink.send(event(action="start", progress=80, raw={"_cw_seek": True}), cfg)
    assert seek["reason"] == "start_skipped_by_option"

    assert not [path for path, _ in calls if path == "/scrobble/start"]
    sink.send(event(action="stop", progress=99), cfg)
    assert calls[-1][0] == "/scrobble/stop"
    assert calls[-1][1]["progress"] == 99.0


class _RecordingSink:
    def __init__(self) -> None:
        self.events: list[ScrobbleEvent] = []

    def send(self, event: ScrobbleEvent, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
        self.events.append(event)
        return {"ok": True}


class _SchedulerLikeSink(_RecordingSink):
    honors_route_options = False


def _route_cfg(**options) -> dict[str, Any]:
    return {
        "scrobble": {
            "trakt": {"watched_at": 90},
            "watch": {
                "route_sink": "mdblist",
                "route_options": options,
            },
        },
    }


def test_force_pause_below_option_sends_pause_at_79():
    sink = _RecordingSink()
    dispatcher = Dispatcher([sink], cfg_provider=lambda: _route_cfg(force_pause_below_threshold=True))

    assert dispatcher.dispatch(event(action="stop", progress=85))

    assert sink.events[-1].action == "pause"
    assert sink.events[-1].progress == 79.0


def test_force_pause_below_option_leaves_genuine_pauses_alone():
    sink = _RecordingSink()
    dispatcher = Dispatcher([sink], cfg_provider=lambda: _route_cfg(force_pause_below_threshold=True))

    assert dispatcher.dispatch(event(action="pause", progress=85))

    assert sink.events[-1].action == "pause"
    assert sink.events[-1].progress == 85.0


def test_force_pause_below_option_keeps_stops_at_the_threshold():
    sink = _RecordingSink()
    dispatcher = Dispatcher([sink], cfg_provider=lambda: _route_cfg(force_pause_below_threshold=True))

    assert dispatcher.dispatch(event(action="stop", progress=95))

    assert sink.events[-1].action == "stop"
    assert sink.events[-1].progress == 95.0


def test_force_pause_below_option_respects_preserve_stop():
    sink = _RecordingSink()
    dispatcher = Dispatcher([sink], cfg_provider=lambda: _route_cfg(force_pause_below_threshold=True))

    assert dispatcher.dispatch(event(action="stop", progress=85, raw={"_cw_preserve_stop": True}))

    assert sink.events[-1].action == "stop"
    assert sink.events[-1].progress == 85.0


def test_skip_start_option_drops_start_events_only():
    sink = _RecordingSink()
    dispatcher = Dispatcher([sink], cfg_provider=lambda: _route_cfg(skip_start=True))

    dispatcher.dispatch(event(action="start", progress=10))
    dispatcher.dispatch(event(action="start", progress=50, raw={"_cw_seek": True}))
    assert not sink.events

    assert dispatcher.dispatch(event(action="pause", progress=40))
    assert dispatcher.dispatch(event(action="stop", progress=95))
    assert [e.action for e in sink.events] == ["pause", "stop"]


def test_route_option_normalization_keeps_generic_keys_for_every_sink():
    from providers.scrobble.routes import normalize_route

    options = normalize_route(
        {"provider": "plex", "sink": "mdblist", "options": {"skip_start": True, "force_pause_below_threshold": True}},
        "R1",
    )["options"]
    assert options["skip_start"] is True
    assert options["force_pause_below_threshold"] is True


def test_route_options_do_not_affect_scheduler_style_sinks():
    route_sink, scheduler = _RecordingSink(), _SchedulerLikeSink()
    dispatcher = Dispatcher(
        [route_sink, scheduler],
        cfg_provider=lambda: _route_cfg(skip_start=True, force_pause_below_threshold=True),
    )

    assert dispatcher.dispatch(event(action="start", progress=10))
    assert dispatcher.dispatch(event(action="stop", progress=85))

    assert [e.action for e in route_sink.events] == ["pause"]
    assert route_sink.events[0].progress == 79.0
    assert [e.action for e in scheduler.events] == ["start", "stop"]
    assert scheduler.events[-1].progress == 85.0
