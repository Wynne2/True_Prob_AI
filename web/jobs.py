"""
Shared background work: one slate scan, one arbitrage scan and the AI Advisor runs.

A scan is expensive (data-provider calls, minutes of work), so every customer reads the
same cached result. A scan starts only when a signed-in customer asks and the cache is
older than its time-to-live; at most one of each kind runs at a time.

shortcut: threads inside the single web process. Move to a job queue (RQ/Celery) when the
app runs on more than one instance.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import pickle
import threading
import time
from datetime import date
from pathlib import Path
from typing import Callable, Optional

from web import db

logger = logging.getLogger(__name__)

def _default_board_dir() -> Path:
    """Prefer a directory next to TRUEPROB_DB so Render's persistent disk keeps boards across restarts."""
    db_path = os.environ.get("TRUEPROB_DB")
    if db_path:
        return Path(db_path).resolve().parent / "boards"
    return db.ROOT / "data" / "boards"


BOARD_DIR = _default_board_dir()
BOARD_TTL = 30 * 60
ARB_TTL = 15 * 60
BOARD_REFRESH_ATTEMPTS = 3
BOARD_REFRESH_BACKOFF = 2.0  # seconds between retries (doubled each time)
RUN_INLINE = False  # tests run jobs in the calling thread

_lock = threading.Lock()
_running: dict[str, float] = {}
_errors: dict[str, str] = {}
_props: dict[str, list] = {}  # slate -> live prop objects, for the Advisor
_last_refresh: dict[str, float] = {}  # slate -> unix time of last refresh_board attempt
_scheduler_stop = threading.Event()
_scheduler_thread: Optional[threading.Thread] = None


def today() -> date:
    from utils.date_utils import today_eastern

    return today_eastern()


def _start(name: str, work: Callable[[], None]) -> bool:
    """Run ``work`` in the background unless a job with this name is already running."""
    with _lock:
        if name in _running:
            return False
        _running[name] = time.time()

    def run() -> None:
        try:
            work()
            _errors.pop(name, None)
        except Exception as exc:  # a failed scan must leave the app usable
            logger.exception("Job %s failed", name)
            _errors[name] = f"{type(exc).__name__}: {exc}"[:300]
        finally:
            with _lock:
                _running.pop(name, None)

    if RUN_INLINE:
        run()
    else:
        threading.Thread(target=run, name=name, daemon=True).start()
    return True


def status(name: str) -> dict:
    """What customers see. The raw error can hold provider URLs or keys, so it stays in the log and on Admin."""
    started = _running.get(name)
    return {"running": started is not None, "seconds": int(time.time() - started) if started else 0,
            "error": "The last scan stopped on our side before it finished." if name in _errors else ""}


def _refresh_status_path(slate: str) -> Path:
    return BOARD_DIR / f"{slate}.refresh.json"


def load_refresh_status(slate: Optional[str] = None) -> Optional[dict]:
    """Last refresh_board result for a slate (survives process restart; next to the board file)."""
    path = _refresh_status_path(slate or today().isoformat())
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _remember_refresh(slate: str, result: dict) -> dict:
    """Keep the latest refresh outcome in memory and on disk for /healthz and Admin."""
    at = time.time()
    _last_refresh[slate] = at
    payload = {**result, "at": at}
    try:
        BOARD_DIR.mkdir(parents=True, exist_ok=True)
        tmp = _refresh_status_path(slate).with_suffix(".tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        tmp.replace(_refresh_status_path(slate))
    except OSError:
        logger.exception("Could not persist board refresh status for %s", slate)
    return payload


def health(details: bool = False) -> dict:
    slate = today().isoformat()
    board = load_board(slate)
    refresh = load_refresh_status(slate) or {}
    last_at = _last_refresh.get(slate)
    if last_at is None and refresh.get("at") is not None:
        try:
            last_at = float(refresh["at"])
        except (TypeError, ValueError):
            last_at = None
    err = refresh.get("error")
    if err is not None:
        err = str(err)[:300]
    out = {
        "running": {k: int(time.time() - v) for k, v in _running.items()},
        "errors": dict(_errors) if details else sorted(_errors),
        "board_lines": len((board or {}).get("rows") or []),
        "board_age_seconds": (
            None if board is None else int(time.time() - float(board.get("scanned_at", 0)))
        ),
        "last_refresh_at": last_at,
        "last_refresh_status": refresh.get("status"),
        "last_refresh_lines": refresh.get("lines"),
        # Survives restart via {slate}.refresh.json so ops see why a scheduled fill failed.
        "last_refresh_error": err if refresh.get("status") == "error" else None,
        "scheduler": bool(_scheduler_thread and _scheduler_thread.is_alive()),
    }
    return out


# ---------------------------------------------------------------------------
# Slate board
# ---------------------------------------------------------------------------

def prop_id(p) -> str:
    raw = f"{p.player_id}|{p.prop_type.value}|{p.line}|{p.side.value}"
    return hashlib.sha1(raw.encode()).hexdigest()[:12]


def _venue_range(p) -> tuple[Optional[float], Optional[float], int]:
    """Lowest and highest no-vig chance for this side across venues quoting this exact line."""
    from engine.market_blend import no_vig_side_probability

    probs, books = [], set()
    for ol in getattr(p, "all_lines", None) or []:
        try:
            if abs(float(ol.line) - float(p.line)) > 1e-9:
                continue
        except (TypeError, ValueError):
            continue
        books.add(getattr(ol, "book_key", "") or str(getattr(ol.book, "value", ol.book)))
        q = no_vig_side_probability(getattr(ol, "over_odds", 0), getattr(ol, "under_odds", 0), p.side.value)
        if q is not None:
            probs.append(q)
    return (min(probs), max(probs), len(books)) if probs else (None, None, len(books))


def prop_row(p) -> dict:
    """The fields the product shows for one priced line. Each probability keeps its own name."""
    from engine.model_agreement import model_agrees, own_model_probability
    from odds.normalizer import american_to_decimal
    from utils.formatting import book_display_name

    lo, hi, venues = _venue_range(p)
    dec = american_to_decimal(int(p.sportsbook_odds))
    own = own_model_probability(p)
    return {
        "id": prop_id(p),
        "player": p.player_name, "team": p.team_abbr or "", "opponent": p.opponent_abbr or "",
        "game_id": str(p.game_id), "prop": p.prop_type.value, "side": p.side.value, "line": float(p.line),
        "odds": int(p.sportsbook_odds),
        "venue": book_display_name(p.best_book, getattr(p, "best_book_key", "") or ""),
        "implied": float(p.implied_probability),             # the offered price, vig included
        "market": None if p.market_probability is None else float(p.market_probability),  # no-vig consensus
        "market_lo": lo, "market_hi": hi, "venues": venues,
        "model_own": own,                                     # the statistical model alone
        "blended": float(p.true_probability),                 # what edge is measured from
        "weight": float(getattr(p, "model_weight", 0.0) or 0.0),
        "method": getattr(p, "probability_method", "legacy") or "legacy",
        "edge": float(p.edge),
        "ev_per_100": round(100 * (float(p.true_probability) * dec - 1), 2),
        "confidence": getattr(p.confidence, "value", str(p.confidence)),
        "projection": round(float(p.projected_value or 0), 2),             # production model
        "cand_projection": None if getattr(p, "candidate_projection", None) is None else round(float(p.candidate_projection), 2),
        "minutes": round(float(p.expected_minutes or 0), 1),
        "model_agrees": bool(model_agrees(p)),
        "warnings": list(getattr(p, "calibration_warnings", None) or [])[:8],
        "notes": (p.explanation or "")[:900],
        # Research context from Matchup Finder (engine/candidate/matchups.py). Display only.
        **_why_fields(p),
    }


def _why_fields(p) -> dict:
    """Opponent pace, defense ranks and recent minutes when the slate enricher attached them."""
    why = getattr(p, "why_context", None) or {}
    screen = getattr(p, "matchup_screen", None) or {}
    defense_rank = why.get("defense_rank", screen.get("defense_rank"))
    return {
        "defense_rank": None if defense_rank is None else int(defense_rank),
        "defense_stat_rank": None if why.get("defense_stat_rank") is None else int(why["defense_stat_rank"]),
        "recent_minutes": why.get("recent_minutes"),
        "opponent_pace": why.get("opponent_pace"),
    }


def _board_path(slate: str) -> Path:
    return BOARD_DIR / f"{slate}.json"


def load_board(slate: Optional[str] = None) -> Optional[dict]:
    path = _board_path(slate or today().isoformat())
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def has_priced_lines(board: Optional[dict]) -> bool:
    """True only when the board snapshot has at least one priced line customers can open."""
    return bool(board and board.get("rows"))


def board_is_stale(board: Optional[dict]) -> bool:
    return board is None or time.time() - float(board.get("scanned_at", 0)) > BOARD_TTL


def _scan_board(day: date) -> None:
    from engine.board import scan_board

    board = scan_board(day)
    slate = day.isoformat()
    cand = board.candidate_status or {}
    snapshot = {
        "slate": slate,
        "scanned_at": time.time(),
        "games": [{"away": g.away_team_abbr, "home": g.home_team_abbr, "status": str(getattr(g, "status", "") or "")}
                  for g in board.games],
        "pregame_games": board.pregame_games,
        "sources": {k: int(v) for k, v in (board.odds_source_counts or {}).items()},
        "source_errors": {k: str(v)[:200] for k, v in (board.odds_source_errors or {}).items()},
        "candidate": {k: cand.get(k) for k in ("status", "version", "attached", "reason")},
        "rows": [prop_row(p) for p in board.props],
    }
    BOARD_DIR.mkdir(parents=True, exist_ok=True)
    tmp = _board_path(slate).with_suffix(".tmp")
    tmp.write_text(json.dumps(snapshot), encoding="utf-8")
    tmp.replace(_board_path(slate))
    _props[slate] = board.props
    try:
        (BOARD_DIR / f"{slate}.pkl").write_bytes(pickle.dumps(board.props))
        if board.props:  # pregame snapshot for next-day grading; the first save of a prop keeps its price
            from engine.prediction_ledger import save_pregame_predictions

            save_pregame_predictions(day, board.props)
    except Exception:
        logger.exception("Could not persist board extras for %s", slate)


def ensure_board() -> dict:
    """Start a slate scan when the cache is stale. Returns the job status."""
    day = today()
    if db.flag("scan") and board_is_stale(load_board(day.isoformat())):
        _start("board", lambda: _scan_board(day))
    return status("board")


def _free_odds_scan(day: date) -> None:
    """Scan using only keyless prediction-market odds (no The Odds API credits)."""
    from data.loaders import reset_registry

    previous = os.environ.get("TRUEPROB_BOARD_FREE_ODDS")
    os.environ["TRUEPROB_BOARD_FREE_ODDS"] = "1"
    reset_registry()
    try:
        _scan_board(day)
    finally:
        if previous is None:
            os.environ.pop("TRUEPROB_BOARD_FREE_ODDS", None)
        else:
            os.environ["TRUEPROB_BOARD_FREE_ODDS"] = previous
        reset_registry()


def refresh_board(
    day: Optional[date] = None,
    *,
    force: bool = False,
    max_attempts: int = BOARD_REFRESH_ATTEMPTS,
) -> dict:
    """
    Build or refresh today's board from free feeds (Kalshi / Polymarket).

    Idempotent: if the on-disk board is still within BOARD_TTL and force is false,
    returns status \"skipped\" without calling providers. Retries transient failures.
    Never uses THE_ODDS_API_KEY or OpenAI; does not run grading.
    """
    day = day or today()
    slate = day.isoformat()
    existing = load_board(slate)
    if not force and not board_is_stale(existing):
        logger.info("Board refresh skipped for %s (fresh, %d lines)", slate, len((existing or {}).get("rows") or []))
        result = {"status": "skipped", "slate": slate, "lines": len((existing or {}).get("rows") or []),
                  "reason": "fresh"}
        _remember_refresh(slate, result)
        return result

    with _lock:
        if "board" in _running:
            logger.info("Board refresh deferred for %s (scan already running)", slate)
            # Transient; do not overwrite the last persisted ok/error/skipped status.
            return {"status": "busy", "slate": slate, "reason": "scan already running"}

    last_error = ""
    delay = BOARD_REFRESH_BACKOFF
    for attempt in range(1, max(1, max_attempts) + 1):
        try:
            logger.info("Board refresh attempt %d/%d for %s (free odds only)", attempt, max_attempts, slate)
            # Mark running so ensure_board / concurrent refresh do not double-scan.
            with _lock:
                _running["board"] = time.time()
            try:
                _free_odds_scan(day)
            finally:
                with _lock:
                    _running.pop("board", None)
            board = load_board(slate) or {}
            lines = len(board.get("rows") or [])
            _errors.pop("board", None)
            result = {"status": "ok", "slate": slate, "lines": lines, "attempt": attempt}
            _remember_refresh(slate, result)
            logger.info("Board refresh ok for %s: %d lines", slate, lines)
            return result
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {exc}"[:300]
            logger.exception("Board refresh attempt %d failed for %s", attempt, slate)
            _errors["board"] = last_error
            if attempt < max_attempts:
                time.sleep(delay)
                delay *= 2
    result = {"status": "error", "slate": slate, "error": last_error, "attempts": max_attempts}
    _remember_refresh(slate, result)
    return result


def last_board_refresh(slate: Optional[str] = None) -> Optional[float]:
    key = slate or today().isoformat()
    if key in _last_refresh:
        return _last_refresh[key]
    saved = load_refresh_status(key)
    if saved and saved.get("at") is not None:
        try:
            return float(saved["at"])
        except (TypeError, ValueError):
            return None
    return None


def start_board_scheduler(interval: Optional[int] = None) -> bool:
    """
    Background loop that refreshes today's board while the web process is up.
    Disabled when BOARD_SCHEDULER=0 or FEATURE_SCAN is off. Returns True if started.
    """
    global _scheduler_thread
    if os.environ.get("BOARD_SCHEDULER", "1").strip().lower() in {"0", "false", "no", "off"}:
        logger.info("Board scheduler off (BOARD_SCHEDULER)")
        return False
    seconds = int(interval or os.environ.get("BOARD_SCHEDULER_INTERVAL") or BOARD_TTL)
    with _lock:
        if _scheduler_thread and _scheduler_thread.is_alive():
            return False
        _scheduler_stop.clear()

        def loop() -> None:
            logger.info("Board scheduler started (every %ds, free odds)", seconds)
            # First pass soon after boot so an empty production board fills without a customer visit.
            if not _scheduler_stop.wait(5):
                try:
                    if db.flag("scan"):
                        refresh_board()
                except Exception:
                    logger.exception("Board scheduler initial refresh failed")
            while not _scheduler_stop.wait(seconds):
                try:
                    if not db.flag("scan"):
                        continue
                    refresh_board()
                except Exception:
                    logger.exception("Board scheduler tick failed")
            logger.info("Board scheduler stopped")

        _scheduler_thread = threading.Thread(target=loop, name="board-scheduler", daemon=True)
        _scheduler_thread.start()
        return True


def stop_board_scheduler() -> None:
    _scheduler_stop.set()


def board_props(slate: str) -> Optional[list]:
    if slate not in _props:
        try:
            # Our own file, written above; never a customer upload.
            _props[slate] = pickle.loads((BOARD_DIR / f"{slate}.pkl").read_bytes())
        except Exception:
            return None
    return _props[slate]


# ---------------------------------------------------------------------------
# Arbitrage
# ---------------------------------------------------------------------------

ARB_PATH = BOARD_DIR / "arbitrage.json"


def load_arb() -> Optional[dict]:
    try:
        return json.loads(ARB_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _scan_arb() -> None:
    from arbitrage.scanner import scan

    started = time.time()
    result = scan(min_profit=5.0, min_annual=0.10)
    result.update(scanned_at=time.time(), seconds=round(time.time() - started))
    BOARD_DIR.mkdir(parents=True, exist_ok=True)
    tmp = ARB_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(result), encoding="utf-8")
    tmp.replace(ARB_PATH)


def ensure_arb() -> dict:
    arb = load_arb()
    if db.flag("arbitrage") and (arb is None or time.time() - float(arb.get("scanned_at", 0)) > ARB_TTL):
        _start("arbitrage", _scan_arb)
    return status("arbitrage")


# ---------------------------------------------------------------------------
# AI Advisor
# ---------------------------------------------------------------------------

ADVISOR_GRACE = 120  # seconds a new run may take to appear in _running
EMPTY_REVIEW = ("No line on today's board in the range you chose passed the Advisor's filters (a price in range and a "
                "gap the model itself backs), so no analysis was written.")
ADVISOR_FAILED = "The analysis stopped on our side before it was finished. Try again in a few minutes."


def reap_advisor_runs(user_id: int) -> None:
    """Fail and refund runs still marked running whose thread is gone (the process restarted mid-run)."""
    for row in db.query("SELECT id FROM advisor_runs WHERE user_id=? AND status='running' AND created_at<?",
                        (user_id, time.time() - ADVISOR_GRACE)):
        if f"advisor:{row['id']}" in _running:
            continue
        with db.transaction() as conn:
            done = conn.execute("UPDATE advisor_runs SET status='failed', body=? WHERE id=? AND status='running'",
                                ("The analysis was interrupted by a server restart.", row["id"])).rowcount
        if done:
            db.refund(user_id, "advisor", str(row["id"]), "the analysis was interrupted")


def running_advisor(user_id: int) -> Optional[int]:
    reap_advisor_runs(user_id)
    rows = db.query("SELECT id FROM advisor_runs WHERE user_id=? AND status='running' ORDER BY id DESC LIMIT 1", (user_id,))
    return int(rows[0]["id"]) if rows else None


def start_advisor(user_id: int, slate: str, min_odds: int, max_odds: int) -> Optional[int]:
    """
    Charge for and start one Advisor run. None when the customer cannot pay. Refunded if the run fails.
    A customer has at most one run going: while one is running its id is returned and nothing is charged.
    """
    props = board_props(slate)
    if not props:
        return None
    reap_advisor_runs(user_id)
    with db.transaction() as conn:
        busy = conn.execute("SELECT id FROM advisor_runs WHERE user_id=? AND status='running' ORDER BY id DESC LIMIT 1",
                            (user_id,)).fetchone()
        if busy:
            return int(busy["id"])
        run_id = conn.execute("INSERT INTO advisor_runs (user_id, slate, status, created_at) VALUES (?,?,?,?)",
                              (user_id, slate, "running", time.time())).lastrowid
    if db.spend(user_id, "advisor", str(run_id), f"AI Advisor analysis ({slate})") != "ok":
        db.execute("DELETE FROM advisor_runs WHERE id=?", (run_id,))
        return None

    def work() -> None:
        try:
            from datetime import date as _date

            from engine.advisor.report import to_markdown
            from engine.advisor.run import AI_OK, AI_SKIPPED, AdvisorOptions, run_advisor

            result = run_advisor(_date.fromisoformat(slate), AdvisorOptions(min_odds=min_odds, max_odds=max_odds, min_edge=0.0),
                                 props=props)
            if result.ai_status == AI_SKIPPED or not result.picks:
                db.execute("UPDATE advisor_runs SET status='empty', body=? WHERE id=?", (EMPTY_REVIEW, run_id))
                db.refund(user_id, "advisor", str(run_id), "no lines in that price range to review")
                return
            if result.ai_status != AI_OK:
                raise RuntimeError(result.ai_error or "the AI step did not complete")
            db.execute("UPDATE advisor_runs SET status='done', body=? WHERE id=?", (to_markdown(result), run_id))
        except Exception:
            # The raw error (provider replies can quote request details or part of a key) goes to the log via _start.
            db.execute("UPDATE advisor_runs SET status='failed', body=? WHERE id=?", (ADVISOR_FAILED, run_id))
            db.refund(user_id, "advisor", str(run_id), "the analysis did not complete")
            raise

    _start(f"advisor:{run_id}", work)
    return run_id
