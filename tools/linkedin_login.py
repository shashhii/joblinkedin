"""One-shot interactive LinkedIn login for the career-ops job pipeline.

Flow
----
1. Opens a VISIBLE Chromium (Patchright) window reusing the
   mcp-server-linkedin profile dir (~/.linkedin-mcp/profile) so the session
   is picked up by the LinkedIn MCP server afterwards.
2. Fills email + password automatically (from tools/.linkedin.env or env vars).
3. Handles CAPTCHA / checkpoint pages by pausing and letting the user solve
   them in the visible window.
4. When LinkedIn asks for the 2FA code, writes NEED_OTP to the status file
   and waits for the code to appear in the OTP file (the assistant asks the
   user in chat and writes it there).
5. On success writes DONE; the session persists in the profile directory.

Handshake files (inside tools/):
    .linkedin_login_status.txt   script -> assistant
    .linkedin_otp.txt            assistant -> script (one-time code)
    .linkedin.env                credentials (email / password)
    .linkedin_debug/             screenshots for diagnostics
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

from patchright.sync_api import sync_playwright

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import r2_sync  # noqa: E402
import run_local  # noqa: E402

STATUS_FILE = HERE / ".linkedin_login_status.txt"
OTP_FILE = HERE / ".linkedin_otp.txt"
DEBUG_DIR = HERE / ".linkedin_debug"
PROFILE_DIR = Path.home() / ".linkedin-mcp" / "profile"

CLEAN_BROWSER_ARGS = [
    "--no-sandbox",
    "--disable-setuid-sandbox",
    "--disable-dev-shm-usage",
    "--disable-gpu",
    "--disable-extensions",
    "--no-first-run",
    "--no-default-browser-check",
]


def _find_chromium_executable() -> str | None:
    env_bin = os.environ.get("CHROMIUM_PATH", "").strip()
    if env_bin and Path(env_bin).is_file():
        return env_bin
    for cand in ("/usr/bin/chromium", "/usr/bin/chromium-browser", "/usr/bin/google-chrome"):
        if Path(cand).is_file():
            return cand
    return None


def _clear_profile_locks() -> None:
    for name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
        p = PROFILE_DIR / name
        if p.exists() or p.is_symlink():
            try:
                p.unlink()
            except OSError:
                pass


def _export_and_sync(context) -> bool:
    n = r2_sync.export_cookies_from_context(context)
    if not n:
        status("FAILED:no-li_at-after-login")
        return False
    print(f"[login] exported {n} cookies -> {r2_sync.COOKIES_FILE}", flush=True)
    run_local.load_env_file(".r2.env")
    if r2_sync.configured():
        ok = r2_sync.upload_session()
        print(f"[login] R2 upload: {'OK' if ok else 'FAILED'}", flush=True)
    return True

LOGGED_IN_MARKERS = ("/feed", "/mynetwork", "/jobs", "/in/", "/me", "/notifications")

OTP_SELECTORS = [
    "#input__email_verification_pin",
    "input[name='pin']",
    "#multifactor-code",
    "#verification-code",
    "input[inputmode='numeric']",
    "input[autocomplete='one-time-code']",
]


def status(msg: str) -> None:
    STATUS_FILE.write_text(msg, encoding="utf-8")
    print(f"[status] {msg}", flush=True)


def snap(page, name: str) -> None:
    try:
        DEBUG_DIR.mkdir(exist_ok=True)
        page.screenshot(path=str(DEBUG_DIR / f"{name}.png"), full_page=False)
        (DEBUG_DIR / f"{name}.url.txt").write_text(page.url, encoding="utf-8")
    except Exception:
        pass


def read_credentials() -> tuple[str, str]:
    values: dict[str, str] = {}
    env_file = HERE / ".linkedin.env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip('"').strip("'")
    email = os.environ.get("LINKEDIN_EMAIL") or values.get("LINKEDIN_EMAIL", "")
    password = os.environ.get("LINKEDIN_PASSWORD") or values.get(
        "LINKEDIN_PASSWORD", ""
    )
    return email, password


def is_logged_in(page) -> bool:
    url = page.url
    return any(marker in url for marker in LOGGED_IN_MARKERS)


def is_real_challenge(page) -> bool:
    url = page.url.lower()
    return any(k in url for k in ("checkpoint", "challenge", "captcha"))


def find_otp_input(page):
    for selector in OTP_SELECTORS:
        try:
            locator = page.locator(selector).first
            if locator.is_visible(timeout=400):
                return locator
        except Exception:
            continue
    return None


def wait_for_otp(timeout_seconds: int = 600) -> str:
    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        try:
            if OTP_FILE.exists():
                code = OTP_FILE.read_text(encoding="utf-8").strip()
                if code:
                    return code
        except OSError:
            pass
        time.sleep(1)
    return ""


def try_fill(page, selector: str, value: str, timeout_ms: int = 8000) -> bool:
    try:
        loc = page.locator(selector).first
        loc.wait_for(state="visible", timeout=timeout_ms)
        loc.fill(value)
        return True
    except Exception:
        return False


def try_fill_any(page, selectors: list[str], value: str, timeout_ms: int = 8000) -> bool:
    """Fill the first *visible* matching input across responsive duplicates."""
    deadline = time.time() + max(1.0, timeout_ms / 1000.0)
    while time.time() < deadline:
        for sel in selectors:
            try:
                loc = page.locator(sel)
                n = min(loc.count(), 10)
                for i in range(n):
                    cand = loc.nth(i)
                    if cand.is_visible(timeout=250):
                        cand.click(timeout=1500)
                        cand.fill(value, timeout=3000)
                        return True
            except Exception:
                continue
        time.sleep(0.4)
    return False


def try_click_submit(page, timeout_ms: int = 5000) -> bool:
    deadline = time.time() + max(1.0, timeout_ms / 1000.0)
    while time.time() < deadline:
        # 1. Standard submit buttons
        for sel in ("button[type='submit']", "input[type='submit']", "button[data-litms-control-urn*='login-submit']"):
            try:
                loc = page.locator(sel)
                for i in range(min(loc.count(), 6)):
                    btn = loc.nth(i)
                    if btn.is_visible(timeout=250):
                        btn.click(timeout=2000)
                        return True
            except Exception:
                continue
        # 2. LinkedIn React login uses <button type="button">Sign in</button> (exact match skips 'Sign in with Apple')
        try:
            loc = page.get_by_role("button", name="Sign in", exact=True)
            for i in range(min(loc.count(), 6)):
                btn = loc.nth(i)
                if btn.is_visible(timeout=250):
                    btn.click(timeout=2000)
                    return True
        except Exception:
            pass
        time.sleep(0.3)
    return False


def main() -> int:
    headless = "--headless" in sys.argv
    interactive_otp = "--interactive-otp" in sys.argv or sys.stdin.isatty()
    email, password = read_credentials()
    if not email or not password:
        status("FAILED:missing-credentials")
        return 2
    if OTP_FILE.exists():
        try:
            OTP_FILE.unlink()
        except OSError:
            pass
    status("STARTING")
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    _clear_profile_locks()

    launch_kwargs: dict = {
        "user_data_dir": str(PROFILE_DIR),
        "headless": headless,
        "args": CLEAN_BROWSER_ARGS if headless else ["--start-maximized"],
    }
    if headless:
        launch_kwargs["viewport"] = {"width": 1280, "height": 800}
    else:
        launch_kwargs["no_viewport"] = True
    exe = _find_chromium_executable()
    if exe:
        launch_kwargs["executable_path"] = exe

    with sync_playwright() as playwright:
        context = playwright.chromium.launch_persistent_context(**launch_kwargs)
        page = context.pages[0] if context.pages else context.new_page()
        exit_code = 1
        try:
            page.goto(
                "https://www.linkedin.com/login",
                wait_until="domcontentloaded",
                timeout=60_000,
            )
            time.sleep(4)
            snap(page, "01-landing")

            if is_logged_in(page):
                _export_and_sync(context)
                status("DONE:already-logged-in")
                return 0

            # --- Step 1: email ---
            status("FILLING_EMAIL")
            email_selectors = [
                "#username",
                "input[name='session_key']",
                "input[type='email']",
                "input[autocomplete='username']",
                "input[aria-label*='Email' i]",
                "input[aria-label*='email' i]",
                "form input[type='text']",
            ]
            pw_selectors = [
                "#password",
                "input[name='session_password']",
                "input[type='password']",
                "input[autocomplete='current-password']",
            ]
            filled_email = try_fill_any(page, email_selectors, email, timeout_ms=10000)
            if not filled_email:
                try:
                    loc = page.get_by_label("Email or phone").first
                    loc.fill(email, timeout=3000)
                    filled_email = True
                except Exception:
                    pass
            snap(page, "02-email-filled")
            if filled_email:
                # Password may already be on the same page
                has_pw_same = False
                for psel in pw_selectors:
                    try:
                        ploc = page.locator(psel)
                        if any(ploc.nth(i).is_visible(timeout=200) for i in range(min(ploc.count(), 6))):
                            has_pw_same = True
                            break
                    except Exception:
                        continue
                if not has_pw_same:
                    try_click_submit(page)
                    time.sleep(3)
                    snap(page, "03-after-email-submit")

            # --- Step 2: password (may be same page or next page) ---
            status("FILLING_PASSWORD")
            filled_pw = try_fill_any(page, pw_selectors, password, timeout_ms=12000)
            if not filled_pw:
                try:
                    loc = page.get_by_label("Password").first
                    loc.fill(password, timeout=3000)
                    filled_pw = True
                except Exception:
                    pass
            if not filled_pw:
                # Maybe a challenge/captcha appeared instead
                snap(page, "04-no-password-field")
                if is_real_challenge(page):
                    status("NEED_MANUAL_HELP:captcha-or-checkpoint-before-password")
                    if headless:
                        return 4
                    deadline = time.time() + 300
                    while time.time() < deadline:
                        if is_logged_in(page) or find_otp_input(page):
                            break
                        time.sleep(3)
                    filled_pw = try_fill_any(page, pw_selectors, password, timeout_ms=5000)
                if not filled_pw:
                    status(f"FAILED:password-field-not-found:{page.url}")
                    return 5

            snap(page, "05-password-filled")
            try_click_submit(page)
            time.sleep(5)
            snap(page, "06-after-password-submit")

            # --- Step 3: post-password — OTP, challenge, or logged in ---
            deadline = time.time() + (90 if headless else 180)
            while time.time() < deadline:
                if is_logged_in(page):
                    time.sleep(3)
                    if _export_and_sync(context):
                        status("DONE")
                        exit_code = 0
                    break

                otp_locator = find_otp_input(page)
                if otp_locator is not None:
                    status("NEED_OTP")
                    snap(page, "07-otp-screen")
                    code = ""
                    if interactive_otp:
                        try:
                            code = input("\n[login] Enter LinkedIn verification code (blank to cancel): ").strip()
                        except EOFError:
                            code = ""
                    else:
                        code = wait_for_otp(timeout_seconds=180 if headless else 600)
                    if not code:
                        status("FAILED:otp-timeout")
                        return 3
                    otp_locator.fill(code)
                    try:
                        page.locator("button[type='submit']").first.click(timeout=5000)
                    except Exception:
                        try:
                            otp_locator.press("Enter")
                        except Exception:
                            pass
                    status("SUBMITTED_OTP")
                    time.sleep(5)
                    snap(page, "08-after-otp")
                    deadline = time.time() + 120
                    continue

                if is_real_challenge(page) or "/uas/login" in page.url.lower() or "/login" in page.url.lower():
                    body_low = ""
                    try:
                        body_low = (page.inner_text("body") or "")[:1500].lower()
                    except Exception:
                        pass
                    # Detect wrong password cleanly
                    if "wrong email or password" in body_low or "couldn't find a linkedin account" in body_low or "incorrect password" in body_low:
                        status("FAILED:wrong-credentials")
                        return 6
                    if is_real_challenge(page):
                        if headless and any(k in body_low for k in ("security verification", "captcha", "verify you're human", "let's do a quick security check", "app challenge", "check your linkedin app")):
                            status(f"NEED_MANUAL_HELP:headless-challenge:{page.url}")
                            snap(page, "09-challenge")
                            return 4
                        status("NEED_MANUAL_HELP:checkpoint-or-captcha-after-password")
                        snap(page, "09-challenge")
                        if headless:
                            # Give OTP screen a short chance to render, otherwise stop cleanly
                            time.sleep(5)
                            if find_otp_input(page) is not None:
                                continue
                            return 4
                        deadline = max(deadline, time.time() + 180)
                        time.sleep(8)
                        continue
                    # Still on /login — give navigation a moment to complete
                    time.sleep(2)
                    continue

                time.sleep(2)

            if exit_code != 0:
                if is_logged_in(page):
                    if _export_and_sync(context):
                        status("DONE")
                        exit_code = 0
                else:
                    snap(page, "10-final")
                    status(f"FAILED:login-did-not-complete:{page.url}")
        finally:
            context.close()
        return exit_code


if __name__ == "__main__":
    sys.exit(main())
