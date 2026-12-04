"""Scheduled board refresh: free odds only, idempotent, retries (no paid network)."""

from __future__ import annotations

import json
import threading
import time
from datetime import date

import pytest


@pytest.fixture
def board_env(tmp_path, monkeypatch):
    monkeypatch.setenv("TRUEPROB_DB", str(tmp_path / "app.db"))
    monkeypatch.delenv("THE_ODDS_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("BOARD_SCHEDULER", "0")
    monkeypatch.delenv("FEATURE_SCAN", raising=False)  # hermetic vs a shell left over from browser checks
    from web import db, jobs

    db.init()
    monkeypatch.setattr(jobs, "BOARD_DIR", tmp_path / "boards")
    monkeypatch.setattr(jobs, "today", lambda: date(2026, 12, 2))
    jobs._last_refresh.clear()
    jobs._errors.clear()
    jobs._running.clear()
    jobs.stop_board_scheduler()
    jobs._scheduler_thread = None
    return jobs


def _fake_scan(jobs, day, rows=None, raise_on=None, calls=None):
    calls = calls if calls is not None else []

    def scan(d):
        calls.append(d)
        if raise_on and len(calls) <= raise_on:
            raise RuntimeError(f"transient {len(calls)}")
        slate = d.isoformat()
        jobs.BOARD_DIR.mkdir(parents=True, exist_ok=True)
        payload = {
            "slate": slate,
            "scanned_at": time.time(),
            "games": [],
            "pregame_games": 1,
            "sources": {"kalshi": len(rows or [])},
            "source_errors": {},
            "candidate": {},
            "rows": rows if rows is not None else [{"id": "p0", "player": "A"}],
        }
        (jobs.BOARD_DIR / f"{slate}.json").write_text(json.dumps(payload), encoding="utf-8")

    return scan, calls


def test_refresh_board_skips_when_fresh(board_env, monkeypatch):
    jobs = board_env
    day = date(2026, 12, 2)
    scan, calls = _fake_scan(jobs, day)
    monkeypatch.setattr(jobs, "_free_odds_scan", scan)
    # Seed a fresh board.
    scan(day)
    assert jobs.refresh_board(day) == {
        "status": "skipped", "slate": "2026-12-02", "lines": 1, "reason": "fresh",
    }
    assert len(calls) == 1  # only the seed call


def test_refresh_status_persists_for_health_after_restart(board_env, monkeypatch):
    """/healthz must still know the last refresh after the in-memory map is cleared."""
    jobs = board_env
    day = date(2026, 12, 2)
    scan, _ = _fake_scan(jobs, day, rows=[{"id": "p0"}, {"id": "p1"}])
    monkeypatch.setattr(jobs, "_free_odds_scan", scan)
    out = jobs.refresh_board(day)
    assert out["status"] == "ok" and out["lines"] == 2
    saved = jobs.load_refresh_status("2026-12-02")
    assert saved and saved["status"] == "ok" and saved["lines"] == 2 and saved["at"]
    jobs._last_refresh.clear()  # simulate process restart
    health = jobs.health()
    assert health["last_refresh_status"] == "ok"
    assert health["last_refresh_lines"] == 2
    assert health["last_refresh_at"] == saved["at"]
    assert health["last_refresh_error"] is None
    assert jobs.last_board_refresh("2026-12-02") == saved["at"]

    jobs._remember_refresh("2026-12-02", {"status": "error", "slate": "2026-12-02",
                                          "error": "RuntimeError: feed down", "attempts": 3})
    jobs._last_refresh.clear()
    failed = jobs.health()
    assert failed["last_refresh_status"] == "error"
    assert failed["last_refresh_error"] == "RuntimeError: feed down"


def test_refresh_board_writes_when_stale_or_missing(board_env, monkeypatch):
    jobs = board_env
    day = date(2026, 12, 2)
    scan, calls = _fake_scan(jobs, day, rows=[{"id": "p1"}, {"id": "p2"}])
    monkeypatch.setattr(jobs, "_free_odds_scan", scan)
    out = jobs.refresh_board(day)
    assert out == {"status": "ok", "slate": "2026-12-02", "lines": 2, "attempt": 1}
    assert len(calls) == 1
    board = jobs.load_board("2026-12-02")
    assert jobs.has_priced_lines(board) and len(board["rows"]) == 2


def test_refresh_board_retries_then_succeeds(board_env, monkeypatch):
    jobs = board_env
    monkeypatch.setattr(jobs, "BOARD_REFRESH_BACKOFF", 0.01)
    day = date(2026, 12, 2)
    scan, calls = _fake_scan(jobs, day, raise_on=2)
    monkeypatch.setattr(jobs, "_free_odds_scan", scan)
    out = jobs.refresh_board(day, max_attempts=3)
    assert out["status"] == "ok" and out["attempt"] == 3
    assert len(calls) == 3


def test_refresh_board_reports_error_after_retries(board_env, monkeypatch):
    jobs = board_env
    monkeypatch.setattr(jobs, "BOARD_REFRESH_BACKOFF", 0.01)
    day = date(2026, 12, 2)

    def boom(_day):
        raise RuntimeError("always fails")

    monkeypatch.setattr(jobs, "_free_odds_scan", boom)
    out = jobs.refresh_board(day, max_attempts=2)
    assert out["status"] == "error" and out["attempts"] == 2
    assert "RuntimeError" in out["error"]


def test_free_odds_flag_skips_odds_api_provider(monkeypatch):
    monkeypatch.setenv("TRUEPROB_BOARD_FREE_ODDS", "1")
    monkeypatch.setenv("THE_ODDS_API_KEY", "should-not-register")
    monkeypatch.setenv("KALSHI_ENABLED", "1")
    monkeypatch.setenv("POLYMARKET_ENABLED", "1")
    from data.loaders import reset_registry
    from providers.provider_registry import ProviderRegistry

    reset_registry()
    registry = ProviderRegistry.build()
    names = {type(p).__name__ for p in registry._groups.get("odds", [])}
    assert "OddsAPIProvider" not in names
    assert "KalshiProvider" in names or "PolymarketProvider" in names


def test_board_scheduler_respects_disable_flag(board_env, monkeypatch):
    jobs = board_env
    monkeypatch.setenv("BOARD_SCHEDULER", "0")
    assert jobs.start_board_scheduler() is False


def test_board_scheduler_runs_refresh_then_stops(board_env, monkeypatch):
    jobs = board_env
    monkeypatch.setenv("BOARD_SCHEDULER", "1")
    monkeypatch.delenv("FEATURE_SCAN", raising=False)
    calls = []
    monkeypatch.setattr(jobs, "refresh_board", lambda **kwargs: calls.append("tick") or {"status": "ok"})
    jobs._scheduler_thread = None
    jobs._scheduler_stop.clear()
    ticks = {"n": 0}
    done = threading.Event()

    def wait(_seconds):
        # False → run the body after the boot wait; True on the next wait → exit the loop.
        ticks["n"] += 1
        if ticks["n"] >= 2:
            done.set()
            return True
        return False

    monkeypatch.setattr(jobs._scheduler_stop, "wait", wait)
    assert jobs.start_board_scheduler(interval=1) is True
    assert jobs.start_board_scheduler(interval=1) is False
    assert done.wait(2), "scheduler loop did not finish"
    deadline = time.time() + 2
    while (jobs._scheduler_thread and jobs._scheduler_thread.is_alive()) and time.time() < deadline:
        time.sleep(0.02)
    assert calls == ["tick"]
    jobs.stop_board_scheduler()


def test_refresh_board_cli_local_and_http(board_env, monkeypatch):
    from web import refresh_board as cli

    jobs = board_env
    monkeypatch.setattr(jobs, "refresh_board",
                        lambda day=None, force=False: {"status": "skipped", "slate": "2026-12-02", "lines": 0, "reason": "fresh"})
    assert cli.main([]) == 0
    monkeypatch.delenv("BASE_URL", raising=False)
    monkeypatch.delenv("BOARD_REFRESH_SECRET", raising=False)
    assert cli.main(["--http"]) == 2

    class _Resp:
        def read(self):
            return b'{"status":"ok","lines":3}'

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setenv("BASE_URL", "https://example.test")
    monkeypatch.setenv("BOARD_REFRESH_SECRET", "s")
    monkeypatch.setattr(cli.urllib.request, "urlopen", lambda *a, **k: _Resp())
    assert cli.main(["--http"]) == 0


def test_default_board_dir_follows_trueprob_db(tmp_path, monkeypatch):
    from importlib import reload

    monkeypatch.setenv("TRUEPROB_DB", str(tmp_path / "var" / "app.db"))
    monkeypatch.setenv("BOARD_SCHEDULER", "0")
    import web.jobs as jobs_mod

    reload(jobs_mod)
    assert jobs_mod.BOARD_DIR == (tmp_path / "var" / "boards").resolve()
    # Restore test defaults for later cases in this module.
    monkeypatch.setenv("TRUEPROB_DB", str(tmp_path / "app.db"))
    reload(jobs_mod)
