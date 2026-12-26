"""One-command cloud session & credential initializer for Termux / new devices.

Usage:
    python tools/setup_keys.py --interactive       # guided prompt for R2/AI/cookies
    python tools/setup_keys.py --check             # test existing creds & pull R2 session
    python tools/setup_keys.py --cookies /path/to/cookies.json
    python tools/setup_keys.py --r2-account ... --r2-access ... --r2-secret ... [--gemini-key ...]
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

SESSION_DIR = HERE / ".session"
COOKIES_FILE = SESSION_DIR / "cookies.json"
DEFAULT_GEMINI_MODEL = "gemini-3.6-flash"


def write_r2_env(account: str, access: str, secret: str, bucket: str = "linkedin-marathon") -> None:
    r2_file = HERE / ".r2.env"
    r2_file.write_text(
        f"R2_ACCOUNT_ID={account.strip()}\n"
        f"R2_ACCESS_KEY_ID={access.strip()}\n"
        f"R2_SECRET_ACCESS_KEY={secret.strip()}\n"
        f"R2_BUCKET={bucket.strip()}\n",
        encoding="utf-8",
    )
    print(f"[*] Saved {r2_file}")


def write_ai_env(gemini_key: str, gemini_model: str = DEFAULT_GEMINI_MODEL) -> None:
    ai_file = HERE / ".ai.env"
    ai_file.write_text(
        f"GEMINI_API_KEY={gemini_key.strip()}\n"
        f"GEMINI_MODEL={gemini_model.strip()}\n",
        encoding="utf-8",
    )
    print(f"[*] Saved {ai_file}")


def import_cookies_file(src_path: str) -> bool:
    src = Path(src_path).expanduser().resolve()
    if not src.exists():
        print(f"[!] Cookies file not found: {src}")
        return False
    try:
        data = json.loads(src.read_text(encoding="utf-8"))
        if not isinstance(data, list) or not any(c.get("name") == "li_at" for c in data):
            print("[!] Invalid cookies.json (expected Playwright cookie list containing 'li_at')")
            return False
        SESSION_DIR.mkdir(exist_ok=True)
        shutil.copy2(src, COOKIES_FILE)
        print(f"[*] Imported {len(data)} cookies -> {COOKIES_FILE}")
        return True
    except Exception as exc:
        print(f"[!] Failed to import cookies: {exc}")
        return False


def clear_stale_locks() -> None:
    for f in (HERE / ".throttle_backoff.txt", HERE / ".marathon.lock"):
        if f.exists():
            try:
                f.unlink()
                print(f"[*] Cleared stale {f.name}")
            except OSError:
                pass


def sync_from_r2() -> bool:
    try:
        import run_local
        run_local.load_env_file(".r2.env")
        import r2_sync
        if not r2_sync.configured():
            print("[!] R2 not configured yet (tools/.r2.env missing or incomplete).")
            print("    Run: python tools/setup_keys.py --interactive")
            return False
        ok = r2_sync.restore_session()
        if ok:
            cookies = r2_sync.load_cookies()
            print(f"[*] Cloud session restored from R2: SUCCESS ({len(cookies)} cookies synced)")
            return True
        print("[!] Cloud session restore from R2 returned no objects. Check credentials in tools/.r2.env")
        return False
    except Exception as exc:
        print(f"[!] R2 sync error: {exc}")
        return False


def interactive_wizard() -> None:
    print("=== Interactive Credential Setup ===")
    print("Leave any prompt blank to keep the existing value.\n")

    if not (HERE / ".r2.env").exists() or input("Configure Cloudflare R2 sync? [y/N]: ").strip().lower() == "y":
        acct = input("R2_ACCOUNT_ID: ").strip()
        acc_key = input("R2_ACCESS_KEY_ID: ").strip()
        sec_key = input("R2_SECRET_ACCESS_KEY: ").strip()
        bucket = input("R2_BUCKET [linkedin-marathon]: ").strip() or "linkedin-marathon"
        if acct and acc_key and sec_key:
            write_r2_env(acct, acc_key, sec_key, bucket)

    if not (HERE / ".ai.env").exists() or input("Configure Gemini AI key? [y/N]: ").strip().lower() == "y":
        gkey = input("GEMINI_API_KEY: ").strip()
        gmodel = input(f"GEMINI_MODEL [{DEFAULT_GEMINI_MODEL}]: ").strip() or DEFAULT_GEMINI_MODEL
        if gkey:
            write_ai_env(gkey, gmodel)

    if not COOKIES_FILE.exists():
        cpath = input("Path to cookies.json (blank to pull from R2 instead): ").strip()
        if cpath:
            import_cookies_file(cpath)


def main() -> int:
    parser = argparse.ArgumentParser(description="Configure credentials & R2 sync")
    parser.add_argument("--r2-account", default="")
    parser.add_argument("--r2-access", default="")
    parser.add_argument("--r2-secret", default="")
    parser.add_argument("--r2-bucket", default="linkedin-marathon")
    parser.add_argument("--gemini-key", default="")
    parser.add_argument("--gemini-model", default=DEFAULT_GEMINI_MODEL)
    parser.add_argument("--cookies", default="", help="Path to local cookies.json to import")
    parser.add_argument("--interactive", action="store_true")
    parser.add_argument("--check", action="store_true", help="Only verify and sync from R2")
    args = parser.parse_args()

    if args.r2_account and args.r2_access and args.r2_secret:
        write_r2_env(args.r2_account, args.r2_access, args.r2_secret, args.r2_bucket)
    if args.gemini_key:
        write_ai_env(args.gemini_key, args.gemini_model)
    if args.cookies:
        import_cookies_file(args.cookies)
    if args.interactive:
        interactive_wizard()

    clear_stale_locks()
    sync_from_r2()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
