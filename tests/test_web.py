"""
Customer web app: accounts, credits, billing lifecycle, authorization and security.

Stripe's outbound API (customer, checkout, subscription reads) is replaced by fakes; webhook
signatures are produced and verified with Stripe's real scheme. No network calls.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import threading
import time
from pathlib import Path

import pytest

WEBHOOK_SECRET = "whsec_test_secret"


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("TRUEPROB_DB", str(tmp_path / "app.db"))
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_fake")
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", WEBHOOK_SECRET)
    monkeypatch.setenv("STRIPE_PRICE_PRO", "price_pro")
    monkeypatch.setenv("STRIPE_PRICE_POWER", "price_power")
    monkeypatch.setenv("ADMIN_EMAILS", "boss@example.com")
    monkeypatch.setenv("BOARD_SCHEDULER", "0")  # tests never start the in-app board loop
    # A leftover FEATURE_SCAN=0 from a local browser check must not disable board unlock paths.
    monkeypatch.delenv("FEATURE_SCAN", raising=False)
    monkeypatch.delenv("SMTP_HOST", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    from web import app as webapp, db, jobs, mailer

    monkeypatch.setattr(mailer, "OUTBOX", tmp_path / "outbox.log")
    db.init()
    monkeypatch.setattr(jobs, "BOARD_DIR", tmp_path / "boards")
    monkeypatch.setattr(jobs, "ARB_PATH", tmp_path / "boards" / "arbitrage.json")
    # Pages must never start a real scan in tests.
    monkeypatch.setattr(jobs, "ensure_board", lambda: jobs.status("board"))
    monkeypatch.setattr(jobs, "ensure_arb", lambda: jobs.status("arbitrage"))
    monkeypatch.setattr(jobs, "today", lambda: __import__("datetime").date(2026, 11, 15))
    webapp._hits.clear()
    return webapp


@pytest.fixture
def client(env):
    from starlette.testclient import TestClient

    return TestClient(env.app)


def _csrf(client, path="/register") -> str:
    return re.search(r'name="csrf" value="([^"]+)"', client.get(path).text).group(1)


def register(client, email="ann@example.com", password="correct horse 1", verify=True):
    r = client.post("/register", data={"csrf": _csrf(client), "email": email, "password": password,
                                       "region": "New Jersey", "age": "yes", "terms": "yes"}, follow_redirects=False)
    assert r.status_code == 303, r.text[:500]
    if verify:
        link = re.search(r'href="[^"]*(/verify\?token=[^"]+)"', client.get("/app").text).group(1)
        assert client.get(link, follow_redirects=False).status_code == 303
    from web import db

    return db.get_user(email=email)


def write_board(env, rows=None):
    from web import jobs

    if rows is None:
        rows = [{
            "id": f"p{i}", "player": f"Player {i}", "team": "AAA", "opponent": "BBB", "game_id": "g1", "prop": "points",
            "side": "over", "line": 20.5, "odds": -110, "venue": "Kalshi", "implied": 0.524, "market": 0.5, "market_lo": 0.48,
            "market_hi": 0.52, "venues": 3, "model_own": 0.55, "blended": 0.5, "weight": 0.0, "method": "market_blend",
            "edge": -0.024, "ev_per_100": -4.5, "confidence": "low", "projection": 21.0, "minutes": 32.0, "model_agrees": True,
            "warnings": [], "notes": "note",
            "defense_rank": None, "defense_stat_rank": None, "recent_minutes": None, "opponent_pace": None,
        } for i in range(3)]
    jobs.BOARD_DIR.mkdir(parents=True, exist_ok=True)
    board = {"slate": "2026-11-15", "scanned_at": time.time(), "games": [], "pregame_games": 1, "sources": {"kalshi": 3},
             "source_errors": {}, "candidate": {}, "rows": rows}
    (jobs.BOARD_DIR / "2026-11-15.json").write_text(json.dumps(board), encoding="utf-8")
    return board


def post(client, path, **data):
    data.setdefault("csrf", _csrf(client, "/app/account"))
    if "new" in data and "new2" not in data:
        data["new2"] = data["new"]  # confirm matches unless a test sets new2 on purpose
    return client.post(path, data=data, follow_redirects=False)


def reset_post(client, token, password, password2=None):
    return client.post("/reset", data={"csrf": _csrf(client, "/forgot"), "token": token, "password": password,
                                       "password2": password if password2 is None else password2},
                       follow_redirects=False)


def signed(payload: dict, secret: str = WEBHOOK_SECRET) -> tuple[bytes, str]:
    body = json.dumps(payload).encode()
    ts = int(time.time())
    sig = hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    return body, f"t={ts},v1={sig}"


def send_event(client, event: dict, secret: str = WEBHOOK_SECRET):
    body, sig = signed(event, secret)
    return client.post("/stripe/webhook", content=body, headers={"stripe-signature": sig, "content-type": "application/json"})


def subscription(sub_id="sub_1", customer="cus_1", price="price_pro", status="active", cancel=False, end=None):
    return {"id": sub_id, "object": "subscription", "customer": customer, "status": status, "cancel_at_period_end": cancel,
            "items": {"data": [{"price": {"id": price}, "current_period_end": end or int(time.time()) + 30 * 86400}]}}


# ---------------------------------------------------------------------------
# Public pages and accounts
# ---------------------------------------------------------------------------

def test_public_pages_render_with_disclosures(client):
    for path in ("/", "/pricing", "/performance", "/legal/terms", "/legal/privacy", "/legal/risk", "/legal/subscription",
                 "/legal/refunds", "/legal/acceptable-use", "/legal/contact", "/login", "/register", "/forgot"):
        r = client.get(path)
        assert r.status_code == 200, path
        assert "1-800-GAMBLER" in r.text and "21+" in r.text
    home = client.get("/").text
    assert "guarantee" not in home.lower().replace("nothing here is a guarantee", "")
    assert 'href="/register">Create a free account</a>' in home and 'href="/app">Open the app</a>' not in home
    assert "Content-Security-Policy" in client.get("/").headers
    assert client.get("/legal/nope").status_code == 404


def test_landing_and_explorer_share_the_positioning_line(client, env):
    # Owner positioning (2026-11-28): research tool, not a pick seller. No win claim.
    from web import content

    line = "We do the math. You make the call."
    home = client.get("/").text
    assert line in home and "1-800-GAMBLER" in home and "21+" in home
    assert "class=\"positioning\"" in home
    assert "Public graded recaps" in home and "Watchlists and shortlists" in home
    assert "download that shortlist as CSV" in home
    assert "Filter a day by win, loss or void" in home
    assert "we do the math, you make the call" in dict(content.FAQ)["Is this betting or investment advice?"].lower()
    beat = dict(content.FAQ)["Does it beat the market?"]
    assert "line-by-line recap" in beat and "narrow a day's table by win, loss or void" in beat
    assert "CSV still include every line" in beat
    low = home.lower()
    assert "can't lose" not in low and "sure thing" not in low and "beat the books" not in low
    assert "x of y hit" not in low
    register(client)
    write_board(env)
    page = client.get("/app/explorer").text
    assert line in page and "1-800-GAMBLER" in page and "class=\"positioning\"" in page


def test_missing_pages_offer_ways_back_into_the_product(client):
    page = client.get("/nope").text
    assert "Page not found" in page
    assert 'aria-label="Helpful links"' in page
    assert 'href="/performance"' in page and 'href="/pricing"' in page and 'href="/login">Sign in</a>' in page
    assert 'href="/legal/terms"' in page and 'href="/legal/contact"' in page
    register(client, verify=False)
    signed = client.get("/nope").text
    assert 'href="/app">Open the app</a>' in signed and 'href="/login">Sign in</a>' not in signed
    assert 'href="/legal/terms"' in signed and 'href="/legal/contact"' in signed


def test_performance_page_offers_signup_or_app_after_the_honesty_lede(client):
    guest = client.get("/performance").text
    assert 'href="/register">Create free account</a>' in guest
    assert 'href="/pricing">See pricing</a>' in guest
    assert 'href="/app">Open the app</a>' not in guest
    register(client)
    signed = client.get("/performance").text
    assert 'href="/app">Open the app</a>' in signed
    assert 'href="/register">Create free account</a>' not in signed


def test_signed_in_home_page_opens_the_app_instead_of_sign_up(client):
    register(client)
    home = client.get("/").text
    assert 'href="/app">Open the app</a>' in home
    assert 'href="/register">Create a free account</a>' not in home
    assert "free credits every 30 days" not in home


def test_theme_is_set_before_first_paint_by_a_csp_allowed_script(client):
    import base64

    r = client.get("/pricing")
    script = re.search(r"<script>(.*?)</script>", r.text, re.S).group(1)
    assert "prefers-color-scheme: light" in script and "tp-theme" in script
    digest = "sha256-" + base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()
    csp = r.headers["Content-Security-Policy"]
    assert f"script-src 'self' '{digest}';" in csp and "unsafe-inline" not in csp
    assert "object-src 'none'" in csp  # OWASP: block plugins / unexpected embeds
    # It runs before the stylesheet loads, so there is no flash of the other theme.
    assert r.text.index("<script>") < r.text.index('rel="stylesheet" href="/static/app.css"')
    # Toggle is a pressed button for the light theme (WAI-ARIA); app.js keeps the attribute in sync.
    assert 'data-theme-toggle aria-pressed="false"' in r.text
    js = (Path(__file__).resolve().parents[1] / "web" / "static" / "app.js").read_text(encoding="utf-8")
    assert 'setAttribute("aria-pressed"' in js


def test_structured_data_and_indexing_hints(client):
    from web import content, db

    home = client.get("/").text
    ld = json.loads(re.search(r'<script type="application/ld\+json">(.*?)</script>', home, re.S).group(1))
    assert {d["@type"] for d in ld} == {"WebSite", "Organization", "SoftwareApplication", "FAQPage"}
    org = next(d for d in ld if d["@type"] == "Organization")
    assert org["description"] and "21+" in org["description"] and "not betting or investment advice" in org["description"]
    assert org["logo"].endswith("/static/logo.png")
    assert client.get("/static/logo.png").status_code == 200
    site = next(d for d in ld if d["@type"] == "WebSite")
    assert site["description"] == org["description"]  # Google site-name / WebSite guidance
    app = next(d for d in ld if d["@type"] == "SoftwareApplication")
    assert app["description"] == org["description"]
    assert app["image"].endswith("/static/og.png")
    assert client.get("/static/og.png").status_code == 200
    offers = app["offers"]
    assert [(o["name"], o["price"]) for o in offers] == [(p["name"], str(p["price"])) for p in db.PLANS.values()]
    faq = next(d for d in ld if d["@type"] == "FAQPage")["mainEntity"]
    assert [(q["name"], q["acceptedAnswer"]["text"]) for q in faq] == list(content.FAQ)
    assert 'property="og:site_name"' in home and 'name="twitter:card"' in home and "/static/favicon.svg" in home
    assert 'rel="apple-touch-icon" href="/static/favicon.svg"' in home
    assert 'name="twitter:title"' in home and 'name="twitter:description"' in home
    assert 'property="og:image"' in home and 'name="twitter:image"' in home
    assert 'content="summary_large_image"' in home
    assert '/static/og.png' in home
    for path in ("/", "/pricing", "/performance", "/legal/terms"):
        page = client.get(path).text
        assert 'name="robots" content="noindex"' not in page, path
        assert 'name="twitter:title"' in page and 'name="twitter:description"' in page, path
        assert 'property="og:image"' in page and '/static/og.png' in page, path
    for path in ("/login", "/register", "/forgot", "/legal/nope"):
        assert 'name="robots" content="noindex"' in client.get(path).text, path
    register(client)
    assert 'name="robots" content="noindex"' in client.get("/app").text
    ico = client.get("/favicon.ico", follow_redirects=False)
    assert ico.status_code == 200 and ico.headers["content-type"].startswith("image/svg+xml")
    assert ico.headers["cache-control"] == "public, max-age=86400"  # same day cache as /static/
    assert b"<svg" in ico.content
    assert client.get("/static/favicon.svg").status_code == 200


def test_every_legal_page_has_its_own_meta_description(client):
    from web import app as webapp, content

    assert set(webapp.LEGAL_DESCRIPTIONS) == set(content.LEGAL)
    seen = set()
    for slug in content.LEGAL:
        page = client.get(f"/legal/{slug}").text
        desc = re.search(r'<meta name="description" content="([^"]+)">', page).group(1)
        og = re.search(r'<meta property="og:description" content="([^"]+)">', page).group(1)
        assert desc == og and desc.endswith("Draft awaiting review by a lawyer."), slug
        seen.add(desc)
    assert len(seen) == len(content.LEGAL)                  # unique per page
    home = re.search(r'<meta name="description" content="([^"]+)">', client.get("/").text).group(1)
    assert home not in seen and "Draft" not in home


def test_public_pages_publish_breadcrumb_json_ld(client):
    # Google BreadcrumbList: Home plus the page (at least two ListItems).
    from web import content

    def crumbs(path):
        scripts = re.findall(r'<script type="application/ld\+json">(.*?)</script>', client.get(path).text, re.S)
        blocks = [json.loads(s) for s in scripts]
        trail = next(b for b in blocks if b.get("@type") == "BreadcrumbList")
        return [(i["name"], i.get("item")) for i in trail["itemListElement"]]

    assert crumbs("/pricing") == [("Home", "http://testserver/"), ("Pricing", "http://testserver/pricing")]
    assert crumbs("/performance") == [("Home", "http://testserver/"), ("Performance", "http://testserver/performance")]
    pricing = client.get("/pricing").text
    assert 'class="crumbs"' in pricing and 'aria-label="Breadcrumb"' in pricing
    assert re.search(r'class="crumbs"[^>]*>.*Home.*aria-current="page">Pricing', pricing, re.S)
    perf = client.get("/performance").text
    assert 'class="crumbs"' in perf and 'aria-label="Breadcrumb"' in perf
    assert re.search(r'class="crumbs"[^>]*>.*Home.*aria-current="page">Performance', perf, re.S)
    for slug, page in content.LEGAL.items():
        assert crumbs(f"/legal/{slug}") == [
            ("Home", "http://testserver/"),
            (page["title"], f"http://testserver/legal/{slug}"),
        ], slug
        body = client.get(f"/legal/{slug}").text
        assert 'class="crumbs"' in body and 'aria-label="Breadcrumb"' in body, slug
        assert re.search(
            rf'class="crumbs"[^>]*>.*Home.*aria-current="page">{re.escape(page["title"])}',
            body, re.S), slug
    assert "BreadcrumbList" not in client.get("/").text  # home is the trail root, not a crumb page


def test_pricing_translates_credits_into_usage(client, env):
    from web import content, db

    page = client.get("/pricing").text
    for key, plan in db.PLANS.items():
        c = plan["credits"]
        assert (f"Up to {c // db.COSTS['board']:,} full-day boards, or {c // db.COSTS['advisor']:,} Advisor reviews, "
                f"or {c // db.COSTS['prop']:,} single lines") in page, key
    assert "no overage fees" in page and "What happens when I run out of credits?" in page
    assert "Not offered (and not charged) when the slate has 0 lines" in page
    assert "Refused without charge when the slate is empty" in page
    assert "email a cancellation confirmation" in page
    assert "no support email required" in page
    assert "Cancel or change plan" in page or "Account &gt; Cancel or change plan" in page
    credits_answer = dict(content.FAQ)["What are credits?"]
    assert all(f"costs {db.COSTS[k]}" in credits_answer for k in ("prop", "board", "advisor", "arbitrage"))
    assert "no lines posted yet" in credits_answer.lower()
    assert "nothing is charged" in credits_answer.lower()
    assert "AI Advisor is also refused without charge" in credits_answer
    assert "failed or empty Advisor analysis is refunded" in credits_answer
    cancel_answer = dict(content.FAQ)["Can I cancel?"]
    assert "No support email is required" in cancel_answer
    assert "Cancel or change plan" in cancel_answer
    renew = dict(content.FAQ)["When does my plan renew?"]
    assert "renew monthly" in renew and "dollar amount" in renew
    assert "Cancel or change plan" in renew and "no cash value" in renew.lower()
    assert "When does my plan renew?" in page
    after = dict(content.FAQ)["What if I was charged after I cancelled?"]
    assert "cancellation confirmation" in after and "no cash value" in after.lower()
    assert "Refunds" in after and "renewal date" in after
    assert "What if I was charged after I cancelled?" in page
    fail = dict(content.FAQ)["What if my payment fails?"]
    assert "Stripe retries" in fail and "Cancel or change plan" in fail and "pauses" in fail
    refund = dict(content.FAQ)["What is your refund policy?"]
    assert "first payment" in refund.lower() and "7 days" in refund and "25" in refund
    assert "Cancel or change plan" in refund and "no cash value" in refund.lower()
    assert "failed or empty Advisor" in refund and "Refunds page" in refund
    delete = dict(content.FAQ)["How do I delete my account?"]
    assert "download your data" in delete.lower() and "no refund" in delete.lower()
    assert "anonymous credit and billing ledger" in delete
    assert "What if my payment fails?" in page and "What is your refund policy?" in page
    assert "How do I delete my account?" in page
    scripts = re.findall(r'<script type="application/ld\+json">(.*?)</script>', page, re.S)
    types = {json.loads(s)["@type"] for s in scripts}
    assert "BreadcrumbList" in types and "FAQPage" in types
    faq = next(json.loads(s) for s in scripts if json.loads(s)["@type"] == "FAQPage")
    assert [(q["name"], q["acceptedAnswer"]["text"]) for q in faq["mainEntity"]] == list(content.FAQ)


def test_credit_counts_of_a_thousand_or_more_have_a_thousands_separator(client, env):
    from web import db

    page = client.get("/pricing").text
    assert "1,000 credits per billing period" in page and "or 1,000 single lines" in page and "1000" not in page
    assert "1,000 credits each month" in client.get("/").text
    user = register(client)
    db.adjust_credits(user["id"], user["id"], 1214, "test top-up")
    for path in ("/app", "/app/account", "/app/advisor"):
        text = client.get(path).text
        assert "1,234" in text and ">1234<" not in text and ">+1214<" not in text, path
    assert '<td class="num pos">+1,214</td><td class="num">1,234</td>' in client.get("/app/account").text
    write_board(env)
    post(client, "/app/prop/p0/unlock")
    assert "You have 1,233 left." in client.get("/app/prop/p0").text


def test_teams_card_needs_a_real_support_address(client, monkeypatch):
    monkeypatch.delenv("SUPPORT_EMAIL", raising=False)
    page = client.get("/pricing").text
    assert "<h2>Teams</h2>" not in page and "example.com" not in page
    monkeypatch.setenv("SUPPORT_EMAIL", "help@trueprob.example")
    page = client.get("/pricing").text
    assert "<h2>Teams</h2>" in page and 'href="mailto:help@trueprob.example?subject=' in page


def test_sitemap_dates_only_the_page_whose_change_date_is_known(client, env, monkeypatch, tmp_path):
    import xml.etree.ElementTree as ET

    from web import db

    (tmp_path / "data" / "predictions").mkdir(parents=True)
    (tmp_path / "data" / "models").mkdir(parents=True)
    for d in ("2026-11-04", "2026-11-06"):
        _graded(tmp_path / "data" / "predictions" / f"{d}.graded.json",
                [{"model_probability": 0.5, "market_probability": 0.5, "result": "win"}], 1)
    (tmp_path / "data" / "predictions" / "2026-11-09.json").write_text("[]", encoding="utf-8")   # pregame, not graded
    _graded(tmp_path / "data" / "predictions" / "2026-11-08.graded.json", [], 0)  # no decided lines: not in sitemap
    (tmp_path / "data" / "models" / "market_slope.json").write_text(json.dumps({"fitted_at": "2026-11-05T10:00:00+00:00"}),
                                                                    encoding="utf-8")
    monkeypatch.setattr(db, "ROOT", tmp_path)
    ns = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9"}
    urls = ET.fromstring(client.get("/sitemap.xml").content).findall("s:url", ns)
    from web import content

    dated = {u.find("s:loc", ns).text.split("testserver")[1]: u.find("s:lastmod", ns) for u in urls}
    # Index lastmod is the newest graded filename (including no-finals); day URLs need decided lines.
    assert dated["/performance"].text == "2026-11-08"
    # Day lastmod is the graded file's UTC mtime day (regrades bump it), not the slate date.
    today = __import__("datetime").datetime.now(__import__("datetime").timezone.utc).date().isoformat()
    assert dated["/performance/2026-11-04"].text == today
    assert dated["/performance/2026-11-06"].text == today
    assert "/performance/2026-11-08" not in dated and "/performance/2026-11-09" not in dated
    legal_day = __import__("datetime").datetime.strptime(content._UPDATED, "%B %d, %Y").date().isoformat()
    assert dated["/legal/terms"].text == legal_day
    assert all(dated[f"/legal/{s}"].text == legal_day for s in content.LEGAL)
    assert dated["/"] is None and dated["/pricing"] is None  # no known change date yet
    (tmp_path / "data" / "models" / "market_slope.json").write_text(json.dumps({"fitted_at": "2026-11-16T01:00:00+00:00"}),
                                                                    encoding="utf-8")
    assert "<lastmod>2026-11-16</lastmod>" in client.get("/sitemap.xml").text
    robots = client.get("/robots.txt").text
    assert "Disallow: /billing" in robots and "Disallow: /app" in robots and "Sitemap: " in robots
    assert "Disallow: /internal" in robots  # secret board-refresh ping
    assert "Disallow: /stripe" in robots  # webhook path; not for indexing
    assert "Disallow: /healthz" in robots  # ops JSON, not a public page
    assert "Disallow: /login" in robots and "Disallow: /register" in robots and "Disallow: /forgot" in robots
    assert "Disallow: /reset" in robots and "Disallow: /verify" in robots  # capability-URL paths, not tokens


def _graded(path, rows, decided, games=2):
    path.write_text(json.dumps({"summary": {"final_games": games, "all": {"decided": decided}, "positive_edge": {}},
                                "rows": rows}), encoding="utf-8")


def test_performance_totals_pool_every_graded_line_on_the_same_rows(client, monkeypatch, tmp_path):
    from web import app as webapp, db

    preds = tmp_path / "data" / "predictions"
    preds.mkdir(parents=True)
    row = lambda model, market, result, edge=0.0, roi=None: {"model_probability": model, "market_probability": market,
                                                             "result": result, "edge": edge, "roi": roi}
    _graded(preds / "2026-11-01.graded.json", [row(0.6, None, "win", 0.1, 1.0)], 1)       # no market price
    _graded(preds / "2026-11-02.graded.json", [row(0.5, 0.4, "loss", 0.05, -1.0), row(0.7, 0.8, "win"),
                                               row(0.5, 0.5, "void", 0.2)], 2, games=3)
    _graded(preds / "2026-11-03.graded.json", [row(0.9, 0.9, "win", 0.3, 0.5)], 0)        # nothing decided: left out
    monkeypatch.setattr(db, "ROOT", tmp_path)
    t = webapp._performance()["total"]
    assert (t["decided"], t["with_market"], t["games"], t["flagged"]) == (3, 2, 5, 2)
    assert t["brier_model"] == pytest.approx((0.25 + 0.09) / 2) and t["brier_market"] == pytest.approx((0.16 + 0.04) / 2)
    assert t["flagged_hit_rate"] == 0.5 and t["flagged_roi"] == 0.0
    page = client.get("/performance").text
    assert "All 2 dates" in page and "0.1700" in page and "0.1000" in page and '<td class="num ">0.0%</td>' in page
    assert "only the 2 of 3 lines that had a market price" in page
    assert 'href="/performance/2026-11-01"' in page and 'href="/performance/2026-11-02"' in page
    monkeypatch.setattr(db, "ROOT", tmp_path / "empty")
    assert webapp._performance()["total"] is None and "All 0 dates" not in client.get("/performance").text


def test_performance_day_recap_lists_every_line_with_market_comparison(client, monkeypatch, tmp_path):
    # Owner priority: public day recaps, every line (wins and losses), honest market Brier.
    from web import app as webapp, db

    preds = tmp_path / "data" / "predictions"
    preds.mkdir(parents=True)
    rows = [
        {"player": "A", "prop": "points over 20.5", "sportsbook": "kalshi", "model_probability": 0.6,
         "market_probability": 0.55, "actual": 22.0, "result": "win"},
        {"player": "B", "prop": "assists under 5.5", "sportsbook": "kalshi", "model_probability": 0.4,
         "market_probability": 0.45, "actual": 7.0, "result": "loss"},
        {"player": "C", "prop": "rebounds over 8.5", "sportsbook": "polymarket", "model_probability": 0.5,
         "market_probability": 0.5, "actual": None, "result": "void"},
    ]
    _graded(preds / "2026-11-05.graded.json", rows, decided=2, games=3)
    _graded(preds / "2026-11-06.graded.json", rows, decided=2, games=4)
    monkeypatch.setattr(db, "ROOT", tmp_path)
    assert client.get("/performance/nope").status_code == 404
    assert client.get("/performance/2026-11-99").status_code == 404
    r = client.get("/performance/2026-11-06")
    assert r.status_code == 200
    page = r.text
    assert "2026-11-06 board, graded" in page
    assert "Every line saved before tip-off" in page and "Nothing is hand-picked" in page
    assert "How the day compared with the market" in page
    assert "A" in page and "points over 20.5" in page and "win" in page
    assert "B" in page and "loss" in page and "C" in page and "void" in page  # losses and voids kept
    assert "60.0%" in page and "55.0%" in page  # published and market for A
    assert 'href="/performance/2026-11-06.csv"' in page
    assert 'aria-label="Filter graded lines by result"' in page
    assert 'href="/performance/2026-11-06?result=loss"' in page
    loss_only = client.get("/performance/2026-11-06?result=loss").text
    assert "B" in loss_only and "assists under 5.5" in loss_only
    assert "points over 20.5" not in loss_only and "rebounds over 8.5" not in loss_only
    assert "Showing 1 of 3 rows (result: loss)" in loss_only
    assert "How the day compared with the market" in loss_only  # day totals stay complete
    assert 'aria-current="page">Loss</a>' in loss_only
    assert 'href="/performance/2026-11-05"' in page and "Previous: 2026-11-05" in page
    assert "Next:" not in page  # newest graded night has no next
    assert "X of Y hit" not in page and "hit rate tonight" not in page.lower()
    assert 'class="crumbs"' in page and 'aria-label="Breadcrumb"' in page
    assert re.search(r'class="crumbs"[^>]*>.*Home.*Performance.*2026-11-06', page, re.S)
    assert 'aria-current="page">Performance</a>' in page  # site nav marks Performance on day pages
    crumbs = re.findall(r'<script type="application/ld\+json">(.*?)</script>', page, re.S)
    blocks = [json.loads(s) for s in crumbs]
    trail = next(b for b in blocks if b.get("@type") == "BreadcrumbList")
    names = [i["name"] for i in trail["itemListElement"]]
    assert names == ["Home", "Performance", "2026-11-06"]
    day_set = next(b for b in blocks if b.get("@type") == "Dataset")
    assert day_set["temporalCoverage"] == "2026-11-06"
    assert day_set["url"].endswith("/performance/2026-11-06")
    assert day_set["distribution"][0]["contentUrl"].endswith("/performance/2026-11-06.csv")
    assert day_set["isPartOf"]["url"].endswith("/performance")
    earlier = client.get("/performance/2026-11-05").text
    assert "Next: 2026-11-06" in earlier and "Previous:" not in earlier
    # CSV route still serves the download, not the HTML page.
    csv = client.get("/performance/2026-11-06.csv")
    assert csv.status_code == 200 and "text/csv" in csv.headers["content-type"]
    _graded(preds / "2026-11-07.graded.json", rows, decided=0)
    assert client.get("/performance/2026-11-07").status_code == 404


def test_a_missing_or_zero_return_is_not_coloured_as_a_gain_or_loss(client, env, monkeypatch, tmp_path):
    from web import app as webapp, db

    assert webapp.ret(None) == webapp.NO_DATA and "no data" in str(webapp.ret(None))
    assert [webapp.ret(v) for v in (0.0, -0.0004, 0.123, -0.192)] == ["0.0%", "0.0%", "+12.3%", "-19.2%"]
    assert [webapp.ret_tone(v) for v in (None, 0.0, -0.0004, 0.123, -0.192)] == ["", "", "", "pos", "neg"]
    preds = tmp_path / "data" / "predictions"
    preds.mkdir(parents=True)
    _graded(preds / "2026-11-01.graded.json", [{"model_probability": 0.6, "market_probability": 0.5, "result": "win"}], 1)
    monkeypatch.setattr(db, "ROOT", tmp_path)
    register(client)
    for page in (client.get("/performance").text, client.get("/app").text):   # no flagged line, so no return
        assert 'class="num ">–<span class="visually-hidden"> no data</span></td>' in page
        assert 'class="num pos">–' not in page
    # Overview "How recent boards graded" links each date into the public day recap.
    assert 'href="/performance/2026-11-01"' in client.get("/app").text


def test_empty_table_cells_name_the_missing_value_for_screen_readers(client, env, monkeypatch, tmp_path):
    from web import app as webapp, db

    assert webapp.pct(None) == webapp.when(None) == webapp.day(None) == webapp.score(None) == webapp.NO_DATA
    assert webapp.score(0.2144) == "0.2144"
    preds = tmp_path / "data" / "predictions"
    preds.mkdir(parents=True)
    _graded(preds / "2026-11-01.graded.json", [{"model_probability": 0.6, "result": "win"}], 1)  # no market → empty Brier
    monkeypatch.setattr(db, "ROOT", tmp_path)
    page = client.get("/performance").text
    assert page.count('visually-hidden"> no data</span>') >= 2  # our Brier and market Brier on the date row


def test_performance_lists_saved_boards_that_are_not_graded_yet(client, monkeypatch, tmp_path):
    from web import app as webapp, db

    preds = tmp_path / "data" / "predictions"
    preds.mkdir(parents=True)
    _graded(preds / "2026-11-01.graded.json", [{"model_probability": 0.5, "market_probability": 0.5, "result": "win"}], 1)
    (preds / "2026-11-01.json").write_text("[{}]", encoding="utf-8")                     # graded: not pending
    (preds / "2026-11-03.json").write_text(json.dumps([{}] * 1234), encoding="utf-8")
    (preds / "2026-11-03.closing.json").write_text("[]", encoding="utf-8")               # closing file is not a board
    monkeypatch.setattr(db, "ROOT", tmp_path)
    assert webapp._performance()["pending"] == [{"date": "2026-11-03", "lines": 1234}]
    page = client.get("/performance").text
    assert "Saved, not graded yet" in page and "2026-11-03: 1,234 lines saved before tip-off" in page
    _graded(preds / "2026-11-03.graded.json", [], 0, games=0)                            # graded with no final games
    assert webapp._performance()["pending"] == [{"date": "2026-11-03", "lines": None, "no_finals": True}]
    assert "2026-11-03: graded, but no game had a final box score" in client.get("/performance").text
    _graded(preds / "2026-11-03.graded.json", [{"model_probability": 0.5, "market_probability": 0.5, "result": "loss"}], 1)
    assert webapp._performance()["pending"] == [] and "Saved, not graded yet" not in client.get("/performance").text


def test_performance_says_how_fresh_the_record_is_at_the_top(client, monkeypatch, tmp_path):
    from web import db

    preds = tmp_path / "data" / "predictions"
    preds.mkdir(parents=True)
    for d in ("2026-11-01", "2026-11-04"):
        _graded(preds / f"{d}.graded.json", [{"model_probability": 0.5, "market_probability": 0.5, "result": "win"}], 1)
    monkeypatch.setattr(db, "ROOT", tmp_path)
    page = client.get("/performance").text
    assert "Newest graded board: <strong>2026-11-04</strong>." in page and 'href="#pending"' not in page
    (preds / "2026-11-05.json").write_text("[{}]", encoding="utf-8")
    page = client.get("/performance").text
    assert '<a href="#pending">1 saved board</a> is not in the numbers yet.' in page and 'id="pending"' in page
    (preds / "2026-11-06.json").write_text("[{}]", encoding="utf-8")
    assert '<a href="#pending">2 saved boards</a> are not in the numbers yet.' in client.get("/performance").text
    monkeypatch.setattr(db, "ROOT", tmp_path / "empty")
    assert "Newest graded board" not in client.get("/performance").text


def test_each_graded_date_downloads_every_line_unedited(client):
    import csv as _csv

    page = client.get("/performance").text
    assert 'href="/performance/2026-11-06.csv"' in page
    graded = json.loads((Path(__file__).resolve().parents[1] / "data" / "predictions" / "2026-11-06.graded.json").read_text())
    r = client.get("/performance/2026-11-06.csv")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    assert r.content.startswith(b"\xef\xbb\xbf")  # UTF-8 BOM for Excel
    rows = list(_csv.DictReader(r.text.lstrip("\ufeff").splitlines()))
    assert len(rows) == len(graded["rows"])
    first = graded["rows"][0]
    assert rows[0]["player"] == first["player"] and rows[0]["result"] == first["result"]
    assert float(rows[0]["market_probability"]) == first["market_probability"]
    for bad in ("/performance/2026-11-15.csv", "/performance/..%2Fapp.csv", "/performance/latest.csv"):
        assert client.get(bad).status_code == 404, bad


def test_every_graded_line_downloads_in_one_file_with_its_date(client):
    import csv as _csv

    assert 'href="/performance/all.csv"' in client.get("/performance").text
    r = client.get("/performance/all.csv")
    assert r.status_code == 200 and "true-prob-ai-graded-all-dates.csv" in r.headers["content-disposition"]
    assert r.content.startswith(b"\xef\xbb\xbf")
    rows = list(_csv.DictReader(r.text.lstrip("\ufeff").splitlines()))
    assert list(rows[0])[0] == "date"
    folder = Path(__file__).resolve().parents[1] / "data" / "predictions"
    for path in sorted(folder.glob("????-??-??.graded.json")):
        date = path.name[:10]
        per_date = list(_csv.DictReader(client.get(f"/performance/{date}.csv").text.lstrip("\ufeff").splitlines()))
        assert [{k: v for k, v in row.items() if k != "date"} for row in rows if row["date"] == date] == per_date, date
    assert len(rows) == sum(len(json.loads(p.read_text())["rows"] or []) for p in folder.glob("????-??-??.graded.json"))


def test_unchanged_graded_csvs_answer_a_repeat_download_with_304(client, monkeypatch, tmp_path):
    from web import db

    for path in ("/performance/all.csv", "/performance/2026-11-06.csv"):
        first = client.get(path)
        tag = first.headers["etag"]
        assert first.status_code == 200 and first.headers["cache-control"] == "no-cache" and tag.startswith('"')
        again = client.get(path, headers={"If-None-Match": f'"other", W/{tag}'})
        assert again.status_code == 304 and again.content == b"" and again.headers["etag"] == tag
        assert client.get(path, headers={"If-None-Match": '"stale"'}).text == first.text
    preds = tmp_path / "data" / "predictions"
    preds.mkdir(parents=True)
    _graded(preds / "2026-11-06.graded.json", [{"player": "A", "result": "win"}], 1)
    monkeypatch.setattr(db, "ROOT", tmp_path)
    regraded = client.get("/performance/2026-11-06.csv", headers={"If-None-Match": tag})
    assert regraded.status_code == 200 and regraded.headers["etag"] != tag and "A," in regraded.text


def test_performance_page_describes_its_csv_files_as_a_dataset(client, monkeypatch, tmp_path):
    from web import db

    page = client.get("/performance").text
    blocks = [json.loads(s) for s in re.findall(r'<script type="application/ld\+json">(.*?)</script>', page, re.S)]
    assert any(b.get("@type") == "BreadcrumbList" for b in blocks)
    data = next(b for b in blocks if b.get("@type") == "Dataset")
    assert 50 <= len(data["description"]) <= 5000 and data["name"]
    assert data["temporalCoverage"] == "2026-10-31/2026-11-06" and data["isAccessibleForFree"] is True
    urls = [d["contentUrl"] for d in data["distribution"]]
    assert urls[-1] == "http://testserver/performance/2026-11-06.csv" and "license" not in data
    for u in urls:                                            # every advertised file really downloads
        assert client.get(u.replace("http://testserver", "")).status_code == 200
    monkeypatch.setattr(db, "ROOT", tmp_path)
    empty = [json.loads(s) for s in re.findall(r'<script type="application/ld\+json">(.*?)</script>',
                                               client.get("/performance").text, re.S)]
    assert [b["@type"] for b in empty] == ["BreadcrumbList"]  # crumbs stay; Dataset only when graded files exist


def test_paid_plans_show_what_a_board_works_out_to(client):
    from web import db

    page = client.get("/pricing").text
    pro, power = db.PLANS["pro"], db.PLANS["power"]
    per_board = lambda p: "%.2f" % (p["price"] * db.COSTS["board"] / p["credits"])
    assert f"Works out to about ${per_board(pro)} per full-day board</li>" in page
    saving = "%.0f" % (100 - 100 * (power["price"] / power["credits"]) / (pro["price"] / pro["credits"]))
    assert f"Works out to about ${per_board(power)} per full-day board, {saving}% less than on Pro" in page
    assert page.count("Works out to") == 2          # not on Free or Teams


def test_registration_rules(client):
    def attempt(**over):
        data = {"csrf": _csrf(client), "email": "kid@example.com", "password": "long enough 1", "region": "Ohio",
                "age": "yes", "terms": "yes", **over}
        return client.post("/register", data=data, follow_redirects=False)

    assert attempt(age="").status_code == 400            # must confirm 21+
    assert attempt(password="short").status_code == 400
    assert attempt(email="not-an-email").status_code == 400
    assert attempt(region="Atlantis").status_code == 400
    assert attempt().status_code == 303
    assert attempt().status_code == 400                  # email already taken


def test_sign_up_form_has_a_password_toggle_and_keeps_answers_after_an_error(client):
    page = client.get("/register").text
    # web.dev / Chromium: new-password on sign-up, current-password on sign-in (same ids as Account).
    assert re.search(r'<label for="new-password">Password</label>', page)
    assert re.search(r'<input id="new-password" type="password"[^>]*aria-describedby="pw-rule"', page)
    # Hidden until app.js runs, so without JavaScript there is no dead button.
    assert re.search(r'<button type="button"[^>]*data-reveal="new-password" aria-controls="new-password" aria-pressed="false" hidden>Show</button>', page)
    assert "Create free account</button>" in page and "20 free credits every 30 days. No card needed." in page
    assert "no cash value" in page.lower() and "do not roll over" in page
    assert 'autocapitalize="none" spellcheck="false"' in page

    r = client.post("/register", data={"csrf": _csrf(client), "email": "kim@example.com", "password": "short",
                                       "region": "New Jersey", "age": "yes", "terms": "yes"})
    assert r.status_code == 400 and "<option selected>New Jersey</option>" in r.text and 'value="kim@example.com"' in r.text
    login = client.get("/login").text
    assert 'id="current-password"' in login and 'autocomplete="current-password"' in login
    assert 'autocomplete="username"' in login  # password managers; type stays email
    # GOV.UK: keep Show-as-text from spell-checking or capitalising the password.
    assert 'id="current-password"' in login and 'autocapitalize="off"' in login and 'spellcheck="false"' in login
    assert 'autocomplete="email"' in client.get("/register").text and 'autocomplete="username"' not in client.get("/register").text
    # Forgot is account recovery: same username token so managers fill the stored address (web.dev sign-in forms).
    assert 'autocomplete="username"' in client.get("/forgot").text and 'autocomplete="email"' not in client.get("/forgot").text
    reset = client.get("/reset?token=abc").text
    assert 'id="new-password"' in reset and 'id="new-password-confirm"' in reset
    assert 'data-reveal="new-password-confirm"' in reset
    assert 'autocapitalize="off"' in reset and reset.count('spellcheck="false"') >= 2


def test_auth_pages_have_purpose_built_meta_descriptions(client):
    default = re.search(r'<meta name="description" content="([^"]+)">', client.get("/").text).group(1)
    for path, needle in (
        ("/register", "Create a free True Prob AI account"),
        ("/login", "Sign in to True Prob AI"),
        ("/forgot", "password reset link"),
    ):
        page = client.get(path).text
        desc = re.search(r'<meta name="description" content="([^"]+)">', page).group(1)
        og = re.search(r'<meta property="og:description" content="([^"]+)">', page).group(1)
        assert desc == og and needle in desc and desc != default, path
        assert len(desc) <= 160, path


def test_auth_errors_are_tied_to_the_fields_that_failed(client):
    bad = client.post("/login", data={"csrf": _csrf(client, "/login"), "email": "nobody@example.com", "password": "wrong guess"})
    assert bad.status_code == 400
    assert 'id="form-error"' in bad.text and 'role="alert"' in bad.text
    # Focus the alert after a failed submit (WCAG 3.3.1); tabindex=-1 keeps it out of the tab order.
    assert 'id="form-error" class="flash warn" role="alert" tabindex="-1" autofocus' in bad.text
    assert re.search(r'name="email"[^>]*aria-invalid="true"[^>]*aria-describedby="form-error"', bad.text)
    assert re.search(r'id="current-password"[^>]*aria-describedby="form-error"[^>]*aria-invalid="true"', bad.text)
    reg = client.post("/register", data={"csrf": _csrf(client), "email": "kim@example.com", "password": "short",
                                         "region": "New Jersey", "age": "yes", "terms": "yes"})
    assert 'aria-describedby="pw-rule form-error"' in reg.text and 'aria-invalid="true"' in reg.text
    assert 'id="new-password"' in reg.text
    assert 'tabindex="-1" autofocus' in reg.text
    assert 'aria-invalid' not in client.get("/login").text  # clean form is not marked invalid
    assert "autofocus" not in client.get("/login").text


def test_blocked_region_cannot_register(client, monkeypatch):
    monkeypatch.setenv("BLOCKED_REGIONS", "Washington")
    r = client.post("/register", data={"csrf": _csrf(client), "email": "w@example.com", "password": "long enough 1",
                                       "region": "Washington", "age": "yes", "terms": "yes"})
    assert r.status_code == 400 and "not available" in r.text


def test_free_credits_and_verification_gate(client, env):
    from web import db

    user = register(client, verify=False)
    assert db.balance(user["id"]) == 20 and not user["verified_at"]
    # One-shot flash after create (persistent banner remains until confirmed).
    first = client.get("/app").text
    assert "Account created. Confirm the link we sent to ann@example.com" in first
    assert "check spam" in first.lower()
    # Flash is consumed on first read; banner still names confirm, expiry and resend limit.
    app = client.get("/app").text
    assert "Confirm your email" in app and "Account created" not in app
    assert "expires in 3 days" in app and "resend up to three times an hour" in app
    assert "Send it again" in app
    write_board(env)
    r = post(client, "/app/prop/p0/unlock")
    assert r.headers["location"] == "/app/account"      # unconfirmed email cannot spend
    assert db.balance(user["id"]) == 20


def test_reopening_a_used_confirmation_link_says_the_email_is_already_confirmed(client, env):
    from starlette.testclient import TestClient

    register(client, verify=False)
    link = re.search(r'href="[^"]*(/verify\?token=[^"]+)"', client.get("/app").text).group(1)
    scanner = TestClient(env.app)                     # e.g. a mail filter that opens links first
    assert scanner.get(link, follow_redirects=False).headers["location"] == "/login"
    r = client.get(link, follow_redirects=False)
    assert r.headers["location"] == "/app"
    page = client.get("/app").text
    assert "Your email address is already confirmed." in page and "invalid or was already used" not in page
    stranger = TestClient(env.app).get(link)
    assert "already confirmed. Sign in to continue." in stranger.text
    bad = client.get("/verify?token=made-up", follow_redirects=False)
    assert bad.headers["location"] == "/app" and "already confirmed" in client.get("/app").text  # signed in and confirmed
    assert "invalid or was already used" in TestClient(env.app).get("/verify?token=made-up").text


def test_first_run_checklist_tracks_progress_then_disappears(client, env):
    register(client, verify=False)
    page = client.get("/app").text
    assert "Getting started" in page and "0 of 4 done" in page
    assert "Save research preferences" in page and 'href="/app/account#preferences"' in page
    assert "Nothing opened yet." in page and 'href="/app/explorer"' in page
    link = re.search(r'href="[^"]*(/verify\?token=[^"]+)"', page).group(1)
    client.get(link)
    write_board(env)
    post(client, "/app/prop/p0/unlock")
    page = client.get("/app").text
    assert "2 of 4 done" in page
    assert "Nothing opened yet." not in page  # first unlock removes the nudge
    post(client, "/app/watch", player="Player 0")
    page = client.get("/app").text
    assert "3 of 4 done" in page and "Save research preferences" in page
    post(client, "/app/account/preferences", **{"stats": "points", "teams": "", "min_edge": ""})
    assert "Getting started" not in client.get("/app").text


def test_mail_without_smtp_goes_to_the_outbox_with_the_disclosures(env):
    from web import mailer

    assert mailer.send("a@example.com", "Hello", "Body text") is False
    logged = mailer.OUTBOX.read_text(encoding="utf-8")
    assert "to=a@example.com subject=Hello" in logged and "Body text" in logged
    assert "21+" in logged and "1-800-GAMBLER" in logged


def test_mail_over_smtp_sends_the_footer_and_never_raises(env, monkeypatch):
    import smtplib

    from web import mailer

    sent = []

    class FakeSMTP:
        def __init__(self, host, port, timeout):
            sent.append(("connect", host, port))

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def starttls(self):
            pass

        def login(self, user, password):
            sent.append(("login", user))

        def send_message(self, msg):
            sent.append(("msg", msg["To"], msg.get_content()))

    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("SMTP_USER", "mailer")
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    assert mailer.send("b@example.com", "Hi", "Body") is True
    assert sent[0] == ("connect", "smtp.example.com", 587) and sent[1] == ("login", "mailer")
    assert sent[2][1] == "b@example.com" and "1-800-GAMBLER" in sent[2][2] and "21+" in sent[2][2]

    def down(*a, **k):
        raise OSError("connection refused")

    monkeypatch.setattr(smtplib, "SMTP", down)
    assert mailer.send("b@example.com", "Hi", "Body") is False


def test_login_logout_and_open_redirect(client):
    register(client, verify=False)
    client.post("/logout", data={"csrf": _csrf(client, "/app")})
    assert client.get("/app", follow_redirects=False).status_code == 303
    bad = client.post("/login?next=//evil.example", data={"csrf": _csrf(client, "/login"), "email": "ann@example.com",
                                                          "password": "wrong password"})
    assert bad.status_code == 400
    ok = client.post("/login?next=//evil.example", data={"csrf": _csrf(client, "/login"), "email": "ann@example.com",
                                                         "password": "correct horse 1"}, follow_redirects=False)
    assert ok.headers["location"] == "/app"


def test_login_form_keeps_next_in_a_hidden_field(client):
    register(client, verify=False)
    client.post("/logout", data={"csrf": _csrf(client, "/app")})
    form = client.get("/login?next=/app/account").text
    assert 'action="/login"' in form
    assert 'name="next" value="/app/account"' in form
    assert "Sessions end after 7 days without activity" in form
    assert "Too many wrong sign-in attempts" in form and "few minutes" in form
    # POST to /login with no query still honours the hidden field; open redirects stay blocked.
    ok = client.post("/login", data={"csrf": _csrf(client, "/login"), "email": "ann@example.com",
                                     "password": "correct horse 1", "next": "/app/explorer"}, follow_redirects=False)
    assert ok.headers["location"] == "/app/explorer"
    client.post("/logout", data={"csrf": _csrf(client, "/app")})
    blocked = client.post("/login", data={"csrf": _csrf(client, "/login"), "email": "ann@example.com",
                                          "password": "correct horse 1", "next": "//evil.example"}, follow_redirects=False)
    assert blocked.headers["location"] == "/app"


def test_signing_out_tells_the_browser_to_drop_cached_pages(client):
    register(client, verify=False)
    r = client.post("/logout", data={"csrf": _csrf(client, "/app")}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["clear-site-data"] == '"cache"'
    assert client.get("/app", follow_redirects=False).status_code == 303


def test_idle_session_ends_after_a_week_without_activity(client, monkeypatch):
    """Cookie max-age is 14 days; a week of silence ends the session on the server."""
    from web import app as webapp

    register(client, verify=False)
    account = client.get("/app/account").text
    assert "Sessions end after 7 days without activity" in account
    assert "up to 14 days" in account  # cookie max-age disclosed next to the idle rule
    clock = {"now": time.time()}
    monkeypatch.setattr(webapp.time, "time", lambda: clock["now"])
    assert client.get("/app").status_code == 200
    clock["now"] += webapp.IDLE_SECONDS - 60
    assert client.get("/app").status_code == 200  # still inside the idle window; seen refreshes
    clock["now"] += webapp.IDLE_SECONDS + 60
    gone = client.get("/app", follow_redirects=False)
    assert gone.status_code == 303 and gone.headers["location"].startswith("/login")
    login = client.get("/login")
    assert login.status_code == 200 and "week without activity" in login.text
    assert client.get("/app", follow_redirects=False).status_code == 303  # still signed out


def test_signed_in_visitors_skip_the_sign_in_and_sign_up_forms(client):
    register(client, verify=False)
    assert client.get("/login", follow_redirects=False).headers["location"] == "/app"
    assert client.get("/login?next=/app/account", follow_redirects=False).headers["location"] == "/app/account"
    assert client.get("/login?next=//evil.example", follow_redirects=False).headers["location"] == "/app"
    assert client.get("/register", follow_redirects=False).headers["location"] == "/app"
    assert client.get("/forgot", follow_redirects=False).headers["location"] == "/app"
    client.post("/logout", data={"csrf": _csrf(client, "/app")})
    assert client.get("/login", follow_redirects=False).status_code == 200
    assert client.get("/register", follow_redirects=False).status_code == 200
    assert client.get("/forgot", follow_redirects=False).status_code == 200


def test_old_password_hashes_still_work_and_are_upgraded_at_sign_in(client, env):
    import hashlib
    import secrets

    from web import db

    salt = secrets.token_bytes(16)
    legacy = f"scrypt${salt.hex()}${hashlib.scrypt(b'old password 1', salt=salt, n=2**14, r=8, p=1).hex()}"
    uid = db.create_user("legacy@example.com", "placeholder pw")
    db.update_user(uid, pw_hash=legacy)
    assert db.check_password("old password 1", legacy) and db.needs_rehash(legacy)
    fresh = db.hash_password("new password 1")
    assert fresh.startswith("scrypt$16384$8$5$") and not db.needs_rehash(fresh)

    r = client.post("/login", data={"csrf": _csrf(client, "/login"), "email": "legacy@example.com",
                                    "password": "old password 1"}, follow_redirects=False)
    assert r.status_code == 303
    upgraded = db.get_user(uid)["pw_hash"]
    assert upgraded.startswith("scrypt$16384$8$5$") and db.check_password("old password 1", upgraded)
    # A row edited to demand huge memory is refused instead of computed.
    assert not db.check_password("x", f"scrypt${2**20}$8$1${salt.hex()}$00")


def test_csrf_required_on_every_post(client, env):
    register(client)
    write_board(env)
    for path in ("/app/prop/p0/unlock", "/app/explorer/unlock", "/billing/checkout", "/app/account/delete",
                 "/app/account/preferences", "/logout"):
        assert client.post(path, data={"csrf": "forged"}).status_code == 403, path


def test_password_reset_is_single_use_and_ends_sessions(client):
    from web import db

    user = register(client)
    other = __import__("starlette.testclient", fromlist=["TestClient"]).TestClient(client.app)
    other.post("/login", data={"csrf": _csrf(other, "/login"), "email": "ann@example.com", "password": "correct horse 1"})
    assert other.get("/app", follow_redirects=False).status_code == 200
    token = db.make_token(user["id"], "reset", 3600)
    form = client.get(f"/reset?token={token}").text
    assert "signs out every device" in form.lower() and "sign in again" in form.lower()
    assert reset_post(client, token, "brand new pass 2").status_code == 303
    assert reset_post(client, token, "again again 3").status_code == 400
    assert other.get("/app", follow_redirects=False).status_code == 303   # old session signed out
    assert db.check_password("brand new pass 2", db.get_user(user["id"])["pw_hash"])


def test_sign_out_other_devices_keeps_this_one(client):
    from web import db

    user = register(client)
    other = __import__("starlette.testclient", fromlist=["TestClient"]).TestClient(client.app)
    other.post("/login", data={"csrf": _csrf(other, "/login"), "email": "ann@example.com", "password": "correct horse 1"})
    assert "Sign out other devices" in client.get("/app/account").text
    post(client, "/app/account/sessions", password="wrong password")
    assert "No device was signed out" in client.get("/app/account").text
    assert other.get("/app", follow_redirects=False).status_code == 200
    assert post(client, "/app/account/sessions", password="correct horse 1").status_code == 303
    assert "Every other device and browser was signed out" in client.get("/app/account").text
    assert other.get("/app", follow_redirects=False).status_code == 303
    assert client.get("/app", follow_redirects=False).status_code == 200
    assert db.query("SELECT 1 FROM audit WHERE actor_id=? AND action='sessions.revoke_others'", (user["id"],))
    assert client.post("/app/account/sessions", data={"csrf": "forged", "password": "correct horse 1"}).status_code == 403


def test_password_re_entry_on_account_is_capped_per_account(client):
    from web import db

    user = register(client)
    for path, field in (("/app/account/password", "current"), ("/app/account/sessions", "password"),
                        ("/app/account/delete", "password")):
        assert post(client, path, **{field: "wrong guess", "new": "brand new pass 2"}).status_code == 303
    for _ in range(2):
        assert post(client, "/app/account/sessions", password="wrong guess").status_code == 303
    blocked = post(client, "/app/account/password", current="correct horse 1", new="brand new pass 2")
    assert blocked.status_code == 429 and blocked.headers["retry-after"] == "900" and "Nothing was changed" in blocked.text
    assert db.check_password("correct horse 1", db.get_user(user["id"])["pw_hash"])
    assert post(client, "/app/account/delete", password="correct horse 1").status_code == 429
    assert db.get_user(user["id"]) is not None
    assert len(db.query("SELECT 1 FROM audit WHERE actor_id=? AND action='reauth.failed'", (user["id"],))) == 5
    assert "Wrong password entered on this page" in client.get("/app/account").text


def test_correct_password_re_entries_do_not_count_toward_the_cap(client):
    register(client)
    for i in range(8):
        assert post(client, "/app/account/sessions", password="correct horse 1").status_code == 303


def test_forgot_password_does_not_reveal_accounts(client):
    register(client, verify=False)
    known = client.post("/forgot", data={"csrf": _csrf(client, "/forgot"), "email": "ann@example.com"}).text
    unknown = client.post("/forgot", data={"csrf": _csrf(client, "/forgot"), "email": "nobody@example.com"}).text
    strip = lambda t: re.sub(r'<p class="flash note">.*?</p>|name="csrf" value="[^"]+"', "", t, flags=re.S)
    assert strip(known) == strip(unknown)


def test_forgot_password_rate_limit_names_the_hour_window(client):
    # Align with register's "Try again in an hour." so the customer knows how long to wait.
    form = client.get("/forgot").text
    assert "Up to five reset emails an hour from this network" in form
    assert "Try again in an hour if you hit the limit" in form
    replies = [client.post("/forgot", data={"csrf": _csrf(client, "/forgot"), "email": f"n{i}@example.com"})
               for i in range(6)]
    assert replies[-1].status_code == 429
    assert replies[-1].headers["retry-after"] == "3600" and replies[-1].headers["cache-control"] == "no-store"
    assert "Try again in an hour." in replies[-1].text


def test_login_rate_limit(client):
    register(client, verify=False)
    replies = [client.post("/login", data={"csrf": _csrf(client, "/login"), "email": "ann@example.com", "password": "nope"})
               for _ in range(12)]
    assert replies[-1].status_code == 429
    assert replies[-1].headers["retry-after"] == "600" and replies[-1].headers["cache-control"] == "no-store"
    assert "1-800-GAMBLER" in replies[-1].text and "retry-after" not in replies[0].headers


def test_login_limit_per_account_survives_changing_networks(client, monkeypatch):
    from web import app as webapp, db

    register(client, verify=False)
    codes = [client.post("/login", headers={"x-forwarded-for": f"10.0.0.{i}"},
                         data={"csrf": _csrf(client, "/login"), "email": "ann@example.com", "password": "nope"}).status_code
             for i in range(12)]
    assert codes[:10] == [400] * 10 and codes[-1] == 429
    other = client.post("/login", headers={"x-forwarded-for": "10.0.1.1"},
                        data={"csrf": _csrf(client, "/login"), "email": "bob@example.com", "password": "nope"})
    assert other.status_code == 400      # other accounts are unaffected

    checked = []
    monkeypatch.setattr(db, "check_password", lambda pw, stored: checked.append(stored) or False)
    client.post("/login", headers={"x-forwarded-for": "10.0.2.1"},
                data={"csrf": _csrf(client, "/login"), "email": "nobody@example.com", "password": "nope"})
    assert checked and checked[0].startswith("scrypt$")    # unknown email still pays for one hash
    assert webapp._dummy_hash


def test_rate_limit_store_forgets_idle_keys(env, monkeypatch):
    clock = [1_000_000.0]
    monkeypatch.setattr(env.time, "time", lambda: clock[0])
    env._swept[0] = clock[0]
    for i in range(500):                      # e.g. guesses spread over many made-up emails
        env._over(f"login-account:{i}@example.com", 10, 900)
    assert env._over("login:1.2.3.4", 1, 3600) is False
    assert env._over("login:1.2.3.4", 1, 3600) is True
    clock[0] += env.LONGEST_WINDOW - 10
    env._over("other", 10, 60)                # sweep runs, but nothing is old enough yet
    assert len(env._hits) == 502
    clock[0] += 400
    env._over("other", 10, 60)
    assert set(env._hits) == {"other"}        # idle keys are gone; limits still work afterwards
    assert env._over("login:1.2.3.4", 1, 3600) is False


# ---------------------------------------------------------------------------
# Credits
# ---------------------------------------------------------------------------

def test_credits_charge_once_and_never_for_reopening(client, env):
    from web import db

    user = register(client)
    write_board(env)
    page = client.get("/app/prop/p0").text
    assert "Open for 1 credit" in page and "Market consensus" not in page
    assert post(client, "/app/prop/p0/unlock").status_code == 303
    assert db.balance(user["id"]) == 19
    assert "Market consensus" in client.get("/app/prop/p0").text
    post(client, "/app/prop/p0/unlock")                     # double click
    assert db.balance(user["id"]) == 19
    post(client, "/app/explorer/unlock")
    post(client, "/app/explorer/unlock")
    assert db.balance(user["id"]) == 14
    assert "Locked" not in client.get("/app/explorer").text


def test_empty_board_unlock_never_charges_credits(client, env):
    """Missing board and a 0-line snapshot both refuse /app/explorer/unlock without spending."""
    from web import db, jobs

    user = register(client)
    assert db.balance(user["id"]) == 20
    assert post(client, "/app/explorer/unlock").status_code == 303
    assert db.balance(user["id"]) == 20
    assert not db.is_unlocked(user["id"], "board", "2026-11-15")
    missing = client.get("/app/explorer").text
    assert "No lines posted yet for this slate" in missing and "Nothing was charged" in missing
    # Snapshot on disk with zero rows is the same: still free, still no unlock row.
    write_board(env, rows=[])
    assert not jobs.has_priced_lines(jobs.load_board())
    before = db.balance(user["id"])
    assert post(client, "/app/explorer/unlock").status_code == 303
    assert db.balance(user["id"]) == before
    assert not db.is_unlocked(user["id"], "board", "2026-11-15")
    empty_rows = client.get("/app/explorer").text
    assert "No lines posted yet for this slate" in empty_rows and "Nothing was charged" in empty_rows
    assert "Open board for" not in empty_rows


def test_prop_unlock_on_missing_or_empty_board_never_charges(client, env):
    """Direct /app/prop/.../unlock must refuse without spending when the line (or board) is gone."""
    from web import db

    user = register(client)
    assert db.balance(user["id"]) == 20
    # No board file: invented id cannot be bought.
    missing = post(client, "/app/prop/ghost/unlock")
    assert missing.status_code == 303
    assert missing.headers["location"].startswith("/app/explorer")
    assert "Nothing was charged" in client.get("/app/explorer").text
    assert db.balance(user["id"]) == 20
    assert not db.query("SELECT 1 FROM unlocks WHERE user_id=?", (user["id"],))
    # 0-line snapshot: same refusal (no priced line to open).
    write_board(env, rows=[])
    empty = post(client, "/app/prop/p0/unlock")
    assert empty.status_code == 303
    assert "Nothing was charged" in client.get(empty.headers["location"]).text
    assert db.balance(user["id"]) == 20
    assert not db.is_unlocked(user["id"], "prop", "2026-11-15:p0")


def test_explorer_empty_slate_hides_unlock_offer(client, env):
    """A 0-line board file must show the empty state, never an unlock button."""
    from web import jobs

    register(client)
    write_board(env, rows=[])
    page = client.get("/app/explorer").text
    assert "No lines posted yet for this slate" in page
    assert "Open board for" not in page
    assert 'action="/app/explorer/unlock"' not in page
    assert "Nothing is charged" in page or "nothing is charged" in page
    assert "Last checked" in page
    # Verified customers poll so a scheduled fill appears without a manual reload.
    assert 'http-equiv="refresh" content="60"' in page
    jobs._remember_refresh("2026-11-15", {"status": "ok", "slate": "2026-11-15", "lines": 0, "attempt": 1})
    refreshed = client.get("/app/explorer").text
    assert "Scheduled refresh ok (0 lines)" in refreshed
    write_board(env)  # non-empty: stop polling; refresh note only on empty
    filled = client.get("/app/explorer").text
    assert 'http-equiv="refresh"' not in filled
    assert "Scheduled refresh" not in filled


def test_overview_empty_slate_says_board_is_free_until_lines_appear(client, env):
    register(client)
    write_board(env, rows=[])
    page = client.get("/app").text
    assert "No lines posted yet for this slate" in page
    assert "opening the board is free until lines appear" in page
    assert ">0<" in page or "class=\"big\">0</p>" in page
    assert "Check today&#39;s board once lines are posted (empty slates are free)" in page
    assert "Opening a line in the" not in page  # no paid-open nudge while empty
    assert "opening the board is not offered and nothing is charged" in page
    assert "Last checked" in page
    assert "Empty boards and empty Advisor runs are never charged" in page
    assert "cancel in the app under Account" in page
    # Preferences shortlist also stays empty without implying a paid board exists.
    post(client, "/app/account/preferences", **{"stats": "points", "teams": "ATL", "min_edge": "1"})
    short = client.get("/app").text
    assert "No lines posted yet for this slate" in short
    assert "nothing is charged while it is empty" in short
    # Missing board (no snapshot yet) points at the schedule, not only a customer-triggered scan.
    from web import jobs
    (jobs.BOARD_DIR / "2026-11-15.json").unlink(missing_ok=True)
    missing = client.get("/app").text
    assert "Boards refresh on a schedule" in missing
    assert "Empty slates are not charged" in missing


def test_opened_line_shows_why_matchup_panel_from_board_context(client, env):
    from web import db

    register(client)
    rows = [{
        "id": "p0", "player": "Why Player", "team": "AAA", "opponent": "BBB", "game_id": "g1", "prop": "points",
        "side": "over", "line": 22.5, "odds": -110, "venue": "Kalshi", "implied": 0.524, "market": 0.5,
        "market_lo": 0.48, "market_hi": 0.52, "venues": 3, "model_own": 0.5, "blended": 0.5, "weight": 0.0,
        "method": "market_blend", "edge": -0.024, "ev_per_100": -4.5, "confidence": "low", "projection": 23.0,
        "minutes": 33.0, "model_agrees": True, "warnings": [], "notes": "",
        "defense_rank": 4, "defense_stat_rank": 9, "recent_minutes": 31.2, "opponent_pace": 102.4,
    }]
    write_board(env, rows=rows)
    locked = client.get("/app/prop/p0").text
    assert "Why this matchup" not in locked
    post(client, "/app/prop/p0/unlock")
    page = client.get("/app/prop/p0").text
    assert "Why this matchup" in page
    assert "Opponent pace" in page and "102.4" in page
    assert "Opponent defense rank" in page and ">4<" in page
    assert "Defense vs points" in page and ">9<" in page
    assert "Recent minutes" in page and "31.2" in page
    assert "do not change the probability" in page
    assert db.balance(db.get_user(email="ann@example.com")["id"]) == 19
    # Unlocked line with no context still says so (missing context ≠ a broken unlock).
    bare = [{
        "id": "p1", "player": "Bare Player", "team": "AAA", "opponent": "BBB", "game_id": "g1", "prop": "points",
        "side": "over", "line": 10.5, "odds": -110, "venue": "Kalshi", "implied": 0.5, "market": 0.5,
        "market_lo": 0.5, "market_hi": 0.5, "venues": 1, "model_own": 0.5, "blended": 0.5, "weight": 0.0,
        "method": "market_blend", "edge": 0.0, "ev_per_100": 0.0, "confidence": "low", "projection": 10.0,
        "minutes": 20.0, "model_agrees": True, "warnings": [], "notes": "",
        "defense_rank": None, "defense_stat_rank": None, "recent_minutes": None, "opponent_pace": None,
    }]
    write_board(env, rows=bare)
    post(client, "/app/prop/p1/unlock")
    empty = client.get("/app/prop/p1").text
    assert "Why this matchup" in empty and "Matchup context is not available for this line" in empty
    assert "Opponent pace" not in empty


def test_every_charge_shows_a_receipt(client, env):
    register(client)
    write_board(env)
    post(client, "/app/prop/p0/unlock")
    assert "Charged 1 credit for Player 0 points over 20.5. You have 19 left." in client.get("/app/prop/p0").text
    post(client, "/app/prop/p0/unlock")
    assert "already opened Player 0 points over 20.5. Nothing was charged." in client.get("/app/prop/p0").text
    post(client, "/app/explorer/unlock")
    assert "Charged 5 credits for today&#39;s full board (2026-11-15). You have 14 left." in client.get("/app/explorer").text


def test_single_line_pages_say_when_the_board_costs_less(client, env):
    register(client)
    write_board(env)
    page = client.get("/app/prop/p0").text
    assert "Opening 5 or more lines today?" in page and "the same as 5 single lines, and opens all 3" in page
    assert "You have opened" not in client.get("/app/explorer").text
    post(client, "/app/prop/p0/unlock")
    post(client, "/app/prop/p1/unlock")
    assert ("You have opened 2 single lines today (2 credits). Those are not counted toward the board, so it only saves "
            "credits if you will open more than 5 other lines today.") in client.get("/app/explorer").text
    post(client, "/app/explorer/unlock")
    assert "You have opened" not in client.get("/app/explorer").text
    assert "Opening 5 or more" not in client.get("/app/prop/p2").text


def test_credit_history_downloads_as_csv_with_running_balance(client, env):
    import csv as _csv
    from web import db

    user = register(client)
    write_board(env)
    post(client, "/app/prop/p0/unlock")
    db.execute("INSERT INTO ledger (user_id, delta, reason, ref, created_at) VALUES (?,?,?,?,?)",
               (user["id"], 2, '=HYPERLINK("http://evil")', "x", time.time()))
    register(client.__class__(client.app), email="bob@example.com")
    account = client.get("/app/account").text
    assert 'href="/app/account/history.csv"' in account
    assert 'data-confirm="Download a CSV of every credit charge, refund and reset for this account?"' in account
    r = client.get("/app/account/history.csv")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    assert "attachment" in r.headers["content-disposition"] and r.headers["cache-control"] == "no-store"
    assert r.content.startswith(b"\xef\xbb\xbf")  # UTF-8 BOM for Excel
    assert r.headers["etag"].startswith('"') and len(r.headers["etag"]) == 34
    assert client.get("/app/account/history.csv", headers={"If-None-Match": r.headers["etag"]}).status_code == 304
    rows = list(_csv.reader(r.text.lstrip("\ufeff").splitlines()))
    assert rows[0] == ["When (UTC)", "What", "Credits", "Balance after"]
    assert [(w, c, b) for _, w, c, b in rows[1:]] == [
        ("Free plan credits", "20", "20"), ("Analysis: Player 0 points over 20.5", "-1", "19"),
        ("'=HYPERLINK(\"http://evil\")", "2", "21")]          # formula neutralised; other customers' rows absent
    signed_out = client.__class__(client.app).get("/app/account/history.csv", follow_redirects=False)
    assert signed_out.status_code == 303


def test_account_history_shows_the_balance_after_each_row(client, env):
    from web import db

    user = register(client)
    write_board(env)
    post(client, "/app/prop/p0/unlock")
    post(client, "/app/explorer/unlock")
    db.execute("INSERT INTO ledger (user_id, delta, reason, ref, created_at) VALUES (?,?,?,?,?)",
               (user["id"], 3, "Adjustment by support: test", "admin:1", time.time()))
    page = client.get("/app/account").text
    assert '<th scope="col">Balance after</th>' in page
    cells = re.findall(r'<tr><td>[^<]+</td><td>([^<]+)</td><td class="num[^"]*">([^<]+)</td><td class="num">(-?\d+)</td></tr>', page)
    assert cells == [("Adjustment by support: test", "+3", "17"), ("Full board for 2026-11-15", "-5", "14"),
                     ("Analysis: Player 0 points over 20.5", "-1", "19"), ("Free plan credits", "+20", "20")]
    assert cells[0][2] == str(db.balance(user["id"]))


def test_customers_see_when_their_credits_reset_and_to_what(client, env):
    from web import app as webapp, db

    user = register(client)
    when = webapp.day(float(user["credits_reset_at"]) + db.PERIOD_SECONDS)
    assert f"Back to 20 on {when}." in client.get("/app").text
    assert f"Your balance becomes 20 on {when}" in client.get("/app/account").text
    assert f"or wait until {when}, when your balance becomes 20" in client.get("/pricing?need=board").text
    assert f"Your balance becomes 20 on {when} (on your first visit from that day)." in client.get("/app").text
    assert "30 days after the last reset" not in client.get("/app").text

    end = time.time() + 10 * 86400
    db.update_user(user["id"], plan="pro", sub_status="active", period_end=end)
    assert db.next_reset(db.get_user(user["id"])) == (end, 200)
    db.update_user(user["id"], cancel_at_period_end=1)       # cancelled: drops to the free allowance
    assert db.next_reset(db.get_user(user["id"])) == (end, 20)
    db.update_user(user["id"], period_end=None)
    assert db.next_reset(db.get_user(user["id"])) is None
    assert "Back to" not in client.get("/app").text


def test_free_allowance_copy_comes_from_the_plan(client, env, monkeypatch):
    from web import db

    monkeypatch.setitem(db.PLANS, "free", {**db.PLANS["free"], "credits": 25})
    home = client.get("/").text
    assert "25 free credits every 30 days. No card needed. Credits have no cash value. 21+." in home
    assert "a month. No card" not in home


def test_pricing_search_description_comes_from_the_plans(client, env, monkeypatch):
    from web import db

    want = ("Free, Pro ($29/mo) and Power ($79/mo) for True Prob AI NBA props research. "
            "Adults 21+. Cancel any time; credits have no cash value.")
    page = client.get("/pricing").text
    assert f'<meta name="description" content="{want}">' in page and f'<meta property="og:description" content="{want}">' in page
    assert len(want) <= 160  # SERP snippets truncate around here
    monkeypatch.setitem(db.PLANS, "pro", {**db.PLANS["pro"], "price": 35})
    assert "Pro ($35/mo)" in client.get("/pricing").text


def test_insufficient_credits_charge_nothing(client, env):
    from web import db

    user = register(client)
    write_board(env)
    for i in range(4):
        assert db.spend(user["id"], "board", f"other-{i}") == "ok"
    assert db.balance(user["id"]) == 0
    r = post(client, "/app/prop/p1/unlock")
    assert r.headers["location"] == "/pricing?need=prop" and db.balance(user["id"]) == 0
    assert "Nothing was charged" in client.get("/pricing?need=prop").text


def test_concurrent_spending_cannot_overdraw(env):
    from web import db

    uid = db.create_user("race@example.com", "long password 1")
    results = []
    threads = [threading.Thread(target=lambda i=i: results.append(db.spend(uid, "board", f"r{i}"))) for i in range(12)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert results.count("ok") == 4 and db.balance(uid) == 0
    same = []
    db.grant_period(uid, "free", "test-refill")
    threads = [threading.Thread(target=lambda: same.append(db.spend(uid, "prop", "same"))) for _ in range(10)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert same.count("ok") == 1 and db.balance(uid) == 19


def test_refund_only_once_and_grants_idempotent(env):
    from web import db

    uid = db.create_user("r@example.com", "long password 1")
    assert db.spend(uid, "advisor", "run1") == "ok" and db.balance(uid) == 17
    assert db.refund(uid, "advisor", "run1", "failed") and db.balance(uid) == 20
    assert not db.refund(uid, "advisor", "run1", "failed") and db.balance(uid) == 20
    assert db.grant_period(uid, "pro", "inv_1") and db.balance(uid) == 200
    assert not db.grant_period(uid, "pro", "inv_1") and db.balance(uid) == 200
    db.spend(uid, "board", "x")
    assert db.grant_period(uid, "pro", "inv_2") and db.balance(uid) == 200     # no rollover


def test_free_credits_reset_every_30_days(env):
    from web import db

    uid = db.create_user("f@example.com", "long password 1")
    for i in range(4):
        db.spend(uid, "board", f"b{i}")
    db.refresh_free_credits(db.get_user(uid))
    assert db.balance(uid) == 0
    db.execute("UPDATE users SET credits_reset_at=?, created_at=? WHERE id=?", (time.time() - 31 * 86400, time.time() - 31 * 86400, uid))
    db.refresh_free_credits(db.get_user(uid))
    db.refresh_free_credits(db.get_user(uid))
    assert db.balance(uid) == 20


def test_advisor_run_on_empty_slate_does_not_charge(client, env, monkeypatch):
    from web import db

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    user = register(client)
    write_board(env, rows=[])
    # UI never offers a charged run while the slate is empty (missing board or 0 rows).
    empty_ui = client.get("/app/advisor").text
    assert "No lines posted yet for this slate" in empty_ui
    assert 'action="/app/advisor/run"' not in empty_ui
    assert "Run analysis for" not in empty_ui
    assert "nothing is charged while the slate is empty" in empty_ui
    assert post(client, "/app/advisor/run", band="balanced").status_code == 303
    assert db.balance(user["id"]) == 20
    page = client.get("/app/advisor").text
    assert "No lines posted yet for this slate" in page and "Nothing was charged" in page
    assert 'action="/app/advisor/run"' not in page


def test_failed_advisor_run_is_refunded(env, monkeypatch):
    from web import db, jobs

    uid = db.create_user("adv@example.com", "long password 1")
    monkeypatch.setattr(jobs, "RUN_INLINE", True)
    monkeypatch.setattr(jobs, "board_props", lambda slate: ["prop"])
    import engine.advisor.run as run_mod

    leak = "Error code: 401 - Incorrect API key provided: sk-proj-abc1****wxyz"
    monkeypatch.setattr(run_mod, "run_advisor", lambda *a, **k: (_ for _ in ()).throw(RuntimeError(leak)))
    run_id = jobs.start_advisor(uid, "2026-11-15", -250, 250)
    run = db.query("SELECT status, body FROM advisor_runs WHERE id=?", (run_id,))[0]
    assert run["status"] == "failed" and run["body"] == jobs.ADVISOR_FAILED and "sk-proj" not in run["body"]
    assert "sk-proj" in jobs.health(details=True)["errors"][f"advisor:{run_id}"]   # Admin still sees the cause
    assert db.balance(uid) == 20
    assert any(r["reason"].startswith("Refund") for r in db.history(uid))


def test_advisor_run_with_nothing_to_review_is_refunded(client, env, monkeypatch):
    from types import SimpleNamespace

    import engine.advisor.run as run_mod
    from web import db, jobs

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setattr(jobs, "RUN_INLINE", True)
    monkeypatch.setattr(jobs, "board_props", lambda slate: ["prop"])
    monkeypatch.setattr(run_mod, "run_advisor", lambda *a, **k: SimpleNamespace(ai_status=run_mod.AI_SKIPPED, picks=[]))
    user = register(client)
    write_board(env)
    page = client.get(post(client, "/app/advisor/run", band="favorites").headers["location"]).text
    assert "Nothing to review in that price range" in page and "credits were returned" in page
    assert "Generated by an AI model" not in page
    assert db.balance(user["id"]) == 20
    assert db.query("SELECT status FROM advisor_runs WHERE user_id=?", (user["id"],))[0]["status"] == "empty"
    assert any(r["reason"].startswith("Refund: no lines") for r in db.history(user["id"]))
    for path in ("/app", "/app/advisor"):
        assert "Nothing to review in that range, 3 credits returned" in client.get(path).text


def test_advisor_says_how_old_the_board_is_before_charging(client, env, monkeypatch):
    from web import jobs

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    register(client)
    board = write_board(env)
    page = client.get("/app/advisor").text
    assert "It reads today's board as it is now: 3 lines, read just now" in page and "Prices may have moved since." in page
    assert "to start a fresh scan first" not in page
    board["scanned_at"] = time.time() - jobs.BOARD_TTL - 60
    (jobs.BOARD_DIR / "2026-11-15.json").write_text(json.dumps(board), encoding="utf-8")
    page = client.get("/app/advisor").text
    assert "read 31 min ago" in page and '<a href="/app/explorer">Open the explorer</a> to start a fresh scan first.' in page


def test_advisor_run_status_reads_as_words():
    from web.app import run_status

    assert [run_status(s) for s in ("running", "done", "failed", "empty")] == [
        "Being written", "Ready", "Did not complete, 3 credits returned", "Nothing to review in that range, 3 credits returned"]


def test_one_advisor_run_at_a_time_and_double_submit_is_free(env, monkeypatch):
    from web import db, jobs

    uid = db.create_user("busy@example.com", "long password 1")
    monkeypatch.setattr(jobs, "board_props", lambda slate: ["prop"])
    monkeypatch.setattr(jobs, "_start", lambda name, work: True)     # the run stays "running"
    first = jobs.start_advisor(uid, "2026-11-15", -250, 250)
    second = jobs.start_advisor(uid, "2026-11-15", -250, 250)
    assert first == second and db.balance(uid) == 17
    assert len(db.query("SELECT 1 FROM advisor_runs WHERE user_id=?", (uid,))) == 1
    assert jobs.running_advisor(uid) == first


def test_advisor_double_click_says_nothing_was_charged(client, env, monkeypatch):
    from web import db, jobs

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setattr(jobs, "board_props", lambda slate: ["prop"])
    monkeypatch.setattr(jobs, "_start", lambda name, work: True)
    user = register(client)
    write_board(env)
    first = post(client, "/app/advisor/run", band="balanced")
    assert "Charged 3 credits" in client.get(first.headers["location"]).text
    again = post(client, "/app/advisor/run", band="balanced")
    assert again.headers["location"] == first.headers["location"]
    assert "still being written. Nothing was charged." in client.get(again.headers["location"]).text
    assert db.balance(user["id"]) == 17


def test_advisor_run_orphaned_by_a_restart_is_refunded(env):
    from web import db, jobs

    uid = db.create_user("orphan@example.com", "long password 1")
    run_id = db.execute("INSERT INTO advisor_runs (user_id, slate, status, created_at) VALUES (?,?,?,?)",
                        (uid, "2026-11-15", "running", time.time() - 3600))
    db.spend(uid, "advisor", str(run_id))
    fresh = db.execute("INSERT INTO advisor_runs (user_id, slate, status, created_at) VALUES (?,?,?,?)",
                       (uid, "2026-11-15", "running", time.time()))
    jobs.reap_advisor_runs(uid)
    jobs.reap_advisor_runs(uid)
    status = {r["id"]: r["status"] for r in db.query("SELECT id, status FROM advisor_runs WHERE user_id=?", (uid,))}
    assert status == {run_id: "failed", fresh: "running"}     # a just-started run is left alone
    assert db.balance(uid) == 20                              # refunded once


# ---------------------------------------------------------------------------
# Billing lifecycle
# ---------------------------------------------------------------------------

def test_subscription_lifecycle(client, env, monkeypatch):
    from web import billing, db

    user = register(client)
    subs = {"sub_1": subscription()}
    monkeypatch.setattr(billing, "fetch_subscription", lambda sid: subs[sid])
    created = {}

    def fake_checkout(u, plan, base):
        created.update(user=u["id"], plan=plan)
        db.update_user(u["id"], stripe_customer_id="cus_1")
        return "https://checkout.stripe.com/c/pay/test"

    monkeypatch.setattr(billing, "create_checkout", fake_checkout)
    r = post(client, "/billing/checkout", plan="pro")
    assert r.headers["location"].startswith("https://checkout.stripe.com/") and created == {"user": user["id"], "plan": "pro"}

    # The success redirect alone grants nothing; flash names renew-until-cancel up front.
    done = client.get("/app/account?checkout=done")  # follows redirect; flash is one-shot
    assert db.effective_plan(db.get_user(user["id"])) == "free"
    assert "renew monthly until you cancel" in done.text
    assert "Cancel or change plan" in done.text

    assert send_event(client, {"id": "evt_1", "type": "checkout.session.completed", "data": {"object": {
        "client_reference_id": str(user["id"]), "customer": "cus_1", "subscription": "sub_1"}}}).status_code == 200
    paid = {"id": "evt_2", "type": "invoice.paid", "data": {"object": {"id": "in_1", "subscription": "sub_1", "customer": "cus_1"}}}
    assert send_event(client, paid).json()["result"] == "ok"
    u = db.get_user(user["id"])
    assert db.effective_plan(u) == "pro" and db.balance(u["id"]) == 200
    assert send_event(client, paid).json()["result"] == "duplicate"     # Stripe retries
    assert db.balance(u["id"]) == 200
    account = client.get("/app/account").text
    assert "Pro" in account
    assert "Cancel or change plan" in account and "no support email required" in account
    assert "Manage billing" not in account
    assert "We will charge $29 on that date unless you cancel" in account
    assert 'href="/legal/subscription"' in account and 'href="/legal/refunds"' in account
    from web import mailer
    paid_mail = mailer.OUTBOX.read_text(encoding="utf-8")
    assert "Payment received: True Prob AI" in paid_mail
    assert "$29/month" in paid_mail and "renews monthly until you cancel" in paid_mail
    assert "Account > Cancel or change plan" in paid_mail and "Manage billing" not in paid_mail
    contact = client.get("/legal/contact").text
    assert "Account &gt; Cancel or change plan" in contact or "Account > Cancel or change plan" in contact
    assert "Manage billing" not in contact

    # Portal return flash (create_portal return_url lands here).
    portal_flash = client.get("/app/account?portal=back").text
    assert "Back from billing" in portal_flash
    assert "email a confirmation" in portal_flash and "paid-through date" in portal_flash

    # Renewal: a new invoice starts a new period without rollover.
    db.spend(u["id"], "board", "day1")
    send_event(client, {"id": "evt_3", "type": "invoice.paid", "data": {"object": {"id": "in_2", "subscription": "sub_1"}}})
    assert db.balance(u["id"]) == 200

    # Failed renewal pauses paid access.
    subs["sub_1"] = subscription(status="past_due")
    send_event(client, {"id": "evt_4", "type": "invoice.payment_failed", "data": {"object": {"id": "in_3", "subscription": "sub_1"}}})
    assert db.effective_plan(db.get_user(u["id"])) == "free"
    fail_mail = mailer.OUTBOX.read_text(encoding="utf-8")
    assert "Payment failed: True Prob AI" in fail_mail
    assert "Paid access pauses while the invoice is unpaid" in fail_mail
    assert "Account > Cancel or change plan to keep your plan" in fail_mail
    assert "Manage billing" not in fail_mail
    subs["sub_1"] = subscription()
    send_event(client, {"id": "evt_5", "type": "customer.subscription.updated", "data": {"object": {"id": "sub_1", "customer": "cus_1"}}})
    assert db.effective_plan(db.get_user(u["id"])) == "pro"

    # Cancel at period end: keeps the plan until it ends; email names that date.
    subs["sub_1"] = subscription(cancel=True)
    send_event(client, {"id": "evt_6", "type": "customer.subscription.updated", "data": {"object": {"id": "sub_1", "customer": "cus_1"}}})
    u = db.get_user(u["id"])
    assert u["cancel_at_period_end"] and db.effective_plan(u) == "pro"
    cancelled = client.get("/app/account").text
    assert "will not renew" in cancelled
    assert f"We emailed a cancellation confirmation to {u['email']}" in cancelled
    assert 'href="/legal/subscription"' in cancelled and 'href="/legal/refunds"' in cancelled
    cancel_mail = mailer.OUTBOX.read_text(encoding="utf-8")
    assert "Your True Prob AI cancellation is confirmed" in cancel_mail
    assert "will not renew" in cancel_mail
    assert "You keep your plan and credits until" in cancel_mail
    end_day = time.strftime("%b %d, %Y", time.gmtime(float(u["period_end"]))).replace(" 0", " ")
    assert end_day in cancel_mail

    ended = subscription(status="canceled", cancel=True)
    send_event(client, {"id": "evt_7", "type": "customer.subscription.deleted", "data": {"object": ended}})
    u = db.get_user(u["id"])
    assert db.effective_plan(u) == "free" and db.balance(u["id"]) == 20
    from web import mailer
    ended_mail = mailer.OUTBOX.read_text(encoding="utf-8")
    assert "back on the Free plan (20 credits every 30 days)" in ended_mail
    assert "no cash value" in ended_mail and "do not roll over" in ended_mail
    assert "pricing page" in ended_mail


def test_webhook_rejects_spoofed_and_unknown_prices(client, env, monkeypatch):
    from web import billing, db

    user = register(client)
    db.update_user(user["id"], stripe_customer_id="cus_9")
    event = {"id": "evt_x", "type": "invoice.paid", "data": {"object": {"id": "in_x", "subscription": "sub_9"}}}
    assert send_event(client, event, secret="whsec_attacker").status_code == 400
    assert client.post("/stripe/webhook", content=b"{}", headers={"stripe-signature": "t=1,v1=00"}).status_code == 400
    assert db.balance(user["id"]) == 20
    monkeypatch.setattr(billing, "fetch_subscription", lambda sid: subscription("sub_9", "cus_9", price="price_unknown"))
    send_event(client, event)
    assert db.effective_plan(db.get_user(user["id"])) == "free" and db.balance(user["id"]) == 20


def test_checkout_disabled_without_stripe_keys(client, env, monkeypatch):
    register(client)
    monkeypatch.delenv("STRIPE_SECRET_KEY")
    assert "Payments open soon" in client.get("/pricing").text
    assert post(client, "/billing/checkout", plan="pro").headers["location"] == "/pricing"


# ---------------------------------------------------------------------------
# Authorization
# ---------------------------------------------------------------------------

def test_admin_pages_hidden_from_customers(client, env):
    from web import db

    user = register(client)
    assert client.get("/admin").status_code == 404
    assert post(client, "/admin/credits", user_id=str(user["id"]), delta="1000", note="free money").status_code == 404
    assert db.balance(user["id"]) == 20


def test_admin_can_adjust_credits_with_audit(client, env):
    from web import db

    target = db.create_user("cust@example.com", "long password 1")
    register(client, email="boss@example.com")
    assert client.get("/admin").status_code == 200
    assert post(client, "/admin/credits", user_id=str(target), delta="15", note="goodwill").status_code == 303
    assert db.balance(target) == 35
    assert db.query("SELECT action FROM audit WHERE action='credits.adjust'")


def test_admin_shows_board_scheduler_and_last_refresh(client, env, monkeypatch):
    from web import jobs

    register(client, email="boss@example.com")
    monkeypatch.setattr(jobs, "_scheduler_thread", type("T", (), {"is_alive": lambda self: True})())
    jobs._remember_refresh("2026-11-15", {"status": "ok", "slate": "2026-11-15", "lines": 12, "attempt": 1})
    page = client.get("/admin").text
    assert "Board scheduler: running" in page
    assert "Last refresh: ok (12 lines)" in page

    jobs._remember_refresh("2026-11-15", {"status": "error", "slate": "2026-11-15",
                                          "error": "RuntimeError: feed down", "attempts": 3})
    failed = client.get("/admin").text
    assert "Last refresh: error" in failed and "RuntimeError: feed down" in failed
    assert client.get("/healthz").json()["jobs"]["last_refresh_error"] == "RuntimeError: feed down"
    assert 'action="/admin/refresh-board"' in failed and "Refresh board now" in failed


def test_admin_can_force_board_refresh_free_odds_only(client, env, monkeypatch):
    """Admin refresh-board runs jobs.refresh_board(force=True); customers cannot."""
    from web import db, jobs

    boss = register(client, email="boss@example.com")
    called = []
    monkeypatch.setattr(jobs, "refresh_board",
                        lambda force=False: called.append({"force": force})
                        or {"status": "ok", "slate": "2026-11-15", "lines": 4, "attempt": 1})
    page = client.get("/admin").text
    assert 'action="/admin/refresh-board"' in page and "Refresh board now" in page
    assert post(client, "/admin/refresh-board").status_code == 303
    assert called == [{"force": True}]
    assert "Board refresh ok (4 lines)" in client.get("/admin").text
    assert db.query("SELECT action FROM audit WHERE action='board.refresh'")

    # Scan off: refuse without calling refresh.
    db.set_flag(boss["id"], "scan", False)
    assert post(client, "/admin/refresh-board").status_code == 303
    assert len(called) == 1
    assert "Board scans are switched off" in client.get("/admin").text

    # Customers get a 404 (admin is not advertised).
    register(client, email="cust@example.com")
    assert post(client, "/admin/refresh-board").status_code == 404
    assert len(called) == 1


def test_admin_forms_answer_bad_input_with_400_not_a_crash(client, env):
    from web import db

    register(client, email="boss@example.com")
    assert post(client, "/admin/announce", body="Maintenance at 3 AM").status_code == 303
    note = db.query("SELECT id FROM announcements")[0]["id"]
    for bad in ("abc", "1.5", "-1", "1 OR 1=1"):
        r = post(client, "/admin/announce", hide=bad)
        assert r.status_code == 400 and "1-800-GAMBLER" in r.text, bad
    assert db.query("SELECT active FROM announcements WHERE id=?", (note,))[0]["active"] == 1
    assert post(client, "/admin/announce", hide=str(note)).status_code == 303
    assert db.query("SELECT active FROM announcements WHERE id=?", (note,))[0]["active"] == 0
    assert post(client, "/admin/credits", user_id="x", delta="5", note="n").status_code == 400
    assert post(client, "/admin/flag", key="nope", value="1").status_code == 400


def test_customers_cannot_see_each_others_analyses(client, env):
    from web import db

    other = db.create_user("other@example.com", "long password 1")
    run_id = db.execute("INSERT INTO advisor_runs (user_id, slate, status, body, created_at) VALUES (?,?,?,?,?)",
                        (other, "2026-11-15", "done", "secret analysis", time.time()))
    register(client)
    assert client.get(f"/app/advisor/{run_id}").status_code == 404


def test_account_deletion_erases_personal_data(client, env, monkeypatch):
    from web import billing, db

    cancelled = []
    monkeypatch.setattr(billing, "cancel_now", lambda u: cancelled.append(u["id"]))
    user = register(client)
    account = client.get("/app/account").text
    assert 'data-confirm="Delete your account for good? Any subscription is cancelled immediately with no refund for the current period, your personal data is erased, and this cannot be undone."' in account
    assert "Download your data first" in account
    assert "anonymous credit and billing ledger" in account
    post(client, "/app/watch", player="Player 0")
    db.set_preferences(user["id"], stats=["points"], teams=["ATL"], min_edge=1.0)
    assert post(client, "/app/account/delete", password="wrong").headers["location"] == "/app/account"
    r = post(client, "/app/account/delete", password="correct horse 1")
    assert r.status_code == 200 and "Account deleted" in r.text and cancelled == [user["id"]]
    assert "anonymous record of past credit and billing entries" in r.text
    assert r.headers.get("clear-site-data") == '"cache"'
    assert db.get_user(email="ann@example.com") is None
    assert not db.query("SELECT 1 FROM watchlist WHERE user_id=?", (user["id"],))
    assert db.get_preferences(user["id"])["updated_at"] is None
    assert client.get("/app", follow_redirects=False).status_code == 303


def test_research_preferences_feed_the_overview_shortlist(client, env):
    # Owner priority: saved stats/teams/thresholds → in-app shortlist (email alerts need owner).
    from web import app as webapp, db

    rows = [
        {"player": "A", "team": "ATL", "prop": "points", "edge": 0.03},
        {"player": "B", "team": "BOS", "prop": "points", "edge": 0.01},
        {"player": "C", "team": "ATL", "prop": "assists", "edge": 0.04},
    ]
    assert [r["player"] for r in webapp._shortlist_rows(rows, {"stats": ["points"], "teams": ["ATL"], "min_edge": 2})] == ["A"]
    assert webapp._shortlist_rows(rows, {"stats": [], "teams": [], "min_edge": None}) == []
    assert webapp._prefs_query({"stats": ["points"], "teams": ["ATL", "BOS"]}) == "prop=points&q=ATL+BOS"
    assert webapp._prefs_query({"stats": ["points"], "teams": ["ATL", "BOS"], "min_edge": 2.0}) == "prop=points&q=ATL+BOS&min_edge=2"
    assert webapp._prefs_query({"stats": [], "teams": [], "min_edge": 1.5}) == "min_edge=1.5"

    user = register(client)
    page = client.get("/app/account").text
    assert "Research preferences" in page and 'action="/app/account/preferences"' in page
    assert "Email alerts for this shortlist are not available yet" in page
    r = post(client, "/app/account/preferences", **{"stats": "points", "teams": "ATL, bos", "min_edge": "2"})
    # starlette TestClient: multiple values need a list — also accept single
    assert r.status_code == 303 and r.headers["location"].startswith("/app/account")
    prefs = db.get_preferences(user["id"])
    assert prefs["stats"] == ["points"] and prefs["teams"] == ["ATL", "BOS"] and prefs["min_edge"] == 2.0

    write_board(env, rows=[{
        "id": "p0", "player": "Short Player", "team": "ATL", "opponent": "WAS", "game_id": "g1", "prop": "points",
        "side": "over", "line": 20.5, "odds": -110, "venue": "Kalshi", "implied": 0.5, "market": 0.48,
        "market_lo": 0.47, "market_hi": 0.49, "venues": 2, "model_own": 0.5, "blended": 0.48, "weight": 0.0,
        "method": "market_blend", "edge": 0.025, "ev_per_100": 0.0, "confidence": "low", "projection": 21.0,
        "minutes": 30.0, "model_agrees": True, "warnings": [], "notes": "",
        "defense_rank": None, "defense_stat_rank": None, "recent_minutes": None, "opponent_pace": None,
    }, {
        "id": "p1", "player": "Other", "team": "BOS", "opponent": "NYK", "game_id": "g2", "prop": "assists",
        "side": "over", "line": 5.5, "odds": -110, "venue": "Kalshi", "implied": 0.5, "market": 0.5,
        "market_lo": 0.5, "market_hi": 0.5, "venues": 1, "model_own": 0.5, "blended": 0.5, "weight": 0.0,
        "method": "market_blend", "edge": 0.0, "ev_per_100": 0.0, "confidence": "low", "projection": 5.0,
        "minutes": 28.0, "model_agrees": True, "warnings": [], "notes": "",
        "defense_rank": None, "defense_stat_rank": None, "recent_minutes": None, "opponent_pace": None,
    }])
    overview = client.get("/app").text
    assert "Today's shortlist" in overview and "Short Player" in overview and "not a pick list" in overview
    assert "Open matching lines in the explorer" in overview
    assert 'href="/app/explorer?prop=points&amp;q=ATL+BOS&amp;min_edge=2"' in overview
    assert 'href="/app/prop/p0?from=' in overview and "prop%3Dpoints" in overview  # View restores the shortlist
    assert "Locked" in overview and "+2.5" not in overview  # gap stays paid until unlock
    assert "Other" not in overview or "assists" not in overview  # filtered out by stats+gap
    export = client.get("/app/account/data.json").json()
    assert export["preferences"]["stats"] == ["points"] and export["preferences"]["teams"] == ["ATL", "BOS"]
    explorer = client.get("/app/explorer").text
    assert "Apply my research preferences" in explorer
    assert "Open the board to apply the gap filter" in explorer
    assert "min_edge=2" in explorer
    db.spend(user["id"], "board", "2026-11-15")
    unlocked = client.get("/app").text
    assert "+2.5" in unlocked and "Locked" not in unlocked.split("Today's shortlist")[1].split("Watchlist")[0]
    # Gap filter is paid content: unlocked explorer honors min_edge from Apply preferences.
    filtered = client.get("/app/explorer?prop=points&min_edge=2").text
    assert "Short Player" in filtered and 'name="min_edge" value="2"' in filtered
    thin = client.get("/app/explorer?prop=points&min_edge=3").text
    assert "Short Player" not in thin and "No lines match these filters" in thin
    account = client.get("/app/account").text
    assert "Clear preferences" in account and 'name="clear" value="1"' in account
    assert 'data-confirm="Clear your saved research preferences? Overview will not build a shortlist until you save filters again."' in account
    post(client, "/app/account/preferences", clear="1")
    cleared = db.get_preferences(user["id"])
    assert cleared["stats"] == [] and cleared["teams"] == [] and cleared["min_edge"] is None
    assert "Save markets, teams or a minimum gap" in client.get("/app").text


def test_no_secrets_in_pages(client, env, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-live-should-never-show")
    register(client)
    for path in ("/", "/pricing", "/app", "/app/advisor", "/app/account"):
        text = client.get(path).text
        assert "sk-live-should-never-show" not in text and "sk_test_fake" not in text and WEBHOOK_SECRET not in text


def test_explorer_and_arbitrage_render_real_rows(client, env):
    from web import db, jobs

    user = register(client)
    write_board(env)
    db.spend(user["id"], "board", "2026-11-15")
    page = client.get("/app/explorer?prop=points&sort=player").text
    assert "Player 0" in page and "model weight" in page.lower()
    jobs.ARB_PATH.write_text(json.dumps({"arbs": [], "near": [], "maker": [], "scanned_at": time.time(), "seconds": 100, "stats": {
        "kalshi_events": 10, "polymarket_events": 20, "matched_games": 2, "confirmed_pairs": 1, "candidates": 3,
        "depth_checked": 3, "maker_pairs": 0, "book_errors": 0}}), encoding="utf-8")
    page = client.get("/app/arbitrage").text
    assert "Open for 5 credits" in page
    assert "This scan has 0 fillable and 0 real-but-small pairs" in page
    assert "opening still costs 5 credits" in page
    post(client, "/app/arbitrage/unlock")
    assert "None right now" in client.get("/app/arbitrage").text and db.balance(user["id"]) == 10


def test_arbitrage_rows_link_to_both_venues_rules(client, env):
    from web import db, jobs

    user = register(client)
    row = {"title": "Player X points over 20.5 [Kalshi+Polymarket prop]", "legs": ["kalshi: YES", "polymarket: NO"],
           "contracts": 100, "cost": 90.0, "profit": 8.0, "profit_if_slipped": 6.0, "interest": 0.1,
           "closes": "2026-11-16T03:00:00+00:00",
           "urls": ["https://kalshi.com/markets/kxnbapts", "https://polymarket.com/event/nba-x", "javascript:alert(1)"]}
    jobs.ARB_PATH.parent.mkdir(parents=True, exist_ok=True)
    jobs.ARB_PATH.write_text(json.dumps({"arbs": [row], "near": [], "maker": [], "scanned_at": time.time(), "seconds": 100,
                                         "stats": {"kalshi_events": 1, "polymarket_events": 1, "matched_games": 0,
                                                   "confirmed_pairs": 0, "candidates": 1}}), encoding="utf-8")
    db.spend(user["id"], "arbitrage", "2026-11-15")
    page = client.get("/app/arbitrage").text
    assert 'href="https://kalshi.com/markets/kxnbapts"' in page and 'href="https://polymarket.com/event/nba-x"' in page
    assert "javascript:" not in page and "Read the settlement rules on" in page


def test_wide_tables_scroll_in_their_own_keyboard_reachable_box(client, env):
    from web import db

    user = register(client)
    write_board(env)
    db.spend(user["id"], "board", "2026-11-15")
    for page in (client.get("/app/explorer").text, client.get("/performance").text):
        assert re.search(r'<div class="table-scroll" role="region" aria-label="[^"]+" tabindex="0">\s*<table class="data', page)
    db.set_preferences(user["id"], stats=["points"], teams=[], min_edge=None)
    post(client, "/app/watch", player="Player 0")
    overview = client.get("/app").text
    assert 'aria-label="Today\'s shortlist"' in overview and 'aria-label="Watchlist lines today"' in overview
    assert re.search(r'aria-label="Today\'s shortlist"[^>]*>\s*<table class="data', overview)
    assert re.search(r'aria-label="Watchlist lines today"[^>]*>\s*<table class="data', overview)


def test_repeated_row_links_name_the_line_they_open(client, env):
    from web import db

    user = register(client)
    write_board(env)
    hidden = r'<span class="visually-hidden">{}</span>'
    page = client.get("/app/explorer").text
    assert 'Open, 1 credit' + hidden.format(": Player 2 points over 20.5") in page
    db.spend(user["id"], "board", "2026-11-15")
    assert 'Details' + hidden.format(": Player 0 points over 20.5") in client.get("/app/explorer").text
    post(client, "/app/watch", player="Player 1")
    page = client.get("/app").text
    assert 'View' + hidden.format(" Player 1 points over 20.5") in page
    assert 'Remove' + hidden.format(" Player 1 from your watchlist") in page and "aria-label=\"Stop watching" not in page


def test_a_gap_that_rounds_to_zero_reads_as_zero_in_no_colour(client, env):
    from web import app as webapp, db

    assert [webapp.gap(e) for e in (0.0123, -0.0004, 0.0004, 0.0, -0.024)] == ["+1.2", "0.0", "0.0", "0.0", "-2.4"]
    assert [webapp.gap_tone(e) for e in (0.0123, -0.0004, 0.0004, -0.024)] == ["pos", "", "", "neg"]
    user = register(client)
    board = write_board(env)
    board["rows"][0]["edge"] = -0.0004
    (env.jobs.BOARD_DIR / "2026-11-15.json").write_text(json.dumps(board), encoding="utf-8")
    db.spend(user["id"], "board", "2026-11-15")
    assert '<span class="">0.0</span>' in client.get("/app/explorer").text
    assert '<dd class="">0.0 points</dd>' in client.get("/app/prop/p0").text
    assert '<span class="neg">-2.4</span>' in client.get("/app/explorer").text


def test_locked_board_does_not_leak_gap_order(client, env):
    from web import db

    user = register(client)
    board = write_board(env)
    for i, r in enumerate(board["rows"]):
        r["player"], r["edge"] = ["Zed", "Amy", "Max"][i], [0.20, -0.05, 0.01][i]
    write_board(env, board["rows"])
    order = lambda t: [n for n in re.findall(r'>(Zed|Amy|Max)</a>', t)]
    assert order(client.get("/app/explorer?sort=edge&backed=1").text) == ["Amy", "Max", "Zed"]   # alphabetical while locked
    db.spend(user["id"], "board", "2026-11-15")
    assert order(client.get("/app/explorer?sort=edge").text) == ["Zed", "Max", "Amy"]           # by gap once paid


def test_explorer_filter_form_is_labelled_for_search_and_mobile_keyboards(client, env):
    register(client)
    write_board(env)
    page = client.get("/app/explorer").text
    assert 'role="search" aria-label="Filter today\'s lines"' in page or 'role="search" aria-label="Filter today&#39;s lines"' in page
    assert 'name="q"' in page and 'enterkeyhint="search"' in page and 'autocapitalize="none"' in page
    assert 'autocomplete="off"' in page and 'spellcheck="false"' in page
    assert 'name="watch"' not in page  # no empty watchlist checkbox


def test_explorer_can_group_lines_by_team_for_research(client, env):
    # Owner priority: team view as a research tool only (no hit-count bragging).
    from web import app as webapp, db

    assert webapp._team_groups([{"team": "BOS", "id": "1"}, {"team": "ATL", "id": "2"}, {"team": "BOS", "id": "3"}]) == [
        ("ATL", [{"team": "ATL", "id": "2"}]),
        ("BOS", [{"team": "BOS", "id": "1"}, {"team": "BOS", "id": "3"}]),
    ]
    register(client)
    rows = []
    for i, (team, opp) in enumerate((("ATL", "WAS"), ("ATL", "WAS"), ("BOS", "NYK"))):
        rows.append({
            "id": f"p{i}", "player": f"Player {i}", "team": team, "opponent": opp, "game_id": f"g{team}",
            "prop": "points", "side": "over", "line": 20.5 + i, "odds": -110, "venue": "Kalshi",
            "implied": 0.524, "market": 0.5, "market_lo": 0.48, "market_hi": 0.52, "venues": 3,
            "model_own": 0.55, "blended": 0.5, "weight": 0.0, "method": "market_blend", "edge": -0.024,
            "ev_per_100": -4.5, "confidence": "low", "projection": 21.0, "minutes": 32.0,
            "model_agrees": True, "warnings": [], "notes": "note",
            "defense_rank": None, "defense_stat_rank": None, "recent_minutes": None, "opponent_pace": None,
        })
    write_board(env, rows=rows)
    page = client.get("/app/explorer?view=team").text
    assert 'name="view" value="team"' in page and 'checked' in page
    assert "Grouped by team for research" in page and "not a pick list" in page
    assert 'id="team-1"' in page and ">ATL<" in page and ">BOS<" in page
    assert 'aria-label="Teams on this slate"' in page and 'href="#team-1"' in page and 'href="#team-2"' in page
    assert "Jump to a team" in page and "X of Y" not in page and "of Y hit" not in page
    db.spend(db.get_user(email="ann@example.com")["id"], "board", "2026-11-15")
    assert "Player 0" in client.get("/app/explorer?view=team").text


def test_explorer_search_matches_any_space_separated_team_or_player_token(client, env):
    # Apply preferences puts several teams in q (ATL+BOS); a single substring miss left those boards empty.
    from web import app as webapp

    rows = [
        {"player": "A", "team": "ATL", "prop": "points", "odds": -110, "edge": 0.02, "model_agrees": True, "weight": 0},
        {"player": "B", "team": "BOS", "prop": "points", "odds": -110, "edge": 0.01, "model_agrees": True, "weight": 0},
        {"player": "C", "team": "NYK", "prop": "points", "odds": -110, "edge": 0.0, "model_agrees": True, "weight": 0},
    ]
    assert [r["player"] for r in webapp._filter_rows(rows, {"q": "ATL BOS"})] == ["A", "B"]
    assert [r["player"] for r in webapp._filter_rows(rows, {"q": "bos"})] == ["B"]
    register(client)
    write_board(env, rows=[{
        "id": f"p{i}", "player": name, "team": team, "opponent": "WAS", "game_id": f"g{i}", "prop": "points",
        "side": "over", "line": 20.5, "odds": -110, "venue": "Kalshi", "implied": 0.5, "market": 0.5,
        "market_lo": 0.5, "market_hi": 0.5, "venues": 1, "model_own": 0.5, "blended": 0.5, "weight": 0.0,
        "method": "market_blend", "edge": 0.0, "ev_per_100": 0.0, "confidence": "low", "projection": 21.0,
        "minutes": 30.0, "model_agrees": True, "warnings": [], "notes": "",
        "defense_rank": None, "defense_stat_rank": None, "recent_minutes": None, "opponent_pace": None,
    } for i, (name, team) in enumerate((("Hawk", "ATL"), ("Celtic", "BOS"), ("Knick", "NYK")))])
    page = client.get("/app/explorer?q=ATL+BOS").text
    assert "Hawk" in page and "Celtic" in page and "Knick" not in page
    assert "2 of 3 lines match." in page


def test_explorer_can_filter_to_the_customers_watchlist(client, env):
    # Reddit prop-tool users lean on filters to cut noise; watchlist is the shortlist they already built.
    register(client)
    write_board(env)
    post(client, "/app/watch", player="Player 0")
    page = client.get("/app/explorer").text
    assert 'name="watch" value="1"' in page and "Only my watchlist" in page
    short = client.get("/app/explorer?watch=1").text
    assert "Player 0" in short and "Player 1" not in short
    assert "1 of 3 lines match." in short and 'href="/app/explorer">Clear filters</a>' in short
    # Phantom watch=1 with an empty list is ignored so the board does not go blank.
    post(client, "/app/watch", player="Player 0", remove="1")
    assert "Player 1" in client.get("/app/explorer?watch=1").text and 'name="watch"' not in client.get("/app/explorer?watch=1").text


def test_explorer_filters_can_be_cleared_and_never_end_in_a_blank_table(client, env):
    register(client)
    board = write_board(env)
    for r, odds in zip(board["rows"], (-150, 120, 300)):
        r["odds"] = odds
    write_board(env, board["rows"])
    page = client.get("/app/explorer").text
    assert "3 of 3 lines match." in page and "Clear filters" not in page
    page = client.get("/app/explorer?min_odds=200&max_odds=-200").text                   # typed the wrong way round
    assert "2 of 3 lines match." in page and 'href="/app/explorer">Clear filters</a>' in page
    assert 'name="min_odds" value="-200"' in page and 'name="max_odds" value="200"' in page
    page = client.get("/app/explorer?q=nobody").text
    assert "No lines match these filters" in page and "Today's board has 3 lines" in page
    assert '<table class="data board">' not in page
    assert "Clear filters" not in client.get("/app/explorer?backed=1").text              # ignored while the board is locked


def test_unlocking_the_board_keeps_the_filters_the_customer_had_on(client, env):
    from web import app as webapp, db

    register(client)
    write_board(env)
    filtered = client.get("/app/explorer?q=Player+0&prop=points").text
    assert 'name="back" value="/app/explorer?q=Player+0&amp;prop=points"' in filtered
    assert webapp._explorer_back({"back": "/app/explorer?q=Player+0&prop=points"}) == "/app/explorer?q=Player+0&prop=points"
    assert webapp._explorer_back({"back": "https://evil.example/"}) == "/app/explorer"
    assert webapp._explorer_back({"back": "/login"}) == "/app/explorer"
    r = post(client, "/app/explorer/unlock", back="/app/explorer?q=Player+0&prop=points")
    assert r.headers["location"] == "/app/explorer?q=Player+0&prop=points"
    assert db.is_unlocked(db.get_user(email="ann@example.com")["id"], "board", "2026-11-15")
    # Off-path back values are ignored so a crafted form cannot bounce elsewhere after the spend.
    assert post(client, "/app/explorer/unlock", back="/pricing").headers["location"] == "/app/explorer"


def test_line_page_back_link_keeps_the_explorer_filters(client, env):
    from urllib.parse import quote

    from web import app as webapp

    register(client)
    write_board(env)
    here = "/app/explorer?q=Player+0&prop=points"
    page = client.get(here).text
    assert f'href="/app/prop/p0?from={quote(here, safe="")}"' in page
    assert webapp._safe_explorer_path(here) == here
    assert webapp._safe_explorer_path("https://evil.example/") == "/app/explorer"
    assert webapp._safe_explorer_path("/login") == "/app/explorer"
    prop = client.get(f"/app/prop/p0?from={quote(here, safe="")}").text
    assert 'href="/app/explorer?q=Player+0&amp;prop=points"' in prop and "Back to the explorer" in prop
    assert 'name="from" value="/app/explorer?q=Player+0&amp;prop=points"' in prop  # unlock keeps the shortlist
    unlocked = post(client, "/app/prop/p0/unlock", **{"from": here})
    assert unlocked.headers["location"] == f"/app/prop/p0?from={quote(here, safe="")}"
    assert post(client, "/app/prop/p1/unlock", **{"from": "/pricing"}).headers["location"] == "/app/prop/p1"


def test_tests_never_write_a_session_key_file(env, monkeypatch, tmp_path):
    from web import db

    monkeypatch.setattr(db, "ROOT", tmp_path)
    assert env._secret_key() and not (tmp_path / "data" / ".secret_key").exists()
    monkeypatch.delenv("SECRET_KEY")
    env._secret_key()                                   # local runs without SECRET_KEY still get a file key
    assert (tmp_path / "data" / ".secret_key").exists()


def test_tests_never_write_to_the_real_prediction_ledger(tmp_path):
    from datetime import date
    from pathlib import Path

    import engine.prediction_ledger as ledger
    from tests.test_advisor import make_prop

    real = Path(ledger.__file__).resolve().parents[1] / "data" / "predictions"
    path = ledger.save_pregame_predictions(date(2030, 1, 1), [make_prop("Fixture Player")])
    assert path.parent == tmp_path / "predictions" and not (real / "2030-01-01.json").exists()


def test_committed_pregame_ledgers_from_nov_15_hold_no_test_fixtures():
    from pathlib import Path

    folder = Path(__file__).resolve().parents[1] / "data" / "predictions"
    for path in folder.glob("????-??-??.json"):
        if path.name >= "2026-11-15":
            rows = json.loads(path.read_text(encoding="utf-8"))
            assert not [r for r in rows if str(r.get("game_id")) in {"g1", "g2", "g3"}], path.name


def test_prop_row_keeps_every_probability_separate():
    from tests.test_advisor import make_prop
    from web.jobs import prop_row

    p = make_prop("Zero Weight", odds=150, edge=0.02, true_prob=0.42)
    p.market_probability, p.raw_model_probability, p.model_weight = 0.42, 0.30, 0.0
    row = prop_row(p)
    assert row["implied"] == pytest.approx(0.40) and row["market"] == 0.42 and row["blended"] == 0.42
    assert row["model_own"] == 0.30 and row["weight"] == 0.0 and row["model_agrees"] is False
    assert row["ev_per_100"] == pytest.approx(100 * (0.42 * 2.5 - 1))
    assert row["defense_rank"] is None and row["opponent_pace"] is None


def test_prop_row_carries_why_context_for_the_line_page():
    from tests.test_advisor import make_prop
    from web.jobs import prop_row

    p = make_prop("Why Player", odds=-110, edge=0.0, true_prob=0.52)
    p.why_context = {"defense_rank": 7, "defense_stat_rank": 12, "recent_minutes": 31.5, "opponent_pace": 101.2}
    row = prop_row(p)
    assert row["defense_rank"] == 7 and row["defense_stat_rank"] == 12
    assert row["recent_minutes"] == 31.5 and row["opponent_pace"] == 101.2


def test_arbitrage_shows_both_close_dates_and_flags_reviewed_pairs_with_different_deadlines(client, env):
    from web import db, jobs

    user = register(client)
    base = {"legs": ["kalshi: YES", "polymarket: NO"], "contracts": 100, "cost": 90.0, "profit": 8.0,
            "profit_if_slipped": 6.0, "interest": 0.1, "urls": []}
    game = {**base, "title": "A vs B [Kalshi+Polymarket]: A", "closes": "2026-11-29T00:00:00+00:00", "close_gap_days": 13.0,
            "close_by_venue": {"Kalshi": "2026-11-29T00:00:00+00:00", "Polymarket": "2026-11-16T00:00:00+00:00"}}
    reviewed = {**base, "title": "Leaves office? [confirmed pair]", "closes": "2027-12-31T00:00:00+00:00", "close_gap_days": 365.0,
                "close_by_venue": {"Kalshi": "2027-12-31T00:00:00+00:00", "Polymarket": "2026-12-31T00:00:00+00:00"}}
    same_day = {**base, "title": "C vs D [Kalshi+Polymarket]: C", "closes": "2026-11-16T05:00:00+00:00", "close_gap_days": 0.1,
                "close_by_venue": {"Kalshi": "2026-11-16T05:00:00+00:00", "Polymarket": "2026-11-16T03:00:00+00:00"}}
    jobs.ARB_PATH.parent.mkdir(parents=True, exist_ok=True)
    jobs.ARB_PATH.write_text(json.dumps({"arbs": [game, reviewed], "near": [same_day], "maker": [], "scanned_at": time.time(),
                                         "seconds": 100, "stats": {"kalshi_events": 1, "polymarket_events": 1, "matched_games": 1,
                                                                   "confirmed_pairs": 1, "candidates": 3}}), encoding="utf-8")
    db.spend(user["id"], "arbitrage", "2026-11-15")
    page = client.get("/app/arbitrage").text
    assert "Kalshi 2026-11-29, Polymarket 2026-11-16" in page
    assert "Kalshi 2027-12-31, Polymarket 2026-12-31" in page
    assert page.count("Deadlines 365 days apart") == 1 and "Deadlines 13 days" not in page
    assert "Kalshi 2026-11-16" not in page        # same calendar day: one date only


def test_arbitrage_dollars_put_the_sign_first_and_colour_only_real_gains_or_losses(client, env):
    from web import app as webapp, db, jobs

    assert [webapp.usd(v) for v in (1234.5, -0.42, -0.004, 0, None)] == ["$1,234.50", "-$0.42", "$0.00", "$0.00", "$0.00"]
    assert [webapp.usd_tone(v) for v in (1.0, -0.42, -0.004, 0)] == ["pos", "neg", "", ""]
    user = register(client)
    row = lambda slipped: {"title": "A vs B [Kalshi+Polymarket]: A", "legs": ["kalshi: YES", "polymarket: NO"], "contracts": 1500,
                           "cost": 1400.0, "profit": 3.25, "profit_if_slipped": slipped, "interest": None, "urls": []}
    jobs.ARB_PATH.parent.mkdir(parents=True, exist_ok=True)
    jobs.ARB_PATH.write_text(json.dumps({"arbs": [], "near": [row(-0.42), row(0.001)], "maker": [], "scanned_at": time.time(),
                                         "seconds": 100, "stats": {"kalshi_events": 1, "polymarket_events": 1, "matched_games": 1,
                                                                   "confirmed_pairs": 0, "candidates": 2}}), encoding="utf-8")
    db.spend(user["id"], "arbitrage", "2026-11-15")
    page = client.get("/app/arbitrage").text
    assert '<td class="num neg">-$0.42</td>' in page and '<td class="num ">$0.00</td>' in page and "$-" not in page
    assert '<td class="num">$1,400.00</td>' in page and '<td class="num pos">$3.25</td>' in page


def test_scan_error_text_stays_off_public_and_customer_pages(client, env, monkeypatch):
    from web import jobs

    secret = "HTTPError: 401 for url https://api.example.com/odds?apiKey=abc123"
    monkeypatch.setitem(jobs._errors, "board", secret)
    health = client.get("/healthz").json()
    assert health["jobs"]["errors"] == ["board"] and "abc123" not in json.dumps(health)
    register(client)
    page = client.get("/app/explorer").text
    assert "The last scan stopped on our side" in page and "abc123" not in page
    client.cookies.clear()
    register(client, email="boss@example.com")
    assert "abc123" in client.get("/admin").text


def test_production_refuses_to_start_without_base_url(env, monkeypatch):
    monkeypatch.setattr(env, "PRODUCTION", True)
    monkeypatch.delenv("BASE_URL", raising=False)
    with pytest.raises(RuntimeError, match="BASE_URL"):
        env._require_base_url()
    monkeypatch.setenv("BASE_URL", "https://trueprob.example")
    env._require_base_url()


def test_reset_link_uses_base_url_not_the_host_header(client, env, monkeypatch):
    from web import mailer

    register(client)
    monkeypatch.setenv("BASE_URL", "https://trueprob.example")
    client.post("/forgot", data={"csrf": _csrf(client, "/forgot"), "email": "ann@example.com"}, headers={"host": "evil.example"})
    mail = mailer.OUTBOX.read_text(encoding="utf-8")
    assert "https://trueprob.example/reset?token=" in mail and "evil.example" not in mail


def test_owner_is_emailed_when_the_password_is_changed_or_reset(client, env):
    from web import db, mailer

    user = register(client)
    subject = "subject=Your True Prob AI password was changed"
    post(client, "/app/account/password", current="wrong one here", new="brand new pass 2")
    assert subject not in mailer.OUTBOX.read_text(encoding="utf-8")
    post(client, "/app/account/password", current="correct horse 1", new="brand new pass 2")
    assert mailer.OUTBOX.read_text(encoding="utf-8").count(subject) == 1
    token = db.make_token(user["id"], "reset", 3600)
    reset_post(client, token, "third pass 333")
    mail = mailer.OUTBOX.read_text(encoding="utf-8")
    assert mail.count(subject) == 2 and "/forgot" in mail and "third pass" not in mail and "1-800-GAMBLER" in mail


def test_password_notice_names_a_support_address_only_when_one_is_set(client, env, monkeypatch):
    from web import mailer

    monkeypatch.delenv("SUPPORT_EMAIL", raising=False)
    register(client)
    post(client, "/app/account/password", current="correct horse 1", new="brand new pass 2")
    mail = mailer.OUTBOX.read_text(encoding="utf-8")
    assert "/forgot." in mail and "write to" not in mail and "example.com" not in mail.replace("ann@example.com", "")
    monkeypatch.setenv("SUPPORT_EMAIL", "help@trueprob.example")
    post(client, "/app/account/password", current="brand new pass 2", new="third new pass 3")
    assert "/forgot and write to help@trueprob.example." in mailer.OUTBOX.read_text(encoding="utf-8")


def test_a_new_password_or_signing_out_others_voids_every_other_reset_link(client, env):
    from web import db

    user = register(client)
    reset = lambda token: reset_post(client, token, "fresh password 9").status_code
    first, second = db.make_token(user["id"], "reset", 3600), db.make_token(user["id"], "reset", 3600)
    verify_token = db.make_token(user["id"], "verify", 3600)
    assert reset(first) == 303 and reset(second) == 400
    assert db.use_token(verify_token, "verify") == user["id"]   # only reset links are voided
    register(client, email="bea@example.com")
    bea = db.get_user(email="bea@example.com")
    for path, data in (("/app/account/password", {"current": "correct horse 1", "new": "brand new pass 2"}),
                       ("/app/account/sessions", {"password": "brand new pass 2"})):
        token = db.make_token(bea["id"], "reset", 3600)
        assert post(client, path, **data).status_code == 303
        assert db.use_token(token, "reset") is None, path


def test_spent_and_expired_one_time_links_are_deleted_not_kept(env):
    from web import db

    uid = db.create_user("tok@example.com", "long password 1")
    used, expired, live = (db.make_token(uid, "reset", 3600), db.make_token(uid, "verify", 3600),
                           db.make_token(uid, "verify", 3600))
    db.execute("UPDATE tokens SET expires_at=? WHERE token_hash=?", (time.time() - 1, db._token_hash(expired)))
    assert db.use_token(used, "reset") == uid
    assert len(db.query("SELECT 1 FROM tokens")) == 3
    fresh = db.make_token(uid, "reset", 3600)
    hashes = {r["token_hash"] for r in db.query("SELECT token_hash FROM tokens")}
    assert hashes == {db._token_hash(live), db._token_hash(fresh)}
    assert db.use_token(used, "reset") is None and db.use_token(expired, "verify") is None   # still refused
    assert db.use_token(live, "verify") == uid and db.use_token(fresh, "reset") == uid


def test_reset_emails_are_capped_per_account_without_revealing_it(client, env):
    from web import mailer

    register(client)
    pages = []
    for i in range(5):
        env._hits.pop("forgot:testclient", None)   # a new network each time
        pages.append(client.post("/forgot", data={"csrf": _csrf(client, "/forgot"), "email": "Ann@Example.com "}))
    assert all(p.status_code == 200 for p in pages) and len({re.sub(r'<p class="flash note">Development mode.*?</p>', "", p.text) for p in pages}) == 1
    assert mailer.OUTBOX.read_text(encoding="utf-8").count("subject=Reset your True Prob AI password") == 3


def test_server_error_page_is_html_with_the_disclosures(env, monkeypatch):
    from starlette.testclient import TestClient
    from web import jobs

    monkeypatch.setattr(jobs, "load_board", lambda *a: 1 / 0)
    r = TestClient(env.app, raise_server_exceptions=False).get("/")
    assert r.status_code == 500 and r.headers["content-type"].startswith("text/html")
    assert "21+" in r.text and "1-800-GAMBLER" in r.text and "Nothing was charged" in r.text
    assert "ZeroDivisionError" not in r.text and 'name="robots" content="noindex"' in r.text
    assert 'href="/legal/terms"' in r.text and 'href="/legal/contact"' in r.text
    assert r.headers.get("X-Robots-Tag") == "noindex"
    assert r.headers.get("Cache-Control") == "no-store"


def test_performance_splits_every_graded_line_by_market(client, monkeypatch, tmp_path):
    from web import app as webapp, db

    preds = tmp_path / "data" / "predictions"
    preds.mkdir(parents=True)
    row = lambda prop, model, market, result, edge=0.0, roi=None: {"prop": prop, "model_probability": model, "market_probability": market,
                                                                   "result": result, "edge": edge, "roi": roi}
    _graded(preds / "2026-11-01.graded.json", [row("points over 20.5", 0.6, 0.5, "win", 0.1, 0.9),
                                               row("points under 20.5", 0.4, 0.5, "loss"),
                                               row("rebounds over 5.5", 0.5, 0.5, "win"),
                                               row("pra over 30.5", 0.5, 0.5, "void"),       # never decided: no row
                                               row("blocks over 0.5", 0.7, 0.6, "loss", 0.1, -1.0)], 4)
    monkeypatch.setattr(db, "ROOT", tmp_path)
    by = dict(webapp._performance()["by_stat"])
    assert list(by) == ["Points", "Rebounds", "Blocks"] and by["Points"]["decided"] == 2
    assert by["Points"]["brier_model"] == pytest.approx((0.16 + 0.16) / 2) and by["Blocks"]["flagged_roi"] == -1.0
    assert sum(s["decided"] for s in by.values()) == webapp._performance()["total"]["decided"]
    page = client.get("/performance").text
    assert "By market" in page and "-100.0%" in page and "Points + rebounds + assists" not in page


def test_watchlist_says_what_happened_and_overview_shows_every_watched_player(client, env):
    from web import db

    user = register(client)
    write_board(env)
    post(client, "/app/watch", player="Player 2", back="/app/prop/p2")
    assert "Watching Player 2. Their lines on today&#39;s board are listed on your Overview." in client.get("/app/prop/p2").text
    for i in range(48):
        db.execute("INSERT INTO watchlist VALUES (?,?,?,?)", (user["id"], f"filler {i}", f"Filler {i}", time.time() + 1 + i))
    post(client, "/app/watch", player="Player 1")
    page = client.get("/app").text
    assert "Player 2" in page and "/app/prop/p2" in page and "Filler 47" in page   # the oldest of 50 still listed and matched
    post(client, "/app/watch", player="Player 0")
    assert "Your watchlist is full (50 players)" in client.get("/app").text
    assert len(db.query("SELECT 1 FROM watchlist WHERE user_id=?", (user["id"],))) == 50
    post(client, "/app/watch", player="Player 2", remove="1")
    assert "Stopped watching Player 2." in client.get("/app").text


def test_watchlist_downloads_as_csv_of_player_names(client, env):
    assert client.get("/app/watchlist.csv", follow_redirects=False).status_code == 303
    register(client)
    write_board(env)
    post(client, "/app/watch", player="Player 1")
    post(client, "/app/watch", player="=SUM(A1)")  # formula-looking name must be escaped
    assert 'href="/app/watchlist.csv"' in client.get("/app").text
    r = client.get("/app/watchlist.csv")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    assert r.content.startswith(b"\xef\xbb\xbf")  # UTF-8 BOM for Excel
    assert r.headers["etag"].startswith('"')
    assert client.get("/app/watchlist.csv", headers={"If-None-Match": r.headers["etag"]}).status_code == 304
    body = r.content.decode("utf-8-sig")
    assert body.splitlines()[0] == "Player,Added (UTC)"
    assert "Player 1" in body and "'=SUM(A1)" in body
    assert "Kalshi" not in body and "odds" not in body.lower()  # names only; not board prices
    post(client, "/app/watch", player="Player 0")
    assert client.get("/app/watchlist.csv", headers={"If-None-Match": r.headers["etag"]}).status_code == 200  # changed


def test_shortlist_downloads_as_csv_with_gap_locked_until_unlock(client, env):
    # Competitors (OpenSlate, Box Score Ave) offer CSV research exports; gaps stay paid content.
    import csv as _csv
    from web import db

    assert client.get("/app/shortlist.csv", follow_redirects=False).status_code == 303
    user = register(client)
    write_board(env, rows=[{
        "id": "p0", "player": "Short Player", "team": "ATL", "opponent": "WAS", "game_id": "g1", "prop": "points",
        "side": "over", "line": 20.5, "odds": -110, "venue": "Kalshi", "implied": 0.5, "market": 0.48,
        "market_lo": 0.47, "market_hi": 0.49, "venues": 2, "model_own": 0.5, "blended": 0.48, "weight": 0.0,
        "method": "market_blend", "edge": 0.025, "ev_per_100": 0.0, "confidence": "low", "projection": 21.0,
        "minutes": 30.0, "model_agrees": True, "warnings": [], "notes": "",
        "defense_rank": None, "defense_stat_rank": None, "recent_minutes": None, "opponent_pace": None,
    }, {
        "id": "p1", "player": "=CMD", "team": "ATL", "opponent": "WAS", "game_id": "g1", "prop": "points",
        "side": "under", "line": 19.5, "odds": 100, "venue": "Kalshi", "implied": 0.5, "market": 0.5,
        "market_lo": 0.5, "market_hi": 0.5, "venues": 1, "model_own": 0.5, "blended": 0.5, "weight": 0.0,
        "method": "market_blend", "edge": 0.03, "ev_per_100": 0.0, "confidence": "low", "projection": 19.0,
        "minutes": 28.0, "model_agrees": True, "warnings": [], "notes": "",
        "defense_rank": None, "defense_stat_rank": None, "recent_minutes": None, "opponent_pace": None,
    }])
    db.set_preferences(user["id"], stats=["points"], teams=["ATL"], min_edge=2.0)
    assert 'href="/app/shortlist.csv"' in client.get("/app").text
    locked = client.get("/app/shortlist.csv")
    assert locked.status_code == 200 and locked.content.startswith(b"\xef\xbb\xbf")
    rows = list(_csv.DictReader(locked.text.lstrip("\ufeff").splitlines()))
    by_player = {r["Player"]: r for r in rows}
    assert by_player["Short Player"]["Gap (points)"] == "Locked"
    assert by_player["'=CMD"]["Gap (points)"] == "Locked" and by_player["'=CMD"]["Odds"] == "100"
    assert client.get("/app/shortlist.csv", headers={"If-None-Match": locked.headers["etag"]}).status_code == 304
    db.spend(user["id"], "board", "2026-11-15")
    opened = client.get("/app/shortlist.csv")
    opened_rows = list(_csv.DictReader(opened.text.lstrip("\ufeff").splitlines()))
    assert {r["Gap (points)"] for r in opened_rows} == {"+2.5", "+3.0"}
    assert "true-prob-ai-shortlist.csv" in opened.headers["content-disposition"]


def test_overview_says_when_watched_lines_are_cut_short(client, env):
    from web import db

    user = register(client)
    rows = write_board(env)["rows"]
    many = [dict(rows[0], id=f"q{i}", player="Busy Player", line=10.5 + i, edge=0.02) for i in range(15)]
    write_board(env, many)
    post(client, "/app/watch", player="Busy Player")
    page = client.get("/app").text
    assert page.count('href="/app/prop/q') == 12
    assert "Showing 12 of 15 lines for your players." in page and 'the <a href="/app/explorer">explorer</a>' in page
    watch_block = page.split('aria-label="Watchlist lines today"')[1].split("Recent activity")[0]
    assert ">Gap<" in watch_block and "Locked" in watch_block and "+2.0" not in watch_block  # gap is paid
    db.spend(user["id"], "board", "2026-11-15")
    opened = client.get("/app").text.split('aria-label="Watchlist lines today"')[1].split("Recent activity")[0]
    assert "+2.0" in opened and "Locked" not in opened
    write_board(env, many[:12])
    assert "Showing 12 of" not in client.get("/app").text


def test_account_shows_what_this_periods_credits_were_used_for(client, env):
    from web import db

    user = register(client)
    fresh = client.get("/app/account").text
    assert "Nothing used since" in fresh
    # Free grant is history, not a charge; point new accounts at the explorer (same idea as Overview).
    assert "Nothing charged yet." in fresh and 'href="/app/explorer"' in fresh
    write_board(env)
    for pid in ("p0", "p1", "p0"):   # reopening p0 is free and is not counted
        post(client, f"/app/prop/{pid}/unlock")
    post(client, "/app/explorer/unlock")
    db.spend(user["id"], "advisor", "7", "AI Advisor analysis")
    db.refund(user["id"], "advisor", "7", "the analysis did not complete")
    db.execute("INSERT INTO ledger (user_id, delta, reason, ref, created_at) VALUES (?,?,?,?,?)",
               (user["id"], -5, "Old board", "board:2026-10-01", float(user["credits_reset_at"]) - 60))   # last period
    usage = db.period_usage(db.get_user(user["id"]))
    assert usage == {"prop": {"times": 2, "spent": 2, "refunded": 0}, "board": {"times": 1, "spent": 5, "refunded": 0},
                     "advisor": {"times": 1, "spent": 3, "refunded": 3}}
    page = client.get("/app/account").text
    assert "Single lines opened: 2, 2 credits" in page and "Full boards opened: 1, 5 credits" in page
    assert "AI Advisor analyses: 1, 3 credits (3 returned)" in page and "Arbitrage terminal days" not in page
    assert "Nothing charged yet." not in page  # spends hide the nudge


def test_common_and_context_passwords_are_refused_everywhere_a_password_is_set(client):
    from web import db, passwords

    for weak in ("1234567890", "Password2026!", "basketball23", "TrueProb2026", "aaaaaaaaaa", "ababababab"):
        assert passwords.problem(weak), weak
    assert passwords.problem("kimberly.smith99", "kimberly.smith@example.com")           # the email's own name
    for fine in ("correct horse 1", "long enough 1", "brand new pass 2", "password manager lamp"):
        assert passwords.problem(fine) is None, fine

    def sign_up(pw):
        return client.post("/register", data={"csrf": _csrf(client), "email": "kim@example.com", "password": pw,
                                              "region": "New Jersey", "age": "yes", "terms": "yes"}, follow_redirects=False)

    r = sign_up("qwertyuiop")
    assert r.status_code == 400 and "list of common or easy-to-guess passwords" in r.text
    assert "three or four unrelated words" in r.text.lower() and "not a common password, your email or our name" in r.text
    assert sign_up("kim@example.com").status_code == 400 and db.get_user(email="kim@example.com") is None
    user = register(client)

    post(client, "/app/account/password", current="correct horse 1", new="ann@example.com")
    assert "list of common or easy-to-guess passwords" in client.get("/app/account").text
    assert db.check_password("correct horse 1", db.get_user(user["id"])["pw_hash"])

    token = db.make_token(user["id"], "reset", 3600)
    r = reset_post(client, token, "football2026")
    assert r.status_code == 400 and "list of common" in r.text
    r = reset_post(client, token, "ann@example.com")
    fresh = re.search(r'name="token" value="([^"]+)"', r.text).group(1)        # token was spent; the form gets a new one
    assert r.status_code == 400 and fresh != token
    assert reset_post(client, fresh, "brand new pass 2").status_code == 303
    assert db.check_password("brand new pass 2", db.get_user(user["id"])["pw_hash"])


def test_new_password_must_be_typed_the_same_twice(client):
    from web import db

    user = register(client)
    page = client.get("/app/account").text
    assert 'name="new2"' in page and "Confirm new password" in page
    assert 'name="password2"' in client.get("/reset?token=abc").text
    post(client, "/app/account/password", current="correct horse 1", new="brand new pass 2", new2="brand new pass 3")
    assert "Those two passwords do not match." in client.get("/app/account").text
    assert db.check_password("correct horse 1", db.get_user(user["id"])["pw_hash"])
    token = db.make_token(user["id"], "reset", 3600)
    r = reset_post(client, token, "brand new pass 2", password2="brand new pass 3")
    assert r.status_code == 400 and "Those two passwords do not match." in r.text
    assert db.use_token(token, "reset") == user["id"]  # mismatch is checked before the token is spent


def test_account_password_form_helps_password_managers(client):
    # Chromium / web.dev: username + current-password / new-password ids, with a Show toggle per field.
    user = register(client)
    page = client.get("/app/account").text
    assert f'name="username" value="{user["email"]}" autocomplete="username"' in page
    assert 'id="current-password"' in page and 'autocomplete="current-password"' in page
    assert 'id="new-password"' in page and 'id="new-password-confirm"' in page
    assert 'for="current-password"' in page and 'for="new-password"' in page and 'for="new-password-confirm"' in page
    for field in ("current-password", "new-password", "new-password-confirm"):
        assert f'data-reveal="{field}"' in page and f'aria-controls="{field}"' in page
    assert 'aria-describedby="new-pw-rule"' in page
    # Sign-out-others and delete use the same Show pattern with distinct labelled ids.
    assert 'id="sessions-password"' in page and 'for="sessions-password"' in page
    assert 'data-reveal="sessions-password"' in page and 'aria-describedby="sessions-pw-hint"' in page
    assert 'data-confirm="Sign out every other device and browser? This device stays signed in."' in page
    assert 'id="delete-password"' in page and 'for="delete-password"' in page
    assert 'data-reveal="delete-password"' in page
    # Five password fields; Show toggles to type=text, so block spellcheck and autocapitalize (GOV.UK).
    assert page.count('type="password"') == 5
    assert page.count('type="password"') == page.count('autocapitalize="off" spellcheck="false"')
    post(client, "/app/account/password", current="correct horse 1", new="brand new pass 2")
    assert "Password changed" in client.get("/app/account").text


def test_skip_link_target_can_receive_keyboard_focus(client):
    # tabindex=-1 lets "Skip to content" move focus into main without adding a Tab stop (Chrome a11y guidance).
    assert 'href="#main"' in client.get("/").text
    assert 'id="main" tabindex="-1"' in client.get("/").text
    register(client)
    assert 'id="main" class="work" tabindex="-1"' in client.get("/app").text


def test_warning_flashes_are_announced_as_alerts(client):
    register(client, verify=False)
    app = client.get("/app").text
    assert 'class="flash warn" role="alert"' in app and "Confirm your email" in app
    assert 'aria-atomic="true"' in app  # whole message announced (WCAG ARIA22)
    post(client, "/app/account/password", current="wrong guess", new="brand new pass 2")
    warn = client.get("/app/account").text
    assert 'class="flash warn" role="alert"' in warn and 'aria-atomic="true"' in warn
    # A successful flash stays polite (status), not an interrupt.
    post(client, "/app/account/sessions", password="correct horse 1")
    page = client.get("/app/account").text
    assert 'class="flash ok" role="status"' in page and "signed out" in page.lower()
    assert 'aria-atomic="true"' in page


def test_pages_are_isolated_from_cross_origin_windows(client):
    for path in ("/", "/login", "/performance", "/nope"):
        h = client.get(path).headers
        assert h["Cross-Origin-Opener-Policy"] == "same-origin", path
        assert h["Cross-Origin-Resource-Policy"] == "same-origin", path


def test_hsts_only_when_production_serves_https(client, monkeypatch):
    from web import app as webapp

    monkeypatch.setattr(webapp, "PRODUCTION", True)
    # TestClient is http://testserver — production alone must not set HSTS.
    assert "Strict-Transport-Security" not in client.get("/").headers
    assert "upgrade-insecure-requests" not in client.get("/").headers.get("Content-Security-Policy", "")
    https = client.get("/", headers={"X-Forwarded-Proto": "https"})
    assert https.headers["Strict-Transport-Security"] == "max-age=31536000; includeSubDomains"
    assert "upgrade-insecure-requests" in https.headers["Content-Security-Policy"]
    monkeypatch.setattr(webapp, "PRODUCTION", False)
    plain = client.get("/", headers={"X-Forwarded-Proto": "https"})
    assert "Strict-Transport-Security" not in plain.headers
    assert "upgrade-insecure-requests" not in plain.headers.get("Content-Security-Policy", "")


def test_permissions_policy_disables_sensors_and_payment_apis(client):
    # Research UI never needs these; leaving them on widens the XSS blast radius (OWASP headers).
    policy = client.get("/").headers["Permissions-Policy"]
    for feature in ("geolocation", "camera", "microphone", "accelerometer", "gyroscope", "magnetometer",
                    "usb", "payment", "midi", "display-capture", "bluetooth", "serial", "hid",
                    "xr-spatial-tracking", "interest-cohort", "browsing-topics"):
        assert f"{feature}=()" in policy, feature
    assert "clipboard-write" not in policy  # password managers paste into forms


def test_cross_domain_policy_files_are_refused(client):
    # OWASP Secure Headers: none means no crossdomain.xml opt-in for legacy clients.
    assert client.get("/").headers["X-Permitted-Cross-Domain-Policies"] == "none"
    assert client.get("/login").headers["X-Permitted-Cross-Domain-Policies"] == "none"


def test_pages_with_a_token_in_the_address_send_no_referrer(client):
    reset = client.get("/reset?token=abc")
    assert reset.headers["Referrer-Policy"] == "no-referrer"
    assert reset.headers["X-Robots-Tag"] == "noindex"
    verify = client.get("/verify?token=abc", follow_redirects=False)
    assert verify.headers["Referrer-Policy"] == "no-referrer"
    assert verify.headers["X-Robots-Tag"] == "noindex"
    assert client.get("/login").headers["Referrer-Policy"] == "strict-origin-when-cross-origin"
    assert "X-Robots-Tag" not in client.get("/").headers


def test_sign_in_pages_send_x_robots_noindex(client):
    # Meta noindex was already set; the header reaches crawlers that skip HTML (same pattern as /reset).
    for path in ("/login", "/register", "/forgot"):
        assert client.get(path).headers["X-Robots-Tag"] == "noindex", path
        assert 'name="robots" content="noindex"' in client.get(path).text, path
    assert "X-Robots-Tag" not in client.get("/pricing").headers
    assert "X-Robots-Tag" not in client.get("/performance").headers


def test_http_error_pages_send_x_robots_noindex_and_are_not_cached(client):
    # Google: noindex via HTTP header when crawlers skip HTML meta; keep errors out of caches.
    missing = client.get("/nope")
    assert missing.status_code == 404
    assert missing.headers["X-Robots-Tag"] == "noindex"
    assert missing.headers["Cache-Control"] == "no-store"
    assert 'name="robots" content="noindex"' in missing.text
    replies = [client.post("/forgot", data={"csrf": _csrf(client, "/forgot"), "email": f"r{i}@example.com"})
               for i in range(6)]
    assert replies[-1].status_code == 429
    assert replies[-1].headers["X-Robots-Tag"] == "noindex"
    assert replies[-1].headers["Cache-Control"] == "no-store"
    assert "X-Robots-Tag" not in client.get("/").headers


def test_private_app_pages_send_x_robots_noindex(client):
    # Auth paths already had the header; /app and /billing get it too so header-only crawlers stay out.
    register(client)
    for path in ("/app", "/app/account", "/app/explorer", "/billing/checkout"):
        r = client.get(path, follow_redirects=False)
        assert r.headers.get("X-Robots-Tag") == "noindex", path
    assert "X-Robots-Tag" not in client.get("/").headers
    assert "X-Robots-Tag" not in client.get("/legal/terms").headers


def test_security_txt_follows_rfc_9116_and_needs_a_real_contact(client, monkeypatch):
    from datetime import datetime, timedelta, timezone

    monkeypatch.delenv("SUPPORT_EMAIL", raising=False)
    assert client.get("/.well-known/security.txt").status_code == 404     # never advertise support@example.com
    monkeypatch.setenv("SUPPORT_EMAIL", "help@trueprob.example")
    r = client.get("/.well-known/security.txt")
    assert r.status_code == 200 and r.headers["content-type"] == "text/plain; charset=utf-8"
    fields = dict(line.split(": ", 1) for line in r.text.strip().splitlines())
    assert fields["Contact"] == "mailto:help@trueprob.example" and fields["Preferred-Languages"] == "en"
    assert fields["Canonical"] == "http://testserver/.well-known/security.txt"
    expires = datetime.strptime(fields["Expires"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    assert timedelta(days=30) < expires - datetime.now(timezone.utc) < timedelta(days=365)
    assert r.text.count("Expires:") == 1


def test_sign_in_and_recovery_pages_are_never_cached(client):
    for path in ("/login", "/register", "/forgot", "/reset?token=abc"):
        assert client.get(path).headers["Cache-Control"] == "no-store", path
    assert client.get("/verify?token=abc", follow_redirects=False).headers["Cache-Control"] == "no-store"
    r = client.post("/login", data={"csrf": _csrf(client, "/login"), "email": "x@example.com", "password": "nope"})
    assert r.status_code == 400 and r.headers["Cache-Control"] == "no-store"
    for path in ("/", "/pricing", "/performance", "/legal/terms"):          # public pages stay cacheable
        assert "Cache-Control" not in client.get(path).headers, path
    static = client.get("/static/app.css").headers["Cache-Control"]
    assert static == "public, max-age=86400"
    assert client.get("/static/app.js").headers["Cache-Control"] == "public, max-age=86400"


def test_private_pages_turn_off_dns_prefetch(client):
    # OWASP: private/auth pages should not DNS-prefetch third-party hosts from links.
    for path in ("/login", "/register", "/forgot", "/reset?token=abc"):
        assert client.get(path).headers["X-DNS-Prefetch-Control"] == "off", path
    register(client)
    assert client.get("/app").headers["X-DNS-Prefetch-Control"] == "off"
    assert client.get("/app/account").headers["X-DNS-Prefetch-Control"] == "off"
    for path in ("/", "/pricing", "/performance"):
        assert "X-DNS-Prefetch-Control" not in client.get(path).headers, path


def test_account_lists_recent_sign_ins_and_security_changes_for_this_user_only(client):
    from starlette.testclient import TestClient

    register(client)
    other = TestClient(client.app)
    other.post("/login", data={"csrf": _csrf(other, "/login"), "email": "ann@example.com", "password": "wrong password"})
    other.post("/login", data={"csrf": _csrf(other, "/login"), "email": "ann@example.com", "password": "correct horse 1"})
    post(client, "/app/account/password", current="correct horse 1", new="brand new pass 2")
    stranger = TestClient(client.app)
    register(stranger, email="bob@example.com")
    stranger.post("/login", data={"csrf": _csrf(stranger, "/login"), "email": "bob@example.com", "password": "nope nope nope"})

    page = client.get("/app/account").text
    section = page[page.index("Recent sign-ins and security changes"):]
    labels = re.findall(r"<li>([^<]+?) <span class=\"muted\">", section)
    assert labels == ["Password changed", "Signed in", "Sign-in with a wrong password", "Account created"]
    assert "We do not record IP addresses or devices" in section


def test_customers_can_download_their_own_data_as_json(client, env):
    from starlette.testclient import TestClient

    from web import db

    assert client.get("/app/account/data.json", follow_redirects=False).status_code == 303   # signed out
    user = register(client)
    write_board(env)
    post(client, "/app/prop/p0/unlock")
    post(client, "/app/watch", player="Player 0")
    db.execute("UPDATE users SET stripe_customer_id='cus_secret' WHERE id=?", (user["id"],))
    register(TestClient(client.app), email="bob@example.com")
    account = client.get("/app/account").text
    assert 'href="/app/account/data.json"' in account
    assert 'data-confirm="Download a JSON file of your account' in account
    assert "recorded in your security history" in account

    r = client.get("/app/account/data.json")
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/json")
    assert "attachment" in r.headers["content-disposition"] and r.headers["cache-control"] == "no-store"
    assert "etag" in r.headers
    data = r.json()
    assert data["account"]["email"] == "ann@example.com" and data["account"]["credit_balance"] == 19
    assert [h["credits"] for h in data["credit_history"]] == [20, -1]
    assert data["watchlist"] == [{"at": data["watchlist"][0]["at"], "player": "Player 0"}]
    assert data["unlocked"][0]["kind"] == "prop" and data["exported_at"].endswith("Z")
    assert "user.register" in {e["action"] for e in data["security_log"]}
    assert "bob@example.com" not in r.text and "cus_secret" not in r.text and "scrypt" not in r.text
    assert db.query("SELECT 1 FROM audit WHERE actor_id=? AND action='data.export'", (user["id"],))
    # Unchanged re-download is a bodiless 304 (same pattern as credit-history CSV).
    assert client.get("/app/account/data.json", headers={"If-None-Match": r.headers["etag"]}).status_code == 304
    post(client, "/app/watch", player="Player 1")
    changed = client.get("/app/account/data.json", headers={"If-None-Match": r.headers["etag"]})
    assert changed.status_code == 200 and "Player 1" in changed.text


def test_wallet_warns_before_the_balance_is_too_low_for_a_board(client):
    from web import db

    user = register(client)
    assert "Running low" not in client.get("/app").text and "Out of credits" not in client.get("/app").text
    db.adjust_credits(user["id"], user["id"], -17, "test")          # 3 left
    page = client.get("/app/account").text
    assert "Running low: enough for 3 single lines, not a full board (5)." in page
    db.adjust_credits(user["id"], user["id"], -2, "test")           # 1 left
    assert "enough for 1 single line, not" in client.get("/app").text
    db.adjust_credits(user["id"], user["id"], -1, "test")
    assert "Out of credits. Nothing is charged automatically." in client.get("/app/explorer").text


def test_paid_buttons_say_when_the_balance_is_short_before_anyone_clicks(client, env, monkeypatch):
    from web import db

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    user = register(client)
    write_board(env)
    db.adjust_credits(user["id"], user["id"], -18, "test")          # 2 left
    explorer = client.get("/app/explorer").text
    assert "This needs 5 credits and you have 2." in explorer and '<a href="/pricing?need=board">See plans</a>' in explorer
    assert re.search(r"<button class=\"btn\" disabled>Open board for 5 credits", explorer)
    assert "when your balance becomes 20" in explorer
    line = client.get("/app/prop/p0").text
    assert "You have 2. After this: 1 left." in line and "This needs" not in line
    assert not re.search(r"<button class=\"btn\" disabled>Open for 1 credit", line)
    advisor = client.get("/app/advisor").text
    assert "This needs 3 credits and you have 2." in advisor and "need=advisor" in advisor
    from web import jobs

    jobs.ARB_PATH.write_text(json.dumps({"arbs": [], "near": [], "maker": [], "scanned_at": time.time(), "seconds": 1, "stats": {
        "kalshi_events": 1, "polymarket_events": 1, "matched_games": 0, "confirmed_pairs": 0, "candidates": 0,
        "depth_checked": 0, "maker_pairs": 0, "book_errors": 0}}), encoding="utf-8")
    assert "This needs 5 credits and you have 2." in client.get("/app/arbitrage").text
    db.adjust_credits(user["id"], user["id"], 10, "test")
    assert "You have 12. After this: 9 left. Refunded automatically if it fails." in client.get("/app/advisor").text
    assert "This needs" not in client.get("/app/explorer").text


def test_performance_numbers_are_reused_until_a_graded_file_changes(client, monkeypatch, tmp_path):
    from web import app as webapp, db

    preds = tmp_path / "data" / "predictions"
    preds.mkdir(parents=True)
    row = {"model_probability": 0.6, "market_probability": 0.5, "result": "win", "edge": 0.1, "roi": 1.0}
    _graded(preds / "2026-11-01.graded.json", [row], 1)
    monkeypatch.setattr(db, "ROOT", tmp_path)
    runs = []
    real = webapp._compute_performance
    monkeypatch.setattr(webapp, "_compute_performance", lambda: runs.append(1) or real())
    assert len(webapp._performance()["dates"]) == 1
    client.get("/performance")
    client.get("/performance")
    assert len(runs) == 1                                        # parsed once, not on every page view
    _graded(preds / "2026-11-02.graded.json", [row, row], 2)     # a newly graded date shows up straight away
    assert len(webapp._performance()["dates"]) == 2 and len(runs) == 2


def test_relative_times_switch_to_days_after_two_days(env):
    now = time.time()
    assert [env.ago(now - s) for s in (10, 5 * 60, 3 * 3600, 47 * 3600)] == ["just now", "5 min ago", "3 h ago", "47 h ago"]
    assert env.ago(now - 72 * 3600) == "3 days ago" and env.ago(now - 30 * 86400) == "30 days ago" and env.ago(None) == "never"


def test_internal_board_refresh_requires_secret(client, env, monkeypatch):
    from web import jobs

    monkeypatch.delenv("BOARD_REFRESH_SECRET", raising=False)
    assert client.post("/internal/board-refresh").status_code == 401
    monkeypatch.setenv("BOARD_REFRESH_SECRET", "refresh-secret")
    assert client.post("/internal/board-refresh").status_code == 401
    assert client.post("/internal/board-refresh",
                       headers={"Authorization": "Bearer wrong"}).status_code == 401
    called = []
    monkeypatch.setattr(jobs, "refresh_board",
                        lambda force=False: called.append(force) or {"status": "ok", "slate": "2026-11-15", "lines": 0})
    ok = client.post("/internal/board-refresh",
                     headers={"Authorization": "Bearer refresh-secret", "Content-Type": "application/json"},
                     content=json.dumps({"force": True}))
    assert ok.status_code == 200 and ok.json()["status"] == "ok" and called == [True]
    jobs_health = client.get("/healthz").json()["jobs"]
    assert "board_lines" in jobs_health and "scheduler" in jobs_health
    assert "last_refresh_status" in jobs_health and "last_refresh_lines" in jobs_health
    assert "last_refresh_error" in jobs_health


def test_health_check_says_503_in_json_when_the_database_is_down(client, env, monkeypatch):
    from web import db

    ok = client.get("/healthz")
    assert ok.status_code == 200 and ok.json()["ok"] is True and ok.json()["database"] == "ok"
    assert ok.headers["cache-control"] == "no-store"
    assert ok.headers.get("x-robots-tag") == "noindex"

    def broken(*a, **k):
        raise __import__("sqlite3").OperationalError("disk I/O error at /secret/path")

    monkeypatch.setattr(db, "query", broken)
    down = client.get("/healthz")
    assert down.status_code == 503 and down.json() == {"ok": False, "database": "unavailable"}
    assert "secret" not in down.text and down.headers["cache-control"] == "no-store"
    assert down.headers.get("x-robots-tag") == "noindex"


def test_dataset_markup_and_page_explain_every_csv_column(client):
    from web import app as webapp

    page = client.get("/performance").text
    blocks = [json.loads(s) for s in re.findall(r'<script type="application/ld\+json">(.*?)</script>', page, re.S)]
    data = next(b for b in blocks if b.get("@type") == "Dataset")
    names = [v["name"] for v in data["variableMeasured"]]
    assert names == list(webapp.GRADED_COLUMNS) and all(v["@type"] == "PropertyValue" and v["description"]
                                                        for v in data["variableMeasured"])
    assert "Brier score" in data["keywords"]
    header = client.get("/performance/2026-11-06.csv").text.lstrip("\ufeff").splitlines()[0]
    assert header.split(",") == names                                   # the markup describes the real file
    assert "What each CSV column means" in page
    for k, v in webapp.GRADED_COLUMN_NOTES.items():                     # and the same text is on the page
        text = str(__import__("markupsafe").escape(v))
        assert f"<dt><code>{k}</code></dt><dd>{text}</dd>" in page
