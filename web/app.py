"""
True Prob AI web app (Starlette, server-rendered).

Run locally:   uvicorn web.app:app --port 8000
Environment:   see docs/DEPLOY.md. Nothing here places a bet or a trade.
"""

from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import logging
import os
import re
import secrets
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlencode

from markdown_it import MarkdownIt
from markupsafe import Markup
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.sessions import SessionMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.templating import Jinja2Templates

import config  # noqa: F401  (loads .env)
from web import billing, content, db, jobs, mailer, passwords

# En-dash shown when a cell has no value; the hidden text is for screen readers (Mass.gov tables guidance).
NO_DATA = Markup('–<span class="visually-hidden"> no data</span>')

logger = logging.getLogger(__name__)
HERE = Path(__file__).parent
PRODUCTION = (os.environ.get("APP_ENV") or "").lower() == "production"
templates = Jinja2Templates(directory=str(HERE / "templates"))
_md = MarkdownIt("commonmark", {"html": False}).enable("table")
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,190}\.[^@\s]{2,}$")
ADVISOR_BANDS = {"favorites": (-600, -200, "Favourites (-600 to -200)"),
                 "balanced": (-250, 250, "Near even (-250 to +250)"),
                 "wide": (-600, 400, "Everything (-600 to +400)")}


# Runs before the stylesheet so the first paint already has the right theme: the stored choice, else the OS
# preference. Inline and synchronous on purpose; the CSP allows exactly this text by its hash.
THEME_SCRIPT = ('(function(){var t=null;try{t=localStorage.getItem("tp-theme")}catch(e){}'
                'if(t!=="light"&&t!=="dark")t=window.matchMedia&&matchMedia("(prefers-color-scheme: light)").matches?"light":"dark";'
                'document.documentElement.setAttribute("data-theme",t)})();')
THEME_SCRIPT_HASH = "sha256-" + base64.b64encode(hashlib.sha256(THEME_SCRIPT.encode()).digest()).decode()


def _secret_key() -> str:
    key = os.environ.get("SECRET_KEY")
    if key:
        return key
    if PRODUCTION:
        raise RuntimeError("SECRET_KEY must be set in production")
    path = db.ROOT / "data" / ".secret_key"
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(secrets.token_urlsafe(48), encoding="utf-8")
    return path.read_text(encoding="utf-8").strip()


def _require_base_url() -> None:
    # Otherwise reset and confirmation links are built from the Host header, which the requester controls.
    if PRODUCTION and not os.environ.get("BASE_URL"):
        raise RuntimeError("BASE_URL must be set in production")


def base_url(request: Request) -> str:
    return (os.environ.get("BASE_URL") or str(request.base_url)).rstrip("/")


# ---------------------------------------------------------------------------
# Request helpers: user, CSRF, rate limits, rendering
# ---------------------------------------------------------------------------

# Absolute cookie life is 14 days (SessionMiddleware). Idle ends the session sooner so a
# forgotten tab on a shared machine does not stay signed in for the full two weeks.
IDLE_SECONDS = 7 * 86400


def current_user(request: Request):
    uid = request.session.get("uid")
    user = db.get_user(uid) if uid else None
    if user is None or user["session_version"] != request.session.get("sv"):
        return None
    now = time.time()
    seen = request.session.get("seen")
    if seen is not None and now - float(seen) > IDLE_SECONDS:
        request.session.clear()
        request.session["flash"] = ["warn", "Your session ended after a week without activity. Sign in again."]
        return None
    request.session["seen"] = now
    db.refresh_free_credits(user)
    return user


def csrf_token(request: Request) -> str:
    if "csrf" not in request.session:
        request.session["csrf"] = secrets.token_urlsafe(24)
    return request.session["csrf"]


async def checked_form(request: Request):
    """Read a POST form and require the session's CSRF token."""
    form = await request.form()
    sent, want = str(form.get("csrf") or ""), request.session.get("csrf") or ""
    if not want or not secrets.compare_digest(sent, want):
        raise HTTPException(403, "This form expired. Go back, reload the page and try again.")
    return form


_hits: dict[str, deque] = defaultdict(deque)
LONGEST_WINDOW = 3600  # every `per` passed to _over must be at most this
_swept = [0.0]


def _over(key: str, n: int, per: int, record: bool = True) -> bool:
    # shortcut: per-process memory; use a shared store when there is more than one web instance.
    now = time.time()
    if now - _swept[0] > 300:  # keys are attacker-chosen (emails, IPs), so drop idle ones or memory grows forever
        _swept[0] = now
        for k in [k for k, q in _hits.items() if not q or q[-1] < now - LONGEST_WINDOW]:
            del _hits[k]
    q = _hits[key]
    while q and q[0] < now - per:
        q.popleft()
    if record:
        q.append(now)
    return len(q) > n


def limited(request: Request, bucket: str, n: int, per: int) -> bool:
    """True when this client has made more than ``n`` requests to ``bucket`` in ``per`` seconds."""
    ip = (request.headers.get("x-forwarded-for") or (request.client.host if request.client else "?")).split(",")[0].strip()
    return _over(f"{bucket}:{ip}", n, per)


def too_many(message: str, per: int) -> HTTPException:
    """A 429 that says, in Retry-After, how many seconds the limit's window lasts."""
    return HTTPException(429, message, headers={"Retry-After": str(per), "Cache-Control": "no-store"})


_dummy_hash: list[str] = []


def _password_matches(user, password: str) -> bool:
    """Checks a password with the same scrypt work whether or not the account exists."""
    if user is None:
        if not _dummy_hash:
            _dummy_hash.append(db.hash_password(secrets.token_urlsafe(16)))
        db.check_password(password, _dummy_hash[0])
        return False
    return db.check_password(password, user["pw_hash"])


REAUTH_FAILS = 5  # wrong passwords per account per 15 minutes on Account forms


def _reauth(user, password: str) -> bool:
    """Password re-entry on Account. Only wrong entries count, so a session someone else is using cannot guess it."""
    key = f"reauth:{user['id']}"
    if _over(key, REAUTH_FAILS - 1, 900, record=False):
        raise too_many("Too many wrong passwords. Nothing was changed. Wait fifteen minutes and try again, "
                       "or reset your password by email.", 900)
    if db.check_password(password, user["pw_hash"]):
        return True
    _over(key, REAUTH_FAILS, 900)
    db.audit(user["id"], "reauth.failed")
    return False


def flash(request: Request, message: str, kind: str = "ok") -> None:
    request.session["flash"] = [kind, message]


def receipt(request: Request, user, result: str, kind: str, what: str) -> None:
    """Say what a spend cost and what is left, so no credit disappears without a line on screen."""
    if result == "ok":
        n = db.COSTS[kind]
        flash(request, f"Charged {n} credit{'s' if n != 1 else ''} for {what}. "
                       f"You have {db.balance(user['id']):,} left.")
    elif result == "already":
        flash(request, f"You already opened {what}. Nothing was charged.")


PRIVATE_PREFIXES = ("/app", "/admin", "/login", "/register", "/forgot", "/reset", "/verify", "/billing")


def render(request: Request, name: str, status_code: int = 200, **ctx) -> Response:
    user = ctx.pop("user", None) or current_user(request)
    ctx.setdefault("noindex", status_code >= 400 or request.url.path.startswith(PRIVATE_PREFIXES))
    ctx.update(
        user=user, plan=db.effective_plan(user) if user else None, balance=db.balance(user["id"]) if user else None,
        reset=db.next_reset(user) if user else None,
        csrf=csrf_token(request), flash=request.session.pop("flash", None), plans=db.PLANS, costs=db.COSTS, theme_script=THEME_SCRIPT,
        billing_on=billing.enabled(), legal_reviewed=db.flag("legal_reviewed", False), path=request.url.path,
        support_email=os.environ.get("SUPPORT_EMAIL"), canonical=base_url(request) + request.url.path,
        og_image=base_url(request) + "/static/og.png",
        feature={k: db.flag(k) for k in ("arbitrage", "advisor", "scan")},
        announcements=db.query("SELECT body FROM announcements WHERE active=1 ORDER BY id DESC LIMIT 3") if user else [],
    )
    return templates.TemplateResponse(request, name, ctx, status_code=status_code)


def need_user(request: Request, verified: bool = False):
    """The signed-in user, or a redirect response to send instead."""
    user = current_user(request)
    if user is None:
        return None, RedirectResponse(f"/login?{urlencode({'next': request.url.path})}", 303)
    if verified and not user["verified_at"]:
        flash(request, "Confirm your email address first. The link is in your inbox.", "warn")
        return None, RedirectResponse("/app/account", 303)
    return user, None


def pct(value, digits: int = 1) -> str:
    return NO_DATA if value is None else f"{float(value) * 100:.{digits}f}%"


def american(odds) -> str:
    return f"+{int(odds)}" if int(odds) > 0 else str(int(odds))


def when(ts) -> str:
    return NO_DATA if not ts else time.strftime("%b %d, %Y %H:%M UTC", time.gmtime(float(ts)))


def day(ts) -> str:
    return NO_DATA if not ts else time.strftime("%b %d, %Y", time.gmtime(float(ts))).replace(" 0", " ")


def score(value, digits: int = 4) -> str:
    """A Brier (or similar) score to a fixed number of decimals, or the empty-cell marker."""
    return NO_DATA if value is None else f"{float(value):.{digits}f}"


def ago(ts) -> str:
    if not ts:
        return "never"
    mins = int((time.time() - float(ts)) // 60)
    if mins < 1:
        return "just now"
    if mins < 90:
        return f"{mins} min ago"
    if mins < 48 * 60:
        return f"{mins // 60} h ago"
    return f"{mins // 1440} days ago"


VENUE_SITES = (("https://kalshi.com/", "Kalshi"), ("https://polymarket.com/", "Polymarket"))


def venue_links(urls) -> list[tuple[str, str]]:
    """(url, venue) for market pages on the venues we scan; anything else is dropped."""
    return [(u, name) for u in urls or [] if isinstance(u, str) for host, name in VENUE_SITES if u.startswith(host)]


def run_status(status: str) -> str:
    """An Advisor run's state in words, including whether its credits came back."""
    back = f"{db.COSTS['advisor']} credits returned"
    return {"running": "Being written", "done": "Ready", "failed": f"Did not complete, {back}",
            "empty": f"Nothing to review in that range, {back}"}.get(status, status)


def gap(edge) -> str:
    """A gap in probability points as shown: one decimal, signed, and a plain 0.0 when it rounds to nothing."""
    points = round(float(edge) * 100, 1)
    return "0.0" if points == 0 else f"{points:+.1f}"


def gap_tone(edge) -> str:
    """CSS class for a gap: coloured only when the shown number is not zero."""
    points = round(float(edge) * 100, 1)
    return "pos" if points > 0 else "neg" if points < 0 else ""


def ret(value) -> str:
    """A flat-stake return per $1 as a signed percent; empty-cell marker when there is none and a plain 0.0% when it rounds to nothing."""
    if value is None:
        return NO_DATA
    points = round(float(value) * 100, 1)
    return "0.0%" if points == 0 else f"{points:+.1f}%"


def ret_tone(value) -> str:
    """CSS class for a return: coloured only when there is a non-zero number to show."""
    return "" if value is None else gap_tone(value)


def usd(value) -> str:
    """Dollars to the cent with the sign before the $ ("-$0.42", not "$-0.42"); a sum that rounds to nothing is "$0.00"."""
    cents = round(float(value or 0), 2)
    return f"{'-' if cents < 0 else ''}${abs(cents):,.2f}"


def usd_tone(value) -> str:
    cents = round(float(value or 0), 2)
    return "pos" if cents > 0 else "neg" if cents < 0 else ""


templates.env.filters.update(pct=pct, american=american, when=when, day=day, ago=ago, venue_links=venue_links,
                             run_status=run_status, gap=gap, gap_tone=gap_tone, ret=ret, ret_tone=ret_tone,
                             score=score, n=lambda v: f"{int(v):,}", usd=usd, usd_tone=usd_tone,
                             urlquote=lambda s: quote(str(s), safe=""))
templates.env.globals["NO_DATA"] = NO_DATA


# ---------------------------------------------------------------------------
# Public pages
# ---------------------------------------------------------------------------

STAT_NAMES = {"points": "Points", "rebounds": "Rebounds", "assists": "Assists", "threes": "Threes made", "steals": "Steals",
              "blocks": "Blocks", "pra": "Points + rebounds + assists"}
SUMMARY_FIELDS = ("decided", "hit_rate", "brier_model", "brier_market", "flat_roi_per_bet")


def graded_totals(rows: list[dict]) -> dict:
    """Every graded line pooled, scored the way engine/clv.py scores one date. Both Briers use the same lines."""
    decided = [r for r in rows if r.get("result") in ("win", "loss")]
    both = [(r["model_probability"], r["market_probability"], r["result"] == "win") for r in decided
            if r.get("market_probability") is not None and r.get("model_probability") is not None]
    flagged = [r for r in rows if (r.get("edge") or 0) > 0]
    hits = [r["result"] == "win" for r in flagged if r.get("result") in ("win", "loss")]
    rois = [r["roi"] for r in flagged if r.get("roi") is not None]
    mean = lambda xs: sum(xs) / len(xs) if xs else None
    return {"decided": len(decided), "with_market": len(both),
            "brier_model": mean([(m - y) ** 2 for m, _, y in both]), "brier_market": mean([(k - y) ** 2 for _, k, y in both]),
            "flagged": len(hits), "flagged_hit_rate": mean(hits), "flagged_roi": mean(rois)}


_perf_cache: dict = {}


def _performance_inputs() -> tuple:
    """(path, mtime, size) of every file _performance reads, so a new or regraded file is picked up at once."""
    from engine import clv

    graded = "????-??-??.graded.json"
    paths = sorted({*(db.ROOT / "data" / "predictions").glob(graded), *Path(clv.DEFAULT_DIR).glob(graded),
                    *(db.ROOT / "data" / "predictions").glob("????-??-??.json"),
                    db.ROOT / "data" / "models" / "market_slope.json"})
    out = []
    for p in paths:
        try:
            st = p.stat()
        except OSError:
            continue
        out.append((str(p), st.st_mtime_ns, st.st_size))
    return tuple(out)


def _performance() -> dict:
    """The published results, recomputed only when one of the files behind them changes. Callers must not modify it."""
    key = _performance_inputs()
    if _perf_cache.get("key") != key:
        _perf_cache.update(key=key, value=_compute_performance())
    return _perf_cache["value"]


def _compute_performance() -> dict:
    """Published results, read from files the grading jobs write. Nothing is filtered out."""
    out: dict = {"slope": None, "dates": [], "scorecard": None, "total": None, "by_stat": [], "pending": []}
    try:
        out["slope"] = json.loads((db.ROOT / "data" / "models" / "market_slope.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    rows: list[dict] = []
    for path in sorted((db.ROOT / "data" / "predictions").glob("????-??-??.graded.json")):
        try:
            graded = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        s = graded.get("summary") or {}
        if (s.get("all") or {}).get("decided"):
            # A group with no decided lines has no hit_rate or Brier keys; the templates need them present (as None).
            out["dates"].append({"date": path.name[:10], "games": s.get("final_games"), **{
                k: {f: (s.get(k) or {}).get(f) for f in SUMMARY_FIELDS} for k in ("all", "positive_edge")}})
            rows += graded.get("rows") or []
        else:
            out["pending"].append({"date": path.name[:10], "lines": None, "no_finals": True})
    if out["dates"]:
        out["total"] = graded_totals(rows) | {"games": sum(d["games"] or 0 for d in out["dates"])}
        by_stat = defaultdict(list)
        for r in rows:
            by_stat[str(r.get("prop") or "?").split(" ")[0]].append(r)
        out["by_stat"] = sorted(((STAT_NAMES.get(k, k), t) for k, v in by_stat.items() if (t := graded_totals(v))["decided"]),
                                key=lambda kt: -kt[1]["decided"])
    # Boards saved before tip-off with no graded file yet, so a missing date is visibly pending, not quietly absent.
    for path in sorted((db.ROOT / "data" / "predictions").glob("????-??-??.json")):
        if not path.with_name(f"{path.stem}.graded.json").exists():
            try:
                lines = len(json.loads(path.read_text(encoding="utf-8")))
            except (OSError, ValueError, TypeError):
                lines = None
            out["pending"].append({"date": path.stem, "lines": lines})
    out["pending"].sort(key=lambda p: p["date"])
    try:
        from engine.candidate.track import scorecard

        out["scorecard"] = scorecard()
    except Exception:
        logger.exception("Scorecard unavailable")
    return out


ORG_DESCRIPTION = (
    "True Prob AI is an NBA player-prop research tool for adults 21+. It removes each venue's margin "
    "from the same event's prices and shows the consensus probability next to the offered price. "
    "Research and information, not betting or investment advice."
)


def faq_page_jsonld() -> dict:
    """FAQPage JSON-LD matching content.FAQ (landing and Pricing both show that list)."""
    return {"@context": "https://schema.org", "@type": "FAQPage",
            "mainEntity": [{"@type": "Question", "name": q,
                            "acceptedAnswer": {"@type": "Answer", "text": a}} for q, a in content.FAQ]}


def structured_data(base: str) -> list[dict]:
    """Home-page JSON-LD: site, organisation, plan prices (from PLANS) and the FAQ shown on the page."""
    home = base + "/"
    return [
        {"@context": "https://schema.org", "@type": "WebSite", "name": "True Prob AI", "url": home,
         "description": ORG_DESCRIPTION},
        {"@context": "https://schema.org", "@type": "Organization", "name": "True Prob AI", "url": home,
         "description": ORG_DESCRIPTION, "logo": base + "/static/logo.png"},
        {"@context": "https://schema.org", "@type": "SoftwareApplication", "name": "True Prob AI", "url": home,
         "applicationCategory": "BusinessApplication", "operatingSystem": "Web", "description": ORG_DESCRIPTION,
         "image": base + "/static/og.png",
         "offers": [{"@type": "Offer", "name": p["name"], "price": str(p["price"]), "priceCurrency": "USD",
                     "url": base + "/pricing"} for p in db.PLANS.values()]},
        faq_page_jsonld(),
    ]


def performance_dataset(base: str, dates: list[str]) -> dict | None:
    """Dataset JSON-LD for /performance: one CSV per graded date, the same files the page links to."""
    if not dates:
        return None
    return {"@context": "https://schema.org", "@type": "Dataset", "name": "True Prob AI graded NBA player prop lines",
            "description": "Every NBA player prop line True Prob AI published before tip-off, graded against box scores the "
                           "next day: offered price, no-vig market probability, model probability, gap, result and "
                           "flat-stake return. Nothing is left out, including losing dates.",
            "url": base + "/performance", "creator": {"@type": "Organization", "name": "True Prob AI", "url": base + "/"},
            "isAccessibleForFree": True, "temporalCoverage": f"{dates[0]}/{dates[-1]}",
            "keywords": ["NBA", "player props", "probability", "Brier score", "calibration", "graded predictions"],
            "variableMeasured": [{"@type": "PropertyValue", "name": k, "description": v} for k, v in GRADED_COLUMN_NOTES.items()],
            "distribution": [{"@type": "DataDownload", "encodingFormat": "text/csv", "name": "Graded lines, every date",
                              "contentUrl": f"{base}/performance/all.csv"}] +
                            [{"@type": "DataDownload", "encodingFormat": "text/csv", "name": f"Graded lines {d}",
                              "contentUrl": f"{base}/performance/{d}.csv"} for d in dates]}


def performance_day_dataset(base: str, date: str) -> dict:
    """Dataset JSON-LD for one public day recap: the same CSV the page links to (Google Dataset)."""
    return {"@context": "https://schema.org", "@type": "Dataset",
            "name": f"True Prob AI graded NBA player prop lines {date}",
            "description": f"Every NBA player prop line True Prob AI published before tip-off on {date}, graded against "
                           "box scores: offered price, no-vig market probability, model probability, gap, result and "
                           "flat-stake return. Nothing is left out, including losses and voids.",
            "url": f"{base}/performance/{date}",
            "creator": {"@type": "Organization", "name": "True Prob AI", "url": base + "/"},
            "isAccessibleForFree": True, "temporalCoverage": date,
            "keywords": ["NBA", "player props", "probability", "Brier score", "graded predictions", date],
            "variableMeasured": [{"@type": "PropertyValue", "name": k, "description": v}
                                 for k, v in GRADED_COLUMN_NOTES.items()],
            "distribution": [{"@type": "DataDownload", "encodingFormat": "text/csv",
                              "name": f"Graded lines {date}",
                              "contentUrl": f"{base}/performance/{date}.csv"}],
            "isPartOf": {"@type": "Dataset", "name": "True Prob AI graded NBA player prop lines",
                         "url": base + "/performance"}}


async def landing(request: Request):
    db.track("visit_landing")
    return render(request, "landing.html", faq=content.FAQ, board=jobs.load_board(),
                  structured_data=structured_data(base_url(request)))


async def favicon(request: Request):
    # Serve the SVG at the legacy /.ico path so clients that request it get one hop, not a 301.
    # Same one-day cache as /static/ (path is not under /static/, so middleware would leave it bare).
    return FileResponse(HERE / "static" / "favicon.svg", media_type="image/svg+xml",
                        headers={"Cache-Control": "public, max-age=86400"})


def breadcrumb_list(base: str, *crumbs: tuple[str, str]) -> dict:
    """Home → … → current page. At least two ListItems (Google BreadcrumbList)."""
    items = [{"@type": "ListItem", "position": 1, "name": "Home", "item": base + "/"}]
    for i, (name, path) in enumerate(crumbs, start=2):
        entry: dict = {"@type": "ListItem", "position": i, "name": name}
        if path:  # last crumb may omit item; Google then uses the page URL
            entry["item"] = base + path
        items.append(entry)
    return {"@context": "https://schema.org", "@type": "BreadcrumbList", "itemListElement": items}


async def pricing(request: Request):
    db.track("visit_pricing")
    return render(request, "pricing.html", faq=content.FAQ,
                  breadcrumbs=breadcrumb_list(base_url(request), ("Pricing", "/pricing")),
                  faq_jsonld=faq_page_jsonld())


async def performance(request: Request):
    perf = await run_in_threadpool(_performance)
    return render(request, "performance.html", perf=perf, columns=GRADED_COLUMN_NOTES,
                  dataset=performance_dataset(base_url(request), [d["date"] for d in perf["dates"]]),
                  breadcrumbs=breadcrumb_list(base_url(request), ("Performance", "/performance")))


def _graded_day(date: str) -> dict | None:
    """One graded date for the public day recap: every saved line, plus the day's Brier vs market."""
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
        return None
    path = db.ROOT / "data" / "predictions" / f"{date}.graded.json"
    try:
        graded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    rows = list(graded.get("rows") or [])
    if not rows:
        return None
    summary = graded.get("summary") or {}
    all_ = summary.get("all") or {}
    # Same gate as the index table: only dates with decided lines in the graded summary.
    decided = int(all_.get("decided") or 0)
    if not decided:
        return None
    totals = graded_totals(rows)
    voids = sum(1 for r in rows if str(r.get("result") or "").lower() == "void")
    return {
        "date": date,
        "rows": rows,  # every line; never drop losses
        "games": summary.get("final_games"),
        "decided": decided,
        "voids": voids,
        "brier_model": all_.get("brier_model", totals.get("brier_model")),
        "brier_market": all_.get("brier_market", totals.get("brier_market")),
    }


async def performance_day(request: Request):
    """Public per-date recap: every graded line with pre-game probability next to the result."""
    day = await run_in_threadpool(_graded_day, request.path_params["date"])
    if day is None:
        raise HTTPException(404)
    dates = [d["date"] for d in (await run_in_threadpool(_performance))["dates"]]
    idx = dates.index(day["date"]) if day["date"] in dates else -1
    # Research filter only: never drop rows from the day totals or CSV; table view can narrow by result.
    result_filter = str(request.query_params.get("result") or "").lower()
    if result_filter not in ("win", "loss", "void"):
        result_filter = ""
    shown = day["rows"] if not result_filter else [r for r in day["rows"] if (r.get("result") or "").lower() == result_filter]
    base = base_url(request)
    return render(request, "performance_day.html", day=day, shown_rows=shown, result_filter=result_filter,
                  prev_date=dates[idx - 1] if idx > 0 else None,
                  next_date=dates[idx + 1] if 0 <= idx < len(dates) - 1 else None,
                  breadcrumbs=breadcrumb_list(base, ("Performance", "/performance"),
                                             (day["date"], f"/performance/{day['date']}")),
                  dataset=performance_day_dataset(base, day["date"]))


GRADED_COLUMN_NOTES = {
    "player": "Player name",
    "prop": "Stat, side and line, for example \"points over 14.5\"",
    "sportsbook": "Venue whose price was offered",
    "odds": "Offered price in American odds",
    "implied_probability": "Probability implied by the offered price, margin included",
    "market_probability": "No-vig market consensus probability",
    "model_probability": "Probability the board published",
    "probability_method": "How the published probability was produced",
    "edge": "Published probability minus implied probability",
    "actual": "The player's number in the box score",
    "result": "win, loss or void",
    "roi": "Profit per $1 staked at the offered price; empty when void",
    "closing_probability": "Market probability at the close, when it was recorded",
    "clv": "Closing probability minus implied probability, when recorded",
}
GRADED_COLUMNS = tuple(GRADED_COLUMN_NOTES)


async def graded_csv(request: Request):
    """Every graded line for one date, as saved before tip-off and graded after. Nothing dropped or edited."""
    date = request.path_params["date"]
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
        raise HTTPException(404)
    try:
        rows = json.loads((db.ROOT / "data" / "predictions" / f"{date}.graded.json").read_text(encoding="utf-8")).get("rows") or []
    except (OSError, ValueError):
        raise HTTPException(404)
    return _graded_csv_response(request, [(date, rows)], date, with_date=False)


async def graded_csv_all(request: Request):
    """Every graded line from every graded date in one file, with its date. Same rows as the per-date files."""
    files = []
    for path in sorted((db.ROOT / "data" / "predictions").glob("????-??-??.graded.json")):
        try:
            files.append((path.name[:10], json.loads(path.read_text(encoding="utf-8")).get("rows") or []))
        except (OSError, ValueError):
            continue
    return _graded_csv_response(request, files, "all-dates", with_date=True)


def _graded_csv_response(request: Request, files: list[tuple[str, list]], name: str, with_date: bool) -> Response:
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow((("date",) if with_date else ()) + GRADED_COLUMNS)
    for date, rows in files:
        for r in rows:
            writer.writerow(([date] if with_date else []) +
                            ["" if r.get(c) is None else csv_cell(r[c]) if isinstance(r[c], str) else r[c] for c in GRADED_COLUMNS])
    # UTF-8 BOM so Excel on Windows opens the file as UTF-8 instead of a legacy code page.
    body = ("\ufeff" + out.getvalue()).encode("utf-8")
    # no-cache: keep a copy but ask every time, so a regraded file is never served stale; unchanged answers are a bodiless 304.
    headers = {"ETag": f'"{hashlib.sha256(body).hexdigest()[:32]}"', "Cache-Control": "no-cache"}
    if headers["ETag"] in [t.strip().removeprefix("W/") for t in request.headers.get("if-none-match", "").split(",")]:
        return Response(status_code=304, headers=headers)
    return Response(body, media_type="text/csv; charset=utf-8",
                    headers=headers | {"Content-Disposition": f'attachment; filename="true-prob-ai-graded-{name}.csv"'})


# Search-result summaries of what each page covers (its headings), not legal text; the pages themselves are in content.py.
LEGAL_DESCRIPTIONS = {
    "terms": "The terms for using True Prob AI, an NBA player-prop research tool for adults 21+.",
    "privacy": "What True Prob AI collects (account, usage, billing and technical data), how it is used, who it is shared with and how long it is kept.",
    "risk": "Read this before relying on True Prob AI: what its probabilities can and cannot tell you.",
    "subscription": "True Prob AI plans and credits, automatic renewal, how to cancel online, plan changes and failed payments.",
    "refunds": "When True Prob AI refunds a first payment, a renewal or a service problem, and how refunds are paid.",
    "acceptable-use": "What you may and may not do with True Prob AI and its data.",
    "contact": "How to reach True Prob AI support, billing help, privacy requests and responsible-gambling help (1-800-GAMBLER).",
}


async def legal(request: Request):
    slug = request.path_params["slug"]
    page = content.LEGAL.get(slug)
    if page is None:
        raise HTTPException(404)
    support = os.environ.get("SUPPORT_EMAIL") or "support@example.com"
    base = base_url(request)
    return render(request, "legal.html", page=page, pages=content.LEGAL, description=LEGAL_DESCRIPTIONS.get(slug),
                  body=_md.render(page["body"].replace("{support_email}", support)),
                  breadcrumbs=breadcrumb_list(base, (page["title"], f"/legal/{slug}")))


async def healthz(request: Request):
    """200 when the database answers; 503 (so the host stops routing here) when it does not."""
    # Ops JSON, not a public page: noindex even on 200 (robots.txt also Disallows /healthz).
    headers = {"Cache-Control": "no-store", "X-Robots-Tag": "noindex"}
    try:
        db.query("SELECT 1")
    except Exception:
        logger.exception("Health check: database unavailable")
        return JSONResponse({"ok": False, "database": "unavailable"}, 503, headers=headers)
    return JSONResponse({"ok": True, "database": "ok", "jobs": jobs.health()}, headers=headers)


async def internal_board_refresh(request: Request):
    """
    Secret-gated board rebuild for an external cron (Render cron has no shared disk).
    Requires BOARD_REFRESH_SECRET and Authorization: Bearer <secret>. Free odds only.
    """
    expected = os.environ.get("BOARD_REFRESH_SECRET") or ""
    auth = request.headers.get("authorization") or ""
    token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    if not expected or not token or not secrets.compare_digest(token, expected):
        return JSONResponse({"ok": False, "error": "unauthorized"}, 401, headers={"Cache-Control": "no-store"})
    if not db.flag("scan"):
        return JSONResponse({"ok": False, "status": "disabled", "error": "scan flag off"}, 503,
                            headers={"Cache-Control": "no-store"})
    force = False
    if (request.headers.get("content-type") or "").startswith("application/json"):
        try:
            body = await request.json()
            force = bool((body or {}).get("force"))
        except Exception:
            force = False
    result = await run_in_threadpool(jobs.refresh_board, force=force)
    code = 200 if result.get("status") in {"ok", "skipped", "busy"} else 500
    return JSONResponse({"ok": code == 200, **result}, code, headers={"Cache-Control": "no-store"})


async def robots(request: Request):
    # /reset and /verify are capability-URL paths (token in the query). List the path, not tokens.
    # Auth forms are already noindex; Disallow also keeps crawlers off sign-in/up/recovery.
    # /internal is the secret board-refresh ping — not for indexing even without a token.
    return PlainTextResponse(f"User-agent: *\nDisallow: /app\nDisallow: /admin\nDisallow: /billing\n"
                             f"Disallow: /internal\nDisallow: /stripe\nDisallow: /healthz\n"
                             f"Disallow: /login\nDisallow: /register\nDisallow: /forgot\n"
                             f"Disallow: /reset\nDisallow: /verify\n"
                             f"Sitemap: {base_url(request)}/sitemap.xml\n")


async def security_txt(request: Request):
    """RFC 9116 contact file. Absent until SUPPORT_EMAIL is set: a placeholder address must never be advertised."""
    contact = os.environ.get("SUPPORT_EMAIL")
    if not contact:
        raise HTTPException(404)
    # Rolling expiry, under the RFC's recommended year; it stays true only while SUPPORT_EMAIL is a monitored inbox.
    expires = time.strftime("%Y-%m-%dT00:00:00Z", time.gmtime(time.time() + 180 * 86400))
    return PlainTextResponse(f"Contact: mailto:{contact}\nExpires: {expires}\nPreferred-Languages: en\n"
                             f"Canonical: {base_url(request)}/.well-known/security.txt\n")


def performance_lastmod() -> str | None:
    """The day /performance last got new numbers: the newest graded board or slope fit. None if unknown."""
    days = [p.name[:10] for p in (db.ROOT / "data" / "predictions").glob("????-??-??.graded.json")]
    try:
        days.append(str(json.loads((db.ROOT / "data" / "models" / "market_slope.json").read_text(encoding="utf-8"))["fitted_at"])[:10])
    except (OSError, ValueError, KeyError):
        pass
    days = [d for d in days if re.fullmatch(r"\d{4}-\d{2}-\d{2}", d)]
    return max(days) if days else None


def legal_lastmod() -> str | None:
    """ISO date from content._UPDATED (e.g. 'November 15, 2026' → '2026-11-15'). None if unparseable."""
    try:
        return datetime.strptime(content._UPDATED, "%B %d, %Y").date().isoformat()
    except (TypeError, ValueError):
        return None


async def sitemap(request: Request):
    # lastmod only where the date is real; Google ignores a sitemap whose dates are not.
    legal_day = legal_lastmod()
    urls = [("/", None), ("/pricing", None), ("/performance", performance_lastmod())] + [
        (f"/legal/{s}", legal_day) for s in content.LEGAL]
    # Public day recaps: one URL per graded date the index links to (summary only; skip huge row loads).
    # lastmod is the graded file's mtime (UTC day), so a regrade bumps the sitemap date.
    for path in sorted((db.ROOT / "data" / "predictions").glob("????-??-??.graded.json")):
        day = path.name[:10]
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
            continue
        try:
            decided = ((json.loads(path.read_text(encoding="utf-8")).get("summary") or {}).get("all") or {}).get("decided")
            mod = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).date().isoformat()
        except (OSError, ValueError):
            continue
        if decided:
            urls.append((f"/performance/{day}", mod))
    body = "".join(f"<url><loc>{base_url(request)}{u}</loc>{f'<lastmod>{d}</lastmod>' if d else ''}</url>" for u, d in urls)
    return Response(f'<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{body}</urlset>',
                    media_type="application/xml")


# ---------------------------------------------------------------------------
# Accounts
# ---------------------------------------------------------------------------

def _sign_in(request: Request, user) -> None:
    csrf = request.session.get("csrf")
    request.session.clear()  # new session on login (no fixation)
    request.session.update(uid=user["id"], sv=user["session_version"], csrf=csrf or secrets.token_urlsafe(24),
                           seen=time.time())


def _send_verification(request: Request, user) -> str:
    link = f"{base_url(request)}/verify?token={db.make_token(user['id'], 'verify', 3 * 86400)}"
    mailer.send(user["email"], "Confirm your email for True Prob AI",
                f"Welcome to True Prob AI.\n\nConfirm your email address to start using your {db.PLANS['free']['credits']} free credits:\n{link}\n\n"
                "The link works once and expires in 3 days. If you did not create this account, ignore this email.")
    return link


def _send_password_notice(request: Request, user) -> None:
    support = os.environ.get("SUPPORT_EMAIL")
    mailer.send(user["email"], "Your True Prob AI password was changed",
                f"The password for your True Prob AI account was changed on {when(time.time())}. "
                "Other devices signed in to it were signed out.\n\n"
                f"If this was not you, choose a new password now at {base_url(request)}/forgot"
                + (f" and write to {support}." if support else "."))


async def register(request: Request):
    if request.method == "GET":
        if current_user(request):
            return RedirectResponse("/app", 303)
        return render(request, "auth.html", mode="register", regions=content.REGIONS)
    form = await checked_form(request)
    email, password = str(form.get("email") or "").strip().lower(), str(form.get("password") or "")
    region = str(form.get("region") or "")
    error = None
    if not EMAIL_RE.match(email):
        error = "Enter a valid email address."
    elif weak := passwords.problem(password, email):
        error = weak
    elif form.get("age") != "yes" or form.get("terms") != "yes":
        error = "You must be 21 or older and accept the terms to create an account."
    elif region not in content.REGIONS:
        error = "Choose where you live."
    elif region in content.blocked_regions():
        error = "True Prob AI is not available where you live."
    if error:
        return render(request, "auth.html", 400, mode="register", regions=content.REGIONS, error=error, email=email, region=region)
    # Counts only sign-ups that pass validation, so typos never lock anyone out.
    if limited(request, "register", 5, 3600):
        raise too_many("Too many sign-ups from this network. Try again in an hour.", 3600)
    uid = db.create_user(email, password, region)
    if uid is None:
        return render(request, "auth.html", 400, mode="register", regions=content.REGIONS, email=email, region=region,
                      error="An account with that email already exists. Sign in instead.")
    user = db.get_user(uid)
    link = _send_verification(request, user)
    _sign_in(request, user)
    db.track("registered", uid)
    db.audit(uid, "user.register")
    if not mailer.configured() and not PRODUCTION:
        request.session["dev_verify"] = link  # local development has no mail server
    flash(request, f"Account created. Confirm the link we sent to {email} (check spam if it is missing).")
    return RedirectResponse("/app", 303)


def _safe_next(raw: str | None) -> str:
    nxt = (raw or "/app").strip() or "/app"
    return nxt if nxt.startswith("/") and not nxt.startswith("//") else "/app"


async def login(request: Request):
    if request.method == "GET":
        nxt = _safe_next(request.query_params.get("next"))
        if current_user(request):
            return RedirectResponse(nxt, 303)
        return render(request, "auth.html", mode="login", next=nxt)
    form = await checked_form(request)
    # Prefer the hidden field so a POST to /login (no query) still returns to the right page.
    nxt = _safe_next(str(form.get("next") or "") or request.query_params.get("next"))
    if limited(request, "login", 10, 600):
        raise too_many("Too many sign-in attempts. Wait ten minutes and try again.", 600)
    email = str(form.get("email") or "").strip().lower()
    # Per account as well as per network, so spreading guesses over many addresses does not help.
    if _over(f"login-account:{email}", 10, 900):
        raise too_many("Too many sign-in attempts. Wait fifteen minutes and try again, or reset your password.", 900)
    user = db.get_user(email=email)
    if not _password_matches(user, str(form.get("password") or "")):
        db.audit(user["id"] if user else None, "login.failed")
        return render(request, "auth.html", 400, mode="login", next=nxt, email=email, error="That email and password do not match.")
    if db.needs_rehash(user["pw_hash"]):
        db.update_user(user["id"], pw_hash=db.hash_password(str(form.get("password") or "")))
    if email in db.admin_emails() and not user["is_admin"]:
        db.update_user(user["id"], is_admin=1)
        user = db.get_user(user["id"])
    _sign_in(request, user)
    db.audit(user["id"], "login.ok")
    return RedirectResponse(nxt, 303)


async def logout(request: Request):
    await checked_form(request)
    request.session.clear()
    # Not "cookies" (would also clear sibling subdomains) or "storage" (holds only the theme choice).
    return RedirectResponse("/", 303, headers={"Clear-Site-Data": '"cache"'})


async def verify(request: Request):
    token = request.query_params.get("token", "")
    uid = db.use_token(token, "verify")
    if uid is None:
        user = current_user(request)
        # Opened twice, or a mail scanner opened it first: the address is confirmed, so say so instead of an error.
        owner = db.get_user(db.token_owner(token, "verify")) or user
        if owner and owner["verified_at"]:
            flash(request, "Your email address is already confirmed." + ("" if user else " Sign in to continue."))
            return RedirectResponse("/app" if user else "/login", 303)
        flash(request, "That confirmation link is invalid or was already used. Send a new one from Account.", "warn")
        return RedirectResponse("/app/account" if user else "/login", 303)
    db.update_user(uid, verified_at=time.time())
    request.session.pop("dev_verify", None)
    db.track("verified", uid)
    flash(request, "Email confirmed. Your credits are ready to use.")
    return RedirectResponse("/app" if current_user(request) else "/login", 303)


async def resend(request: Request):
    await checked_form(request)
    user, redirect = need_user(request)
    if redirect:
        return redirect
    if limited(request, "resend", 3, 3600):
        raise too_many("A confirmation email was sent recently. Check your inbox and spam folder.", 3600)
    if not user["verified_at"]:
        link = _send_verification(request, user)
        if not mailer.configured() and not PRODUCTION:
            request.session["dev_verify"] = link
    flash(request, "Confirmation email sent.")
    return RedirectResponse("/app/account", 303)


async def forgot(request: Request):
    if request.method == "GET":
        if current_user(request):
            return RedirectResponse("/app", 303)
        return render(request, "auth.html", mode="forgot")
    form = await checked_form(request)
    if limited(request, "forgot", 5, 3600):
        raise too_many("Too many reset requests. Try again in an hour.", 3600)
    user = db.get_user(email=str(form.get("email") or ""))
    dev_link = None
    # Per account too, so requests from many networks cannot flood one inbox; the page reads the same either way.
    if user and not _over(f"forgot-account:{user['id']}", 3, 3600):
        link = f"{base_url(request)}/reset?token={db.make_token(user['id'], 'reset', 3600)}"
        mailer.send(user["email"], "Reset your True Prob AI password",
                    f"Use this link to choose a new password. It works once and expires in one hour:\n{link}\n\n"
                    "If you did not ask for this, ignore this email; your password stays the same.")
        if not mailer.configured() and not PRODUCTION:
            dev_link = link
    # Same answer whether or not the account exists.
    return render(request, "auth.html", mode="forgot", sent=True, dev_link=dev_link)


async def reset(request: Request):
    if request.method == "GET":
        return render(request, "auth.html", mode="reset", token=request.query_params.get("token", ""))
    form = await checked_form(request)
    password, password2, token = str(form.get("password") or ""), str(form.get("password2") or ""), str(form.get("token") or "")
    if password != password2:
        return render(request, "auth.html", 400, mode="reset", token=token, error="Those two passwords do not match.")
    if weak := passwords.problem(password):
        return render(request, "auth.html", 400, mode="reset", token=token, error=weak)
    uid = db.use_token(token, "reset")
    if uid is None:
        return render(request, "auth.html", 400, mode="forgot", error="That reset link is invalid or expired. Request a new one.")
    user = db.get_user(uid)
    if weak := passwords.problem(password, user["email"]):
        # The token is spent by now, so hand out a fresh one rather than make them request another email.
        return render(request, "auth.html", 400, mode="reset", error=weak, token=db.make_token(uid, "reset", 3600))
    # A new session version signs out every existing session.
    db.update_user(uid, pw_hash=db.hash_password(password), session_version=user["session_version"] + 1)
    db.void_tokens(uid, "reset")
    db.audit(uid, "password.reset")
    _send_password_notice(request, user)
    flash(request, "Password changed. Sign in with the new one.")
    return RedirectResponse("/login", 303)


# ---------------------------------------------------------------------------
# App: dashboard, explorer, arbitrage, advisor
# ---------------------------------------------------------------------------

def _shortlist_rows(rows: list[dict], prefs: dict) -> list[dict]:
    """Apply saved research preferences to a board. Empty filters are skipped; no hit-count ranking."""
    stats = set(prefs.get("stats") or [])
    teams = {t.upper() for t in (prefs.get("teams") or [])}
    min_edge = prefs.get("min_edge")
    threshold = None if min_edge is None else float(min_edge) / 100.0
    if not stats and not teams and threshold is None:
        return []
    out = []
    for r in rows:
        if stats and r.get("prop") not in stats:
            continue
        if teams and str(r.get("team") or "").upper() not in teams:
            continue
        if threshold is not None and float(r.get("edge") or 0) < threshold:
            continue
        out.append(r)
    return sorted(out, key=lambda r: (-float(r.get("edge") or 0), r.get("player") or ""))


async def dashboard(request: Request):
    user, redirect = need_user(request)
    if redirect:
        return redirect
    board, arb = jobs.load_board(), jobs.load_arb()
    has_lines = jobs.has_priced_lines(board)
    slate = jobs.today().isoformat()
    unlocked = db.is_unlocked(user["id"], "board", slate)
    mine = {r["ref"].split(":", 1)[1] for r in db.query(
        "SELECT ref FROM unlocks WHERE user_id=? AND kind='prop' AND ref LIKE ?", (user["id"], f"{slate}:%"))}
    watch = db.query("SELECT * FROM watchlist WHERE user_id=? ORDER BY created_at DESC LIMIT ?", (user["id"], WATCH_LIMIT))
    watched = {w["key"] for w in watch}
    hits = [r for r in (board or {}).get("rows", []) if r["player"].lower() in watched] if has_lines else []
    prefs = db.get_preferences(user["id"])
    shortlist = _shortlist_rows((board or {}).get("rows", []), prefs) if has_lines else []
    perf = await run_in_threadpool(_performance)
    opened = bool(db.query("SELECT 1 FROM unlocks WHERE user_id=? LIMIT 1", (user["id"],)))
    # Empty slates never charge: do not nudge a first paid open until lines exist.
    open_step = (("Open your first line or today's board", opened, "/app/explorer") if has_lines else
                 ("Check today's board once lines are posted (empty slates are free)", opened, "/app/explorer"))
    steps = [("Confirm your email", bool(user["verified_at"]), "/app/account"),
             open_step,
             ("Watch a player from any line's page", bool(watch), "/app/explorer"),
             ("Save research preferences", bool(prefs.get("updated_at")), "/app/account#preferences")]
    prefs_query = _prefs_query(prefs)
    return render(request, "dashboard.html", user=user, board=board, has_lines=has_lines, arb=arb, watch=watch,
                  watch_hits=hits[:WATCH_SHOWN],
                  watch_total=len(hits), prefs=prefs, prefs_query=prefs_query,
                  shortlist=shortlist[:WATCH_SHOWN], shortlist_total=len(shortlist),
                  unlocked=unlocked, mine=mine,
                  steps=None if all(done for _, done, _ in steps) else steps,
                  history=db.history(user["id"], 8), perf_dates=perf["dates"][-3:],
                  runs=db.query("SELECT id, slate, status, created_at FROM advisor_runs WHERE user_id=? ORDER BY id DESC LIMIT 5", (user["id"],)),
                  dev_verify=request.session.get("dev_verify"))


def _filter_rows(rows: list[dict], q, watched: set[str] | None = None) -> list[dict]:
    text, prop, sort = (q.get("q") or "").strip().lower(), q.get("prop") or "", q.get("sort") or "edge"
    # Space-separated tokens: any token may match player or team so "ATL BOS" from Apply preferences works.
    tokens = [t for t in text.split() if t]
    try:
        lo, hi = int(q.get("min_odds") or -100000), int(q.get("max_odds") or 100000)
    except ValueError:
        lo, hi = -100000, 100000
    try:
        min_edge = float(q["min_edge"]) / 100.0 if q.get("min_edge") not in (None, "") else None
    except (TypeError, ValueError):
        min_edge = None
    watched = watched or set()

    def _text_hit(r: dict) -> bool:
        if not tokens:
            return True
        hay = f"{r.get('player') or ''} {r.get('team') or ''}".lower()
        return any(t in hay for t in tokens)

    out = [r for r in rows if _text_hit(r)
           and (not prop or r["prop"] == prop) and lo <= r["odds"] <= hi
           and (q.get("backed") != "1" or (r["model_agrees"] and r["weight"] > 0))
           and (q.get("watch") != "1" or r["player"].lower() in watched)
           and (min_edge is None or float(r.get("edge") or 0) >= min_edge)]
    key = {"edge": lambda r: -r["edge"], "player": lambda r: (r["player"], r["prop"], r["line"]),
           "price": lambda r: r["odds"]}.get(sort, lambda r: -r["edge"])
    return sorted(out, key=key)


async def explorer(request: Request):
    user, redirect = need_user(request)
    if redirect:
        return redirect
    job = jobs.ensure_board() if user["verified_at"] else jobs.status("board")
    board = jobs.load_board()
    has_lines = jobs.has_priced_lines(board)
    slate = jobs.today().isoformat()
    unlocked = db.is_unlocked(user["id"], "board", slate)
    watch = db.query("SELECT * FROM watchlist WHERE user_id=? ORDER BY created_at DESC LIMIT ?", (user["id"], WATCH_LIMIT))
    watched = {w["key"] for w in watch}
    params = dict(request.query_params)
    if not unlocked:  # gap size and model backing are what customers pay for: no sorting or filtering by them
        params.pop("backed", None)
        params.pop("min_edge", None)
        if params.get("sort", "edge") == "edge":
            params["sort"] = "player"
    if not watched:  # do not keep a watchlist filter that would empty the board for no reason
        params.pop("watch", None)
    try:
        if int(params["min_odds"]) > int(params["max_odds"]):  # "from 200 to -200" means the same range
            params["min_odds"], params["max_odds"] = params["max_odds"], params["min_odds"]
    except (KeyError, ValueError):
        pass
    rows = _filter_rows((board or {}).get("rows", []), params, watched=watched) if has_lines else []
    filtered = any(params.get(k) for k in ("q", "prop", "min_odds", "max_odds", "min_edge", "backed", "watch", "view"))
    mine = {r["ref"].split(":", 1)[1] for r in db.query(
        "SELECT ref FROM unlocks WHERE user_id=? AND kind='prop' AND ref LIKE ?", (user["id"], f"{slate}:%"))}
    # Line links carry this so "Back to the explorer" restores the same shortlist.
    explorer_here = "/app/explorer"
    if request.url.query:
        explorer_here = f"/app/explorer?{request.url.query}"
    team_groups = _team_groups(rows[:400]) if params.get("view") == "team" else None
    prefs = db.get_preferences(user["id"])
    refresh = jobs.load_refresh_status(slate) if not has_lines else None
    return render(request, "explorer.html", user=user, board=board, has_lines=has_lines, job=job, slate=slate,
                  unlocked=unlocked, rows=rows[:400],
                  total=len(rows), mine=mine, q=params, filtered=filtered, explorer_here=explorer_here, watch=watch,
                  team_groups=team_groups, prefs=prefs, prefs_query=_prefs_query(prefs),
                  refresh=refresh,
                  props=sorted({r["prop"] for r in (board or {}).get("rows", [])}))


def _prefs_query(prefs: dict) -> str:
    """Explorer query string from saved preferences (first market only; teams go in the search box)."""
    parts = []
    if prefs.get("stats"):
        parts.append(("prop", prefs["stats"][0]))
    if prefs.get("teams"):
        parts.append(("q", " ".join(prefs["teams"][:5])))
    if prefs.get("min_edge") is not None:
        parts.append(("min_edge", f"{float(prefs['min_edge']):g}"))
    if not parts:
        return ""
    return urlencode(parts)


def _team_groups(rows: list[dict]) -> list[tuple[str, list[dict]]]:
    """Group explorer rows by team for the research team view. Order teams by name; no hit counts."""
    by: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        by[str(r.get("team") or "—")].append(r)
    return sorted(by.items(), key=lambda kv: kv[0])


def _safe_explorer_path(value: str | None, default: str = "/app/explorer") -> str:
    """Only /app/explorer or /app/explorer?... — never an open redirect."""
    path = str(value or default)
    if path == "/app/explorer" or (path.startswith("/app/explorer?") and "://" not in path and "\\" not in path):
        return path
    return default


def _explorer_back(form) -> str:
    """Return path after unlocking the board: keep filters when the form sent a safe /app/explorer URL."""
    return _safe_explorer_path(form.get("back"))


async def unlock_board(request: Request):
    form = await checked_form(request)
    user, redirect = need_user(request, verified=True)
    if redirect:
        return redirect
    back = _explorer_back(form)
    slate = jobs.today().isoformat()
    # Never charge for a missing board or a snapshot with 0 lines (UI, API or direct POST).
    if not jobs.has_priced_lines(jobs.load_board(slate)):
        flash(request, "No lines posted yet for this slate. Nothing was charged.", "warn")
        return RedirectResponse(back, 303)
    result = db.spend(user["id"], "board", slate, f"Full board for {slate}")
    if result == "insufficient":
        db.track("limit_hit", user["id"])
        return RedirectResponse("/pricing?need=board", 303)
    if result == "ok":
        db.track("board_unlocked", user["id"])
    receipt(request, user, result, "board", f"today's full board ({slate})")
    return RedirectResponse(back, 303)


def _find_prop(pid: str):
    board = jobs.load_board()
    row = next((r for r in (board or {}).get("rows", []) if r["id"] == pid), None)
    return board, row


async def prop_detail(request: Request):
    user, redirect = need_user(request)
    if redirect:
        return redirect
    board, row = _find_prop(request.path_params["pid"])
    if row is None:
        raise HTTPException(404, "That line is no longer on today's board.")
    slate = board["slate"]
    open_ = db.is_unlocked(user["id"], "board", slate) or db.is_unlocked(user["id"], "prop", f"{slate}:{row['id']}")
    other = next((r for r in board["rows"] if r["player"] == row["player"] and r["prop"] == row["prop"]
                  and r["line"] == row["line"] and r["side"] != row["side"]), None)
    watching = bool(db.query("SELECT 1 FROM watchlist WHERE user_id=? AND key=?", (user["id"], row["player"].lower())))
    back = _safe_explorer_path(request.query_params.get("from"))
    return render(request, "prop.html", user=user, board=board, r=row, open=open_, other=other if open_ else None,
                  watching=watching, back=back)


async def unlock_prop(request: Request):
    form = await checked_form(request)
    user, redirect = need_user(request, verified=True)
    if redirect:
        return redirect
    board, row = _find_prop(request.path_params["pid"])
    # Missing or empty slate: never spend. Flash (not 404) so "Nothing was charged" is visible —
    # on_error replaces 404 detail with a generic address message.
    if row is None:
        flash(request, "That line is no longer on today's board. Nothing was charged.", "warn")
        return RedirectResponse(_safe_explorer_path(form.get("from")), 303)
    back = _safe_explorer_path(form.get("from"))
    result = db.spend(user["id"], "prop", f"{board['slate']}:{row['id']}",
                      f"Analysis: {row['player']} {row['prop']} {row['side']} {row['line']:g}")
    if result == "insufficient":
        db.track("limit_hit", user["id"])
        return RedirectResponse("/pricing?need=prop", 303)
    if result == "ok":
        db.track("prop_unlocked", user["id"])
    receipt(request, user, result, "prop", f"{row['player']} {row['prop']} {row['side']} {row['line']:g}")
    # Keep the explorer shortlist on the line page after unlock.
    dest = f"/app/prop/{row['id']}"
    if back != "/app/explorer":
        dest = f"{dest}?{urlencode({'from': back})}"
    return RedirectResponse(dest, 303)


WATCH_LIMIT = 50
WATCH_SHOWN = 12  # lines from watched players listed on the Overview


async def watch(request: Request):
    form = await checked_form(request)
    user, redirect = need_user(request)
    if redirect:
        return redirect
    label = str(form.get("player") or "").strip()[:80]
    if label:
        if form.get("remove"):
            db.execute("DELETE FROM watchlist WHERE user_id=? AND key=?", (user["id"], label.lower()))
            flash(request, f"Stopped watching {label}.")
        elif len(db.query("SELECT 1 FROM watchlist WHERE user_id=?", (user["id"],))) < WATCH_LIMIT:
            db.execute("INSERT OR IGNORE INTO watchlist VALUES (?,?,?,?)", (user["id"], label.lower(), label, time.time()))
            flash(request, f"Watching {label}. Their lines on today's board are listed on your Overview.")
        else:
            flash(request, f"Your watchlist is full ({WATCH_LIMIT} players). Remove someone on your Overview first.", "warn")
    back = str(form.get("back") or "/app")
    return RedirectResponse(back if back.startswith("/app") else "/app", 303)


async def arbitrage(request: Request):
    user, redirect = need_user(request)
    if redirect:
        return redirect
    if not db.flag("arbitrage"):
        return render(request, "arbitrage.html", user=user, off=True)
    job = jobs.ensure_arb() if user["verified_at"] else jobs.status("arbitrage")
    arb = jobs.load_arb()
    return render(request, "arbitrage.html", user=user, arb=arb, job=job,
                  unlocked=db.is_unlocked(user["id"], "arbitrage", jobs.today().isoformat()))


async def unlock_arb(request: Request):
    await checked_form(request)
    user, redirect = need_user(request, verified=True)
    if redirect:
        return redirect
    if jobs.load_arb() is None or not db.flag("arbitrage"):
        flash(request, "The scan has not finished yet. Nothing was charged.", "warn")
        return RedirectResponse("/app/arbitrage", 303)
    result = db.spend(user["id"], "arbitrage", jobs.today().isoformat(), "Arbitrage terminal for today")
    if result == "insufficient":
        db.track("limit_hit", user["id"])
        return RedirectResponse("/pricing?need=arbitrage", 303)
    if result == "ok":
        db.track("arbitrage_unlocked", user["id"])
    receipt(request, user, result, "arbitrage", "today's arbitrage terminal")
    return RedirectResponse("/app/arbitrage", 303)


async def advisor(request: Request):
    user, redirect = need_user(request)
    if redirect:
        return redirect
    board = jobs.load_board()
    jobs.reap_advisor_runs(user["id"])
    runs = db.query("SELECT * FROM advisor_runs WHERE user_id=? ORDER BY id DESC LIMIT 10", (user["id"],))
    return render(request, "advisor.html", user=user, board=board, has_lines=jobs.has_priced_lines(board),
                  runs=runs, bands=ADVISOR_BANDS, run=None,
                  ai_ready=bool(os.environ.get("OPENAI_API_KEY")), stale=jobs.board_is_stale(board))


async def advisor_run(request: Request):
    form = await checked_form(request)
    user, redirect = need_user(request, verified=True)
    if redirect:
        return redirect
    if not db.flag("advisor") or not os.environ.get("OPENAI_API_KEY"):
        flash(request, "The AI Advisor is switched off right now. Nothing was charged.", "warn")
        return RedirectResponse("/app/advisor", 303)
    if limited(request, "advisor", 6, 600):
        raise too_many("That is a lot of analyses in a short time. Wait a few minutes.", 600)
    board = jobs.load_board()
    band = ADVISOR_BANDS.get(str(form.get("band")), ADVISOR_BANDS["balanced"])
    if not jobs.has_priced_lines(board):
        flash(request, "No lines posted yet for this slate. Nothing was charged.", "warn")
        return RedirectResponse("/app/advisor", 303)
    busy = await run_in_threadpool(jobs.running_advisor, user["id"])
    if busy:
        flash(request, "Your previous analysis is still being written. Nothing was charged.")
        return RedirectResponse(f"/app/advisor/{busy}", 303)
    if db.balance(user["id"]) < db.COSTS["advisor"]:
        db.track("limit_hit", user["id"])
        return RedirectResponse("/pricing?need=advisor", 303)
    run_id = await run_in_threadpool(jobs.start_advisor, user["id"], board["slate"], band[0], band[1])
    if run_id is None:
        flash(request, "The analysis could not start. Nothing was charged.", "warn")
        return RedirectResponse("/app/advisor", 303)
    db.track("advisor_run", user["id"])
    receipt(request, user, "ok", "advisor", "an AI Advisor analysis (refunded automatically if it fails)")
    return RedirectResponse(f"/app/advisor/{run_id}", 303)


async def advisor_view(request: Request):
    user, redirect = need_user(request)
    if redirect:
        return redirect
    jobs.reap_advisor_runs(user["id"])
    rows = db.query("SELECT * FROM advisor_runs WHERE id=? AND user_id=?", (request.path_params["run_id"], user["id"]))
    if not rows:
        raise HTTPException(404)
    run = rows[0]
    body = _md.render(run["body"]) if run["status"] == "done" else ""
    return render(request, "advisor.html", user=user, board=jobs.load_board(), runs=[], bands=ADVISOR_BANDS, run=run, body=body,
                  ai_ready=True)


# ---------------------------------------------------------------------------
# Account and billing
# ---------------------------------------------------------------------------

async def account(request: Request):
    user, redirect = need_user(request)
    if redirect:
        return redirect
    if request.query_params.get("checkout") == "done":
        # OddsJam-style surprise renewals: say up front that paid plans renew until cancel in-app.
        flash(request, "Thanks. Your plan and credits appear here as soon as the payment is confirmed "
              "(usually within a minute). Paid plans renew monthly until you cancel in Account > Cancel or change plan.")
        return RedirectResponse("/app/account", 303)
    if request.query_params.get("portal") == "back":
        # Competitor cancel threads: customers leave the portal unsure what changed.
        flash(request, "Back from billing. If you cancelled, we email a confirmation and Account shows the "
              "paid-through date. Other plan or card changes appear here once Stripe confirms them.")
        return RedirectResponse("/app/account", 303)
    security = db.query(f"SELECT action, at FROM audit WHERE actor_id=? AND action IN ({','.join('?' * len(SECURITY_EVENTS))}) "
                        "ORDER BY id DESC LIMIT 10", (user["id"], *SECURITY_EVENTS))
    history, after = [], db.balance(user["id"])
    for h in db.history(user["id"], 100):  # newest first, so walk the balance backwards from today's
        history.append((h, after))
        after -= h["delta"]
    # Free-plan grant alone is not a charge; nudge until the first spend (same idea as Overview).
    charged = any(h["delta"] < 0 for h, _ in history)
    return render(request, "account.html", user=user, history=history, charged=charged, usage=db.period_usage(user),
                  prefs=db.get_preferences(user["id"]), pref_stats=db.PREF_STATS,
                  security=[(SECURITY_EVENTS[s["action"]], s["at"]) for s in security],
                  dev_verify=request.session.get("dev_verify"))


async def save_preferences(request: Request):
    form = await checked_form(request)
    user, redirect = need_user(request)
    if redirect:
        return redirect
    if form.get("clear"):
        db.set_preferences(user["id"], stats=[], teams=[], min_edge=None)
        flash(request, "Research preferences cleared. Overview will not build a shortlist until you save filters again.")
        return RedirectResponse("/app/account#preferences", 303)
    stats = form.getlist("stats") if hasattr(form, "getlist") else ([form.get("stats")] if form.get("stats") else [])
    stats = [str(s) for s in stats if s]
    teams = [t.strip() for t in str(form.get("teams") or "").split(",") if t.strip()]
    raw_edge = str(form.get("min_edge") or "").strip()
    try:
        min_edge = float(raw_edge) if raw_edge else None
    except ValueError:
        flash(request, "Minimum gap must be a number of probability points.", "warn")
        return RedirectResponse("/app/account#preferences", 303)
    db.set_preferences(user["id"], stats=stats, teams=teams, min_edge=min_edge)
    flash(request, "Research preferences saved. Your Overview shortlist uses them on today's board.")
    return RedirectResponse("/app/account#preferences", 303)


SECURITY_EVENTS = {"login.ok": "Signed in", "login.failed": "Sign-in with a wrong password", "password.change": "Password changed",
                   "password.reset": "Password reset from an email link", "sessions.revoke_others": "Other devices signed out",
                   "user.register": "Account created", "reauth.failed": "Wrong password entered on this page"}


def csv_cell(text: str) -> str:
    """Text a spreadsheet will not run as a formula (OWASP CSV injection)."""
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def _account_csv_response(request: Request, body: str, filename: str) -> Response:
    """UTF-8 BOM CSV with ETag: unchanged re-downloads are a bodiless 304. Cache-Control stays no-store via middleware."""
    raw = ("\ufeff" + body).encode("utf-8")
    etag = f'"{hashlib.sha256(raw).hexdigest()[:32]}"'
    if etag in [t.strip().removeprefix("W/") for t in request.headers.get("if-none-match", "").split(",")]:
        return Response(status_code=304, headers={"ETag": etag})
    return Response(raw, media_type="text/csv; charset=utf-8",
                    headers={"ETag": etag, "Content-Disposition": f'attachment; filename="{filename}"'})


async def history_csv(request: Request):
    user, redirect = need_user(request)
    if redirect:
        return redirect
    out, running = io.StringIO(), 0
    writer = csv.writer(out)
    writer.writerow(["When (UTC)", "What", "Credits", "Balance after"])
    for h in db.query("SELECT * FROM ledger WHERE user_id=? ORDER BY id", (user["id"],)):
        running += h["delta"]
        writer.writerow([time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(h["created_at"])), csv_cell(h["reason"]), h["delta"], running])
    return _account_csv_response(request, out.getvalue(), "true-prob-ai-credits.csv")


async def watchlist_csv(request: Request):
    """The customer's watched player names only — not today's board prices (provider permission open)."""
    user, redirect = need_user(request)
    if redirect:
        return redirect
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["Player", "Added (UTC)"])
    for w in db.query("SELECT label, created_at FROM watchlist WHERE user_id=? ORDER BY created_at", (user["id"],)):
        writer.writerow([csv_cell(w["label"]), time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(w["created_at"]))])
    return _account_csv_response(request, out.getvalue(), "true-prob-ai-watchlist.csv")


async def shortlist_csv(request: Request):
    """Today's preference-matched lines for offline research. Gap stays Locked until the board or line is opened."""
    user, redirect = need_user(request)
    if redirect:
        return redirect
    board = jobs.load_board()
    prefs = db.get_preferences(user["id"])
    rows = _shortlist_rows((board or {}).get("rows", []), prefs)
    slate = jobs.today().isoformat()
    unlocked = db.is_unlocked(user["id"], "board", slate)
    mine = {r["ref"].split(":", 1)[1] for r in db.query(
        "SELECT ref FROM unlocks WHERE user_id=? AND kind='prop' AND ref LIKE ?", (user["id"], f"{slate}:%"))}
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["Player", "Team", "Opponent", "Market", "Side", "Line", "Odds", "Venue", "Gap (points)"])
    for r in rows:
        open_ = unlocked or r.get("id") in mine
        writer.writerow([
            csv_cell(str(r.get("player") or "")),
            csv_cell(str(r.get("team") or "")),
            csv_cell(str(r.get("opponent") or "")),
            csv_cell(str(r.get("prop") or "")),
            csv_cell(str(r.get("side") or "")),
            r.get("line"),
            r.get("odds"),
            csv_cell(str(r.get("venue") or "")),
            gap(r.get("edge")) if open_ else "Locked",
        ])
    return _account_csv_response(request, out.getvalue(), "true-prob-ai-shortlist.csv")


def iso(ts) -> str | None:
    return None if ts is None else time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(ts)))


async def data_export(request: Request):
    """Everything stored about this account, as one JSON file. No password hash, no payment-provider IDs."""
    user, redirect = need_user(request)
    if redirect:
        return redirect
    uid = user["id"]
    rows = lambda sql: [dict(r) for r in db.query(sql, (uid,))]
    data = {
        "exported_at": iso(time.time()),
        "notes": "Times are UTC. Credits are usage units with no cash value. Card and invoice details are held by Stripe "
                 "and are in the billing portal. IP addresses and devices are not recorded.",
        "account": {"email": user["email"], "created_at": iso(user["created_at"]), "email_confirmed_at": iso(user["verified_at"]),
                    "region": user["region"], "plan": user["plan"], "subscription_status": user["sub_status"] or None,
                    "period_end": iso(user["period_end"]), "cancel_at_period_end": bool(user["cancel_at_period_end"]),
                    "credits_reset_at": iso(user["credits_reset_at"]), "credit_balance": db.balance(uid)},
        "credit_history": [{"at": iso(r["created_at"]), "credits": r["delta"], "what": r["reason"]}
                           for r in rows("SELECT * FROM ledger WHERE user_id=? ORDER BY id")],
        "unlocked": [{"at": iso(r["created_at"]), "kind": r["kind"], "ref": r["ref"]}
                     for r in rows("SELECT * FROM unlocks WHERE user_id=? ORDER BY created_at")],
        "watchlist": [{"at": iso(r["created_at"]), "player": r["label"]}
                      for r in rows("SELECT * FROM watchlist WHERE user_id=? ORDER BY created_at")],
        "preferences": (lambda p: {"stats": p["stats"], "teams": p["teams"], "min_edge": p["min_edge"],
                                   "updated_at": iso(p["updated_at"])} if p["updated_at"] else None)(db.get_preferences(uid)),
        "advisor_runs": [{"at": iso(r["created_at"]), "slate": r["slate"], "status": r["status"], "text": r["body"]}
                         for r in rows("SELECT * FROM advisor_runs WHERE user_id=? ORDER BY id")],
        "security_log": [{"at": iso(r["at"]), "action": r["action"]}
                         for r in rows("SELECT action, at FROM audit WHERE actor_id=? ORDER BY id")],
        "usage_events": [{"at": iso(r["at"]), "event": r["name"]} for r in rows("SELECT name, at FROM events WHERE user_id=? ORDER BY id")],
    }
    # ETag ignores exported_at and prior data.export rows (each 200 adds one). Same 304 idea as CSVs.
    stable = {k: v for k, v in data.items() if k != "exported_at"}
    stable["security_log"] = [e for e in stable["security_log"] if e["action"] != "data.export"]
    etag = f'"{hashlib.sha256(json.dumps(stable, sort_keys=True).encode()).hexdigest()[:32]}"'
    if etag in [t.strip().removeprefix("W/") for t in request.headers.get("if-none-match", "").split(",")]:
        return Response(status_code=304, headers={"ETag": etag})
    db.audit(uid, "data.export")
    return Response(json.dumps(data, indent=2), media_type="application/json",
                    headers={"ETag": etag, "Content-Disposition": 'attachment; filename="true-prob-ai-my-data.json"'})


async def change_password(request: Request):
    form = await checked_form(request)
    user, redirect = need_user(request)
    if redirect:
        return redirect
    new, new2 = str(form.get("new") or ""), str(form.get("new2") or "")
    if not _reauth(user, str(form.get("current") or "")):
        flash(request, "Your current password is not correct.", "warn")
    elif new != new2:
        flash(request, "Those two passwords do not match.", "warn")
    elif weak := passwords.problem(new, user["email"]):
        flash(request, weak, "warn")
    else:
        db.update_user(user["id"], pw_hash=db.hash_password(new), session_version=user["session_version"] + 1)
        request.session["sv"] = user["session_version"] + 1  # this session stays signed in; all others end
        db.void_tokens(user["id"], "reset")
        db.audit(user["id"], "password.change")
        _send_password_notice(request, user)
        flash(request, "Password changed. Other devices were signed out.")
    return RedirectResponse("/app/account", 303)


async def sign_out_others(request: Request):
    form = await checked_form(request)
    user, redirect = need_user(request)
    if redirect:
        return redirect
    if not _reauth(user, str(form.get("password") or "")):
        flash(request, "Your password is not correct. No device was signed out.", "warn")
    else:
        db.update_user(user["id"], session_version=user["session_version"] + 1)
        request.session["sv"] = user["session_version"] + 1
        db.void_tokens(user["id"], "reset")
        db.audit(user["id"], "sessions.revoke_others")
        flash(request, "Every other device and browser was signed out. This one stays signed in.")
    return RedirectResponse("/app/account", 303)


async def delete_account(request: Request):
    form = await checked_form(request)
    user, redirect = need_user(request)
    if redirect:
        return redirect
    if not _reauth(user, str(form.get("password") or "")):
        flash(request, "Enter your password to delete the account.", "warn")
        return RedirectResponse("/app/account", 303)
    try:
        await run_in_threadpool(billing.cancel_now, user)
    except Exception:
        flash(request, "We could not cancel your subscription with the payment provider, so the account was not deleted. "
                       "Try again, or contact support.", "warn")
        return RedirectResponse("/app/account", 303)
    db.audit(user["id"], "user.delete")
    db.delete_user(user["id"])
    request.session.clear()
    response = render(request, "message.html", title="Account deleted",
                      message="Your account, watchlist and analysis history were erased and any subscription was cancelled. "
                              "An anonymous record of past credit and billing entries is kept where required.")
    # Same cache clear as logout; not "cookies"/"storage" (sibling subdomains / theme choice).
    response.headers["Clear-Site-Data"] = '"cache"'
    return response


async def checkout(request: Request):
    form = await checked_form(request)
    user, redirect = need_user(request, verified=True)
    if redirect:
        return redirect
    plan = str(form.get("plan") or "")
    if not billing.enabled() or plan not in billing.price_ids():
        flash(request, "Payments are not switched on yet. Nothing was charged.", "warn")
        return RedirectResponse("/pricing", 303)
    if db.effective_plan(user) != "free":
        return RedirectResponse("/app/account", 303)  # plan changes go through the billing portal
    db.track("checkout_started", user["id"])
    return RedirectResponse(await run_in_threadpool(billing.create_checkout, user, plan, base_url(request)), 303)


async def portal(request: Request):
    await checked_form(request)
    user, redirect = need_user(request)
    if redirect:
        return redirect
    if not billing.enabled() or not user["stripe_customer_id"]:
        flash(request, "There is no billing profile for this account yet.", "warn")
        return RedirectResponse("/app/account", 303)
    return RedirectResponse(await run_in_threadpool(billing.create_portal, user, base_url(request)), 303)


async def stripe_webhook(request: Request):
    payload = await request.body()
    if not os.environ.get("STRIPE_WEBHOOK_SECRET"):
        return PlainTextResponse("billing is not configured", 503)
    try:
        event = billing.verify(payload, request.headers.get("stripe-signature", ""))
    except ValueError:
        return PlainTextResponse("invalid signature", 400)
    try:
        result = await run_in_threadpool(billing.handle_event, event)
    except Exception:
        logger.exception("Stripe event %s failed", event.get("id"))
        return PlainTextResponse("temporary failure", 500)  # Stripe retries
    return JSONResponse({"result": result})


# ---------------------------------------------------------------------------
# Admin
# ---------------------------------------------------------------------------

def need_admin(request: Request):
    user = current_user(request)
    if user is None or not user["is_admin"]:
        raise HTTPException(404)  # do not reveal that the page exists
    return user


async def admin(request: Request):
    user = need_admin(request)
    search = (request.query_params.get("q") or "").strip().lower()
    users = db.query(
        "SELECT u.*, (SELECT COALESCE(SUM(delta),0) FROM ledger l WHERE l.user_id=u.id) AS balance FROM users u "
        "WHERE deleted_at IS NULL AND email LIKE ? ORDER BY id DESC LIMIT 100", (f"%{search}%",))
    paying = db.query("SELECT plan, COUNT(*) AS n FROM users WHERE deleted_at IS NULL AND plan!='free' AND sub_status IN ('active','trialing') GROUP BY plan")
    since = time.time() - 30 * 86400
    funnel = {r["name"]: r["n"] for r in db.query("SELECT name, COUNT(*) AS n FROM events WHERE at>? GROUP BY name", (since,))}
    return render(
        request, "admin.html", user=user, users=users, search=search, funnel=funnel,
        mrr=sum(db.PLANS[r["plan"]]["price"] * r["n"] for r in paying), paying={r["plan"]: r["n"] for r in paying},
        total_users=db.query("SELECT COUNT(*) AS n FROM users WHERE deleted_at IS NULL")[0]["n"],
        past_due=db.query("SELECT email, sub_status FROM users WHERE sub_status IN ('past_due','unpaid','incomplete') AND deleted_at IS NULL"),
        audit=db.query("SELECT * FROM audit ORDER BY id DESC LIMIT 40"),
        flags={k: db.flag(k, k != "legal_reviewed") for k in ("scan", "arbitrage", "advisor", "legal_reviewed")},
        notes=db.query("SELECT * FROM announcements ORDER BY id DESC LIMIT 10"),
        health=jobs.health(details=True), board=jobs.load_board(), arb=jobs.load_arb(),
        spend_30d=db.query("SELECT ref, COUNT(*) AS n, -SUM(delta) AS credits FROM (SELECT substr(ref,1,instr(ref,':')-1) AS ref, delta "
                           "FROM ledger WHERE delta<0 AND created_at>?) GROUP BY ref", (since,)),
    )


async def admin_action(request: Request):
    admin_user = need_admin(request)
    form = await checked_form(request)
    action = request.path_params["action"]
    if action == "credits":
        try:
            uid, delta = int(form.get("user_id")), int(form.get("delta"))
        except (TypeError, ValueError):
            raise HTTPException(400, "User and amount must be whole numbers.")
        note = str(form.get("note") or "").strip()
        if not note or abs(delta) > 100000 or db.get_user(uid) is None:
            raise HTTPException(400, "A note, a real user and a sensible amount are required.")
        db.adjust_credits(admin_user["id"], uid, delta, note)
    elif action == "flag":
        key = str(form.get("key"))
        if key not in ("scan", "arbitrage", "advisor", "legal_reviewed"):
            raise HTTPException(400)
        db.set_flag(admin_user["id"], key, form.get("value") == "1")
    elif action == "announce":
        body = str(form.get("body") or "").strip()[:300]
        if form.get("hide"):
            if not str(form.get("hide")).isdigit():
                raise HTTPException(400, "Choose an announcement to hide from the list.")
            db.execute("UPDATE announcements SET active=0 WHERE id=?", (int(form.get("hide")),))
        elif body:
            db.execute("INSERT INTO announcements (body, created_at) VALUES (?,?)", (body, time.time()))
        db.audit(admin_user["id"], "announcement", detail=body or f"hide {form.get('hide')}")
    elif action == "refresh-board":
        # Manual fill for empty production boards; free odds only (same path as the scheduler).
        if not db.flag("scan"):
            flash(request, "Board scans are switched off. Nothing was run.", "warn")
        else:
            result = await run_in_threadpool(jobs.refresh_board, force=True)
            db.audit(admin_user["id"], "board.refresh",
                     detail=f"{result.get('status')}:{result.get('lines', result.get('error', ''))}"[:200])
            if result.get("status") in {"ok", "skipped", "busy"}:
                lines = result.get("lines")
                suffix = f" ({lines} lines)" if lines is not None else ""
                flash(request, f"Board refresh {result.get('status')}{suffix}.")
            else:
                flash(request, f"Board refresh failed: {result.get('error') or result.get('status')}.", "warn")
    else:
        raise HTTPException(404)
    return RedirectResponse("/admin", 303)


# ---------------------------------------------------------------------------
# App assembly
# ---------------------------------------------------------------------------

class SecurityHeaders(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        response = await call_next(request)
        response.headers.update({
            "Content-Security-Policy": "default-src 'self'; style-src 'self' https://fonts.googleapis.com; "
                                       f"font-src https://fonts.gstatic.com; img-src 'self' data:; script-src 'self' '{THEME_SCRIPT_HASH}'; "
                                       "object-src 'none'; frame-ancestors 'none'; base-uri 'self'; "
                                       "form-action 'self' https://checkout.stripe.com https://billing.stripe.com",
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
            "Referrer-Policy": "strict-origin-when-cross-origin",
            # Disable features this research UI never uses (OWASP Secure Headers Project). Clipboard
            # and sync-xhr stay at browser defaults so password managers and form posts keep working.
            "Permissions-Policy": "geolocation=(), camera=(), microphone=(), accelerometer=(), "
                                 "gyroscope=(), magnetometer=(), usb=(), payment=(), midi=(), "
                                 "display-capture=(), bluetooth=(), serial=(), hid=(), "
                                 "xr-spatial-tracking=(), interest-cohort=(), browsing-topics=()",
            "X-Permitted-Cross-Domain-Policies": "none",  # no Adobe crossdomain.xml opt-in anywhere
            "Cross-Origin-Opener-Policy": "same-origin",
            "Cross-Origin-Resource-Policy": "same-origin",
        })
        if request.url.path in ("/reset", "/verify"):  # the address carries a one-time token
            response.headers["Referrer-Policy"] = "no-referrer"
        # Meta noindex already for private paths and HTTP errors; the header reaches
        # crawlers that skip HTML (Google: robots noindex via HTTP header).
        if request.url.path.startswith(PRIVATE_PREFIXES) or response.status_code >= 400:
            response.headers["X-Robots-Tag"] = "noindex"
        # HSTS only on real HTTPS (scheme or Render's X-Forwarded-Proto). A mis-set
        # APP_ENV=production over plain HTTP must not advertise HSTS.
        proto = (request.headers.get("x-forwarded-proto") or request.url.scheme or "").split(",")[0].strip().lower()
        if PRODUCTION and proto == "https":
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
            # Same HTTPS gate as HSTS: rewrite http subresources once TLS is real (OWASP CSP).
            csp = response.headers.get("Content-Security-Policy", "")
            if "upgrade-insecure-requests" not in csp:
                response.headers["Content-Security-Policy"] = (
                    csp + ("; " if csp and not csp.endswith(";") else "") + "upgrade-insecure-requests"
                ).strip()
        if request.url.path.startswith(PRIVATE_PREFIXES):
            response.headers["Cache-Control"] = "no-store"
            # Private pages: do not DNS-prefetch third-party hosts from links (OWASP headers).
            response.headers["X-DNS-Prefetch-Control"] = "off"
        elif response.status_code >= 400:
            # Error and rate-limit pages must not be cached as a "good" response.
            response.headers.setdefault("Cache-Control", "no-store")
        elif request.url.path.startswith("/static/"):
            # No content hash in the URL, so one day — not a year — and revalidate after that.
            response.headers["Cache-Control"] = "public, max-age=86400"
        return response


async def on_error(request: Request, exc: HTTPException):
    if request.url.path == "/stripe/webhook":
        return PlainTextResponse(str(exc.detail), exc.status_code)
    titles = {403: "That did not go through", 404: "Page not found", 429: "Slow down"}
    detail = exc.detail if isinstance(exc.detail, str) and exc.status_code != 404 else "There is nothing at this address."
    response = render(request, "message.html", exc.status_code, title=titles.get(exc.status_code, "Something went wrong"), message=detail)
    response.headers.update(exc.headers or {})
    return response


# Plain HTML with no template or database, so it still renders when those are what broke.
CRASH_PAGE = (
    '<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">'
    f'<meta name="robots" content="noindex"><title>Something went wrong: True Prob AI</title><script>{THEME_SCRIPT}</script>'
    '<link rel="stylesheet" href="/static/app.css"></head><body><main id="main" tabindex="-1"><section class="auth">'
    '<h1>Something went wrong on our side</h1><p>Nothing was charged. Try again in a moment.</p>'
    '<p class="cta-row"><a class="btn ghost" href="/">Home</a> '
    '<a class="btn ghost" href="/legal/terms">Terms</a> '
    '<a class="btn ghost" href="/legal/contact">Contact</a></p></section></main><footer class="foot">'
    '<p><strong>21+ only.</strong> Research and information, not betting or investment advice. Nothing here is a guarantee, '
    'and most people who bet lose money. Gambling problem? Call or text <strong>1-800-GAMBLER</strong>.</p></footer></body></html>')


async def on_crash(request: Request, exc: Exception):
    logger.exception("Unhandled error on %s", request.url.path)
    if request.url.path == "/stripe/webhook":
        return PlainTextResponse("temporary failure", 500)
    # BaseHTTPMiddleware re-raises unhandled exceptions, so SecurityHeaders may not
    # see this response; set noindex / no-store here (meta noindex is already in CRASH_PAGE).
    return HTMLResponse(CRASH_PAGE, 500, headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex"})


def P(path, endpoint, methods=("GET",)):
    return Route(path, endpoint, methods=list(methods))


routes = [
    P("/", landing), P("/pricing", pricing), P("/performance", performance),
    P("/performance/all.csv", graded_csv_all), P("/performance/{date}.csv", graded_csv),
    P("/performance/{date}", performance_day),
    P("/legal/{slug}", legal),
    P("/healthz", healthz), P("/internal/board-refresh", internal_board_refresh, ("POST",)),
    P("/robots.txt", robots), P("/.well-known/security.txt", security_txt), P("/sitemap.xml", sitemap), P("/favicon.ico", favicon),
    P("/register", register, ("GET", "POST")), P("/login", login, ("GET", "POST")), P("/logout", logout, ("POST",)),
    P("/verify", verify), P("/verify/resend", resend, ("POST",)),
    P("/forgot", forgot, ("GET", "POST")), P("/reset", reset, ("GET", "POST")),
    P("/app", dashboard), P("/app/explorer", explorer), P("/app/explorer/unlock", unlock_board, ("POST",)),
    P("/app/prop/{pid}", prop_detail), P("/app/prop/{pid}/unlock", unlock_prop, ("POST",)), P("/app/watch", watch, ("POST",)),
    P("/app/arbitrage", arbitrage), P("/app/arbitrage/unlock", unlock_arb, ("POST",)),
    P("/app/advisor", advisor), P("/app/advisor/run", advisor_run, ("POST",)), P("/app/advisor/{run_id:int}", advisor_view),
    P("/app/account", account), P("/app/account/password", change_password, ("POST",)),
    P("/app/account/sessions", sign_out_others, ("POST",)), P("/app/account/history.csv", history_csv),
    P("/app/account/preferences", save_preferences, ("POST",)),
    P("/app/watchlist.csv", watchlist_csv), P("/app/shortlist.csv", shortlist_csv),
    P("/app/account/data.json", data_export),
    P("/app/account/delete", delete_account, ("POST",)),
    P("/billing/checkout", checkout, ("POST",)), P("/billing/portal", portal, ("POST",)),
    P("/stripe/webhook", stripe_webhook, ("POST",)),
    P("/admin", admin), P("/admin/{action}", admin_action, ("POST",)),
    Mount("/static", StaticFiles(directory=str(HERE / "static")), name="static"),
]

_require_base_url()
db.init()


@asynccontextmanager
async def lifespan(_app: Starlette):
    # Populate today's board without waiting for a customer visit (free odds only).
    jobs.start_board_scheduler()
    try:
        yield
    finally:
        jobs.stop_board_scheduler()


app = Starlette(
    routes=routes,
    lifespan=lifespan,
    middleware=[
        Middleware(SecurityHeaders),
        Middleware(SessionMiddleware, secret_key=_secret_key(), session_cookie="tp_session", max_age=14 * 86400,
                   same_site="lax", https_only=PRODUCTION),
    ],
    exception_handlers={HTTPException: on_error, Exception: on_crash},
)
