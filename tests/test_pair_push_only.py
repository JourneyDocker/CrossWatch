# tests/test_pair_push_only.py
# CrossWatch - Push-only pairs write the target without tracking it locally
from __future__ import annotations

from pathlib import Path

import pytest

from cw_platform.orchestrator._state_store import StateStore
from cw_platform.orchestrator.facade import Orchestrator
from test_orchestrator_dry_run_no_side_effects import _cfg, _fixture_ops, _install


def test_push_only_writes_target_but_leaves_it_out_of_crosswatch(
    config_base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src, dst = _fixture_ops()
    _install(monkeypatch, src, dst, config_base / ".cw_state")
    store = StateStore(config_base)
    store.save_feature_baseline(
        provider="DST",
        feature="watchlist",
        items={"imdb:tt01": {"type": "movie", "ids": {"imdb": "tt01"}}},
    )

    cfg = _cfg(dry_run=False)
    cfg["pairs"][0]["push_only"] = True

    result = Orchestrator(cfg).run()

    assert result["ok"] is True
    assert not result["errors"]
    assert "imdb:tt03" in dst.index

    providers = store.load_state_features({"watchlist"})["providers"]
    assert "SRC" not in providers
    assert "DST" not in providers
    assert store.feature_inventory() == []


def test_push_only_disables_target_removals(
    config_base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src, dst = _fixture_ops()
    removed: list[list[dict]] = []

    def remove(_cfg, items, *, feature, dry_run=False):
        removed.append([dict(item) for item in items])
        return {"ok": True, "count": 0}

    monkeypatch.setattr(dst, "remove", remove)
    _install(monkeypatch, src, dst, config_base / ".cw_state")

    cfg = _cfg(dry_run=False)
    cfg["pairs"][0]["push_only"] = True
    cfg["pairs"][0]["features"]["watchlist"]["remove"] = True

    Orchestrator(cfg).run()

    assert removed == []


def test_normal_pair_still_tracks_both_sides(
    config_base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src, dst = _fixture_ops()
    _install(monkeypatch, src, dst, config_base / ".cw_state")

    Orchestrator(_cfg(dry_run=False)).run()

    providers = StateStore(config_base).load_state_features({"watchlist"})["providers"]
    assert "SRC" in providers
    assert "DST" in providers
