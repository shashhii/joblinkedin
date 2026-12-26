"""Import a fresh LinkedIn session from your normal Chrome/Edge browser.

Works even if you use Google Sign-In, Apple Sign-In, Passkeys, or 2FA!

Usage (pick either):
  1. Interactive li_at paste (hidden prompt, nothing committed to git):
       python tools/import_cookie.py
  2. Cookie-Editor JSON export file:
       python tools/import_cookie.py --file path/to/exported_cookies.json
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import run_local
run_local.load_env_file(".r2.env")

import r2_sync


def normalize_cookies(raw: list[dict]) -> list[dict]:
    """Convert Cookie-Editor / EditThisCookie JSON into Playwright format."""
    out: list[dict] = []
    same_site_map = {
        "no_restriction": "None",
        "none": "None",
        "lax": "Lax",
        "strict": "Strict",
    }
    for c in raw:
        name = c.get("name")
        value = c.get("value")
        domain = c.get("domain") or ".www.linkedin.com"
        if not name or value is None:
            continue
        item: dict = {
            "name": str(name),
            "value": str(value),
            "domain": str(domain),
            "path": str(c.get("path") or "/"),
            "httpOnly": bool(c.get("httpOnly", False)),
            "secure": bool(c.get("secure", True)),
        }
        exp = c.get("expirationDate", c.get("expires", -1))
        if isinstance(exp, (int, float)) and exp > 0:
            item["expires"] = float(exp)
        ss = str(c.get("sameSite") or "").lower()
        if ss in same_site_map:
            item["sameSite"] = same_site_map[ss]
        out.append(item)
    return out


def verify_and_upload(cookies: list[dict]) -> int:
    if not any(c.get("name") == "li_at" and c.get("value") for c in cookies):
        print("[ERROR] Cookie list does not contain a non-empty 'li_at' cookie.")
        return 1

    # Verify live against LinkedIn /feed/ before saving & pushing to R2
    from patchright.sync_api import sync_playwright
    print("[*] Verifying cookies against LinkedIn /feed/...", flush=True)
    with sync_playwright() as pw:
        b = pw.chromium.launch(headless=True, args=["--no-sandbox"])
        ctx = b.new_context()
        try:
            ctx.add_cookies(cookies)
            page = ctx.new_page()
            page.goto("https://www.linkedin.com/feed/", wait_until="domcontentloaded", timeout=30_000)
            time.sleep(3)
            url = page.url or ""
            if "/login" in url or "authwall" in url or "uas/login" in url:
                print(f"[ERROR] LinkedIn rejected these cookies (redirected to {url}).")
                return 1
            print(f"[OK] Session LIVE: {url} | {page.title()}", flush=True)
            live_cookies = ctx.cookies()
            r2_sync.save_cookies(live_cookies)
            ok = r2_sync.upload_session()
            print(f"[OK] Saved {len(live_cookies)} cookies locally & uploaded to R2 (ok={ok}).")
            return 0 if ok else 1
        finally:
            b.close()


def main() -> int:
    if "--file" in sys.argv:
        idx = sys.argv.index("--file")
        if idx + 1 >= len(sys.argv):
            print("Usage: python tools/import_cookie.py --file cookies.json")
            return 2
        fp = Path(sys.argv[idx + 1]).expanduser().resolve()
        if not fp.exists():
            print(f"[ERROR] File not found: {fp}")
            return 2
        raw = json.loads(fp.read_text(encoding="utf-8"))
        return verify_and_upload(normalize_cookies(raw))

    print("=== Import LinkedIn li_at Cookie (from your normal Chrome/Edge) ===")
    print("1. Open https://www.linkedin.com/feed/ in your regular browser.")
    print("2. Press F12 -> Application -> Cookies -> https://www.linkedin.com")
    print("3. Paste the Value of 'li_at' below:\n")
    li_at = input("li_at value: ").strip().strip('"').strip("'")
    if not li_at:
        print("[ERROR] Empty li_at value.")
        return 1
    jsess = input("JSESSIONID value (optional, press Enter to skip): ").strip()
    one_year = float(int(time.time()) + 365 * 86400)
    cookies = [{
        "name": "li_at",
        "value": li_at,
        "domain": ".www.linkedin.com",
        "path": "/",
        "httpOnly": True,
        "secure": True,
        "sameSite": "None",
        "expires": one_year,
    }]
    if jsess:
        cookies.append({
            "name": "JSESSIONID",
            "value": jsess if jsess.startswith('"') else f'"{jsess}"',
            "domain": ".www.linkedin.com",
            "path": "/",
            "httpOnly": False,
            "secure": True,
            "sameSite": "None",
            "expires": one_year,
        })
    return verify_and_upload(cookies)


if __name__ == "__main__":
    raise SystemExit(main())
