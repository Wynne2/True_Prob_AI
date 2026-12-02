"""
CLI entry for scheduled board builds.

  python -m web.refresh_board              # scan on this host (free odds)
  python -m web.refresh_board --force      # ignore TTL
  python -m web.refresh_board --http       # POST to BASE_URL/internal/board-refresh

Use --http from a Render cron (no shared disk). Local/in-process use the
in-app scheduler or a bare refresh. Never sets THE_ODDS_API_KEY or OpenAI.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request


def _http_refresh(base_url: str, secret: str, force: bool) -> int:
    url = base_url.rstrip("/") + "/internal/board-refresh"
    body = json.dumps({"force": force}).encode()
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {secret}",
            "User-Agent": "trueprob-board-refresh/1",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=600) as resp:
            payload = resp.read().decode()
            print(payload)
            data = json.loads(payload)
            return 0 if data.get("status") in {"ok", "skipped", "busy"} else 1
    except urllib.error.HTTPError as exc:
        print(exc.read().decode() or str(exc), file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Refresh today's True Prob board (free odds only).")
    parser.add_argument("--force", action="store_true", help="Rebuild even if the board is still fresh.")
    parser.add_argument("--http", action="store_true",
                        help="POST to BASE_URL/internal/board-refresh (for Render cron without a disk).")
    parser.add_argument("--date", default="", help="Optional slate YYYY-MM-DD (local mode only).")
    args = parser.parse_args(argv)

    if args.http:
        base = (os.environ.get("BASE_URL") or "").rstrip("/")
        secret = os.environ.get("BOARD_REFRESH_SECRET") or ""
        if not base or not secret:
            print("BASE_URL and BOARD_REFRESH_SECRET are required for --http.", file=sys.stderr)
            return 2
        return _http_refresh(base, secret, args.force)

    from datetime import date

    from web import jobs

    day = date.fromisoformat(args.date) if args.date else None
    result = jobs.refresh_board(day, force=args.force)
    print(json.dumps(result, sort_keys=True))
    return 0 if result.get("status") in {"ok", "skipped", "busy"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
