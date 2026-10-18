# tests/test_mdblist_pause_watched_clamp.py
# CrossWatch - MDBList pause/watch route option tests
# Copyright (c) 2025-2026 CrossWatch / Cenodude (https://github.com/cenodude/CrossWatch)
from __future__ import annotations

from dataclasses import replace
from importlib import import_module
from types import SimpleNamespace

import pytest

from providers.scrobble.scrobble import ScrobbleEvent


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
    completed: list[tuple] = []
    removed: list[tuple] = []

    monkeypatch.setattr(sink, "_note_watch", lambda *a, **kw: None)
    monkeypatch.setattr(module, "record_scrobble_event", lambda *a, **kw: completed.append((a, kw)))
    monkeypatch.setattr(module, "_auto_remove_across", lambda *a, **kw: removed.append((a, kw)))

    def send_http(path, body, *args):
        calls.append((path, dict(body)))
        return {"ok": True, "status": 201, "resp": {"action": path.rsplit("/", 1)[-1]}}

    monkeypatch.setattr(sink, "_send_http", send_http)

    cfg = {
        "mdblist": {"api_key": "test-key"},
        "scrobble": {"trakt": {"watched_at": 90}, "watch": {"pause_debounce_seconds": 1}},
    }
    return SimpleNamespace(sink=sink, cfg=cfg, calls=calls, completed=completed, removed=removed)


def with_pause_option(cfg, *, skip_start=False):
    watch = dict(cfg["scrobble"]["watch"])
    watch["route_options"] = {
        "only_pause_and_stop": skip_start,
        "force_pause_below_threshold": True,
    }
    return {**cfg, "scrobble": {**cfg["scrobble"], "watch": watch}}


@pytest.mark.parametrize("progress", [80, 85, 89])
def test_pause_without_option_keeps_progress(mdblist, progress):
    mdblist.sink.send(event(progress=progress), mdblist.cfg)

    assert mdblist.calls[-1][0] == "/scrobble/pause"
    assert mdblist.calls[-1][1]["progress"] == float(int(progress))


def test_stop_below_watched_at_without_option_sends_pause_at_real_progress(mdblist):
    mdblist.sink.send(event(action="stop", progress=85), mdblist.cfg)

    assert mdblist.calls[-1][0] == "/scrobble/pause"
    assert mdblist.calls[-1][1]["progress"] == 85.0


def test_stop_at_or_above_watched_at_sends_stop(mdblist):
    mdblist.sink.send(event(action="stop", progress=95), mdblist.cfg)

    assert mdblist.calls[-1][0] == "/scrobble/stop"
    assert mdblist.calls[-1][1]["progress"] == 95.0


@pytest.mark.parametrize("progress", [80, 85, 89])
def test_pause_option_clamps_stop_between_80_and_watched_at(mdblist, progress):
    cfg = with_pause_option(mdblist.cfg)

    mdblist.sink.send(event(action="stop", progress=progress), cfg)

    assert mdblist.calls[-1][0] == "/scrobble/pause"
    assert mdblist.calls[-1][1]["progress"] == 79.0


@pytest.mark.parametrize("progress", [90, 95, 100])
def test_pause_option_leaves_stop_at_or_above_watched_at(mdblist, progress):
    cfg = with_pause_option(mdblist.cfg)

    mdblist.sink.send(event(action="stop", progress=progress), cfg)

    assert mdblist.calls[-1][0] == "/scrobble/stop"
    assert mdblist.calls[-1][1]["progress"] == float(int(progress))


@pytest.mark.parametrize("progress", [80, 85, 89])
def test_pause_option_clamps_genuine_pause_between_80_and_watched_at(mdblist, progress):
    cfg = with_pause_option(mdblist.cfg)

    mdblist.sink.send(event(progress=progress), cfg)

    assert mdblist.calls[-1][0] == "/scrobble/pause"
    assert mdblist.calls[-1][1]["progress"] == 79.0


@pytest.mark.parametrize("progress", [1, 45, 79])
def test_pause_option_leaves_genuine_pause_below_80(mdblist, progress):
    cfg = with_pause_option(mdblist.cfg)

    mdblist.sink.send(event(progress=progress), cfg)

    assert mdblist.calls[-1][0] == "/scrobble/pause"
    assert mdblist.calls[-1][1]["progress"] == float(int(progress))


@pytest.mark.parametrize("progress", [90, 95])
def test_pause_option_leaves_genuine_pause_at_or_above_watched_at(mdblist, progress):
    cfg = with_pause_option(mdblist.cfg)

    mdblist.sink.send(event(progress=progress), cfg)

    assert mdblist.calls[-1][0] == "/scrobble/pause"
    assert mdblist.calls[-1][1]["progress"] == float(int(progress))


def test_pause_option_respects_preserve_stop(mdblist):
    cfg = with_pause_option(mdblist.cfg)

    mdblist.sink.send(event(action="stop", progress=85, raw={"_cw_preserve_stop": True}), cfg)

    assert mdblist.calls[-1][0] == "/scrobble/pause"
    assert mdblist.calls[-1][1]["progress"] == 85.0


def test_pause_option_respects_seek_stop(mdblist):
    cfg = with_pause_option(mdblist.cfg)

    mdblist.sink.send(event(action="stop", progress=85, raw={"_cw_seek": True}), cfg)

    assert mdblist.calls[-1][0] == "/scrobble/pause"
    assert mdblist.calls[-1][1]["progress"] == 85.0


def test_pause_option_keeps_real_session_progress(mdblist):
    cfg = with_pause_option(mdblist.cfg)

    mdblist.sink.send(event(progress=85), cfg)
    assert mdblist.calls[-1][1]["progress"] == 79.0

    mdblist.sink.send(event(action="stop", progress=96), cfg)

    assert mdblist.calls[-1][0] == "/scrobble/stop"
    assert mdblist.calls[-1][1]["progress"] == 96.0


def test_pause_option_does_not_complete_or_remove(mdblist):
    cfg = with_pause_option(mdblist.cfg)

    mdblist.sink.send(event(action="stop", progress=85), cfg)

    assert mdblist.calls[-1][0] == "/scrobble/pause"
    assert mdblist.calls[-1][1]["progress"] == 79.0
    assert not mdblist.completed
    assert not mdblist.removed


def test_pause_option_safeguard_path_keeps_progress_below_80(mdblist):
    """A suspicious jump to >=98 is demoted to the previous position; with the option
    on, that pause must still land below 80% or MDBList will mark it watched."""
    cfg = {**mdblist.cfg, "scrobble": {
        "trakt": {"watched_at": 100, "stop_pause_threshold": 85},
        "watch": {**mdblist.cfg["scrobble"]["watch"], "route_options": {
            "force_pause_below_threshold": True,
        }},
    }}

    mdblist.sink.send(event(action="start", progress=68), cfg)
    mdblist.sink.send(event(action="stop", progress=99), cfg)

    assert mdblist.calls[-1][0] == "/scrobble/pause"
    assert mdblist.calls[-1][1]["progress"] < 80


def test_skip_start_blocks_start_progress_and_seek(mdblist):
    cfg = {**mdblist.cfg, "scrobble": {**mdblist.cfg["scrobble"], "watch": {
        **mdblist.cfg["scrobble"]["watch"],
        "route_options": {"only_pause_and_stop": True},
    }}}

    for progress, raw in ((10, {}), (50, {"_cw_seek": True})):
        result = mdblist.sink.send(event(action="start", progress=progress, raw=raw), cfg)
        assert result["reason"] == "start_skipped_by_option"

    assert not mdblist.calls, "skip_start must not produce an HTTP request"


def test_skip_start_still_sends_pause_and_stop(mdblist):
    cfg = {**mdblist.cfg, "scrobble": {**mdblist.cfg["scrobble"], "watch": {
        **mdblist.cfg["scrobble"]["watch"],
        "route_options": {"only_pause_and_stop": True},
    }}}

    assert mdblist.sink.send(event(action="start", progress=5), cfg)["reason"] == "start_skipped_by_option"
    mdblist.sink.send(event(action="pause", progress=40), cfg)
    mdblist.sink.send(event(action="stop", progress=95), cfg)

    assert [path for path, _ in mdblist.calls] == ["/scrobble/pause", "/scrobble/stop"]
    assert [body["progress"] for _, body in mdblist.calls] == [40.0, 95.0]


def test_skip_start_tracks_progress_so_final_stop_is_not_demoted(mdblist):
    """Regression: skipped starts must still advance session progress, otherwise the
    suspicious-completion safeguard compares the final stop against a stale pause."""
    cfg = {**mdblist.cfg, "scrobble": {**mdblist.cfg["scrobble"], "watch": {
        **mdblist.cfg["scrobble"]["watch"],
        "route_options": {"only_pause_and_stop": True},
    }}}

    mdblist.sink.send(event(action="pause", progress=6), cfg)
    for progress in (6, 25, 50, 75, 95):
        assert mdblist.sink.send(event(action="start", progress=progress), cfg)["reason"] == "start_skipped_by_option"

    mdblist.sink.send(event(action="stop", progress=99), cfg)

    assert mdblist.calls[-1][0] == "/scrobble/stop"
    assert mdblist.calls[-1][1]["progress"] == 99.0


def test_skip_start_and_pause_option_combined(mdblist):
    cfg = with_pause_option(mdblist.cfg, skip_start=True)

    assert mdblist.sink.send(event(action="start", progress=5), cfg)["reason"] == "start_skipped_by_option"
    assert not mdblist.calls

    mdblist.sink.send(event(action="stop", progress=85), cfg)

    assert mdblist.calls[-1][0] == "/scrobble/pause"
    assert mdblist.calls[-1][1]["progress"] == 79.0


def test_route_options_keep_shared_sink_flags():
    from providers.scrobble.routes import normalize_route_options

    options = normalize_route_options({
        "only_pause_and_stop": True,
        "force_pause_below_threshold": True,
    })

    assert options["only_pause_and_stop"] is True
    assert options["force_pause_below_threshold"] is True
    assert normalize_route_options({"only_pause_and_stop": "true"})["only_pause_and_stop"] is False


def test_route_options_keep_shared_flags_for_supported_sinks():
    from providers.scrobble.routes import normalize_route

    for sink in ("wetrakr", "mdblist"):
        route = normalize_route({
            "id": "R1",
            "provider": "plex",
            "sink": sink,
            "options": {"only_pause_and_stop": True},
        }, "R1")
        assert route["options"]["only_pause_and_stop"] is True


def test_route_options_drop_shared_flags_for_other_sinks():
    from providers.scrobble.routes import normalize_route

    route = normalize_route({
        "id": "R1",
        "provider": "plex",
        "sink": "trakt",
        "options": {"only_pause_and_stop": True, "force_pause_below_threshold": True},
    }, "R1")

    assert "only_pause_and_stop" not in route["options"]
    assert "force_pause_below_threshold" not in route["options"]
