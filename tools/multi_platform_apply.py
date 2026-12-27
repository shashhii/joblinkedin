"""Session-backed multi-platform auto-apply runner (zero-repeat-login setup).

Supports the non-Cloudflare platforms from the user's spreadsheet:
  - Internshala  (freshers & internships — #1 callback source)
  - Naukri       (daily profile refresh + 0-1 yr quick-apply)
  - Cutshort     (Indian product startups)
  - Instahyre    (one-click matched roles)
  - Hirist       (tech-only sister site of Naukri)

Zero-login flow (works identically on PC & Android Termux Debian):
  1. Loads R2 creds (tools/.r2.env) and optional platform creds (tools/.platforms.env).
  2. Automatically pulls & injects saved cookies from Cloudflare R2
     (tools/.session/<platform>_cookies.json) into each browser context.
  3. If a session expired AND credentials are configured in tools/.platforms.env,
     automatically signs back in (stops cleanly if CAPTCHA/OTP appears — never bypasses).
  4. Immediately exports refreshed cookies & pushes them back to R2 so every
     device (PC + phone) stays logged in without manual logins.

HiringCafe and Wellfound are Cloudflare/anti-bot-gated and intentionally kept
manual (links live in tools/MULTI_PLATFORM_QUEUE.md).

Usage:
    # One-time setup (either interactive OR auto-login via tools/.platforms.env):
    python tools/multi_platform_apply.py --login internshala
    python tools/multi_platform_apply.py --auto-login all
    python tools/multi_platform_apply.py --sync-sessions
    python tools/multi_platform_apply.py --restore-sessions

    # Automated runs (auto-injects saved R2 cookies, no repeat login needed):
    python tools/multi_platform_apply.py --apply internshala --max 5
    python tools/multi_platform_apply.py --apply all --max 5
    python tools/multi_platform_apply.py --naukri-refresh
    python tools/multi_platform_apply.py --status
"""
from __future__ import annotations

import json
import os
import random
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import linkedin_apply as la
import r2_sync
import run_local

# Load env files cleanly (never overwrites explicit env vars).
run_local.load_env_file(".r2.env")
run_local.load_env_file(".ai.env")
run_local.load_env_file(".platforms.env")

QUEUE_JSON = HERE / ".multi_platform_queue.json"
APPLIED_FILE = HERE / ".multi_platform_applied.txt"
LOG_FILE = HERE / ".multi_platform_log.txt"
DEFAULT_RESUME = HERE / "resume" / "Shashhii.pdf"

PLATFORMS = {
    "internshala": {
        "profile_dir": Path.home() / ".internshala-mcp" / "profile",
        "login_url": "https://internshala.com/login/student",
        "home_url": "https://internshala.com/student/dashboard",
        "logged_out_markers": ("/login", "registration/student"),
        "email_env": "INTERNSHALA_EMAIL",
        "password_env": "INTERNSHALA_PASSWORD",
        "email_selectors": ["#modal_email", "#email", "input[type='email']", "input[name='email']"],
        "password_selectors": ["#modal_password", "#password", "input[type='password']", "input[name='password']"],
        "submit_selectors": ["#modal_login_submit", "#login_submit", "button[type='submit']"],
    },
    "naukri": {
        "profile_dir": Path.home() / ".naukri-mcp" / "profile",
        "login_url": "https://www.naukri.com/nlogin/login",
        "home_url": "https://www.naukri.com/mnjuser/homepage",
        "logged_out_markers": ("nlogin", "/login"),
        "email_env": "NAUKRI_EMAIL",
        "password_env": "NAUKRI_PASSWORD",
        "email_selectors": ["#usernameField", "input[placeholder*='Email' i]", "input[type='text']"],
        "password_selectors": ["#passwordField", "input[type='password']"],
        "submit_selectors": ["button[type='submit']", "button:has-text('Login')"],
    },
    "cutshort": {
        "profile_dir": Path.home() / ".cutshort-mcp" / "profile",
        "login_url": "https://cutshort.io/profile/candidate-dashboard",
        "home_url": "https://cutshort.io/profile/candidate-dashboard",
        "logged_out_markers": ("/login", "signin", "sign-in"),
        "email_env": "CUTSHORT_EMAIL",
        "password_env": "CUTSHORT_PASSWORD",
        "email_selectors": ["input[type='email']", "input[name='email']"],
        "password_selectors": ["input[type='password']", "input[name='password']"],
        "submit_selectors": ["button[type='submit']", "button:has-text('Continue')", "button:has-text('Login')"],
    },
    "instahyre": {
        "profile_dir": Path.home() / ".instahyre-mcp" / "profile",
        "login_url": "https://www.instahyre.com/login/",
        "home_url": "https://www.instahyre.com/candidate/opportunities/",
        "logged_out_markers": ("/login",),
        "email_env": "INSTAHYRE_EMAIL",
        "password_env": "INSTAHYRE_PASSWORD",
        "email_selectors": ["#email", "input[type='email']", "input[name='email']"],
        "password_selectors": ["#password", "input[type='password']", "input[name='password']"],
        "submit_selectors": ["button[type='submit']", "button:has-text('Login')", "input[type='submit']"],
    },
    "hirist": {
        "profile_dir": Path.home() / ".hirist-mcp" / "profile",
        "login_url": "https://www.hirist.com/login",
        "home_url": "https://www.hirist.com/k/software-developer-jobs?minexp=0&maxexp=1",
        "logged_out_markers": ("/login",),
        "email_env": "HIRIST_EMAIL",
        "password_env": "HIRIST_PASSWORD",
        "email_selectors": ["input[type='email']", "input[name='email']", "input[name='username']"],
        "password_selectors": ["input[type='password']", "input[name='password']"],
        "submit_selectors": ["button[type='submit']", "button:has-text('Login')"],
    },
}


def log(msg: str) -> None:
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] [multi-apply] {msg}"
    print(line, flush=True)
    try:
        with LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def load_applied() -> set[str]:
    if not APPLIED_FILE.exists():
        return set()
    return {x.strip() for x in APPLIED_FILE.read_text(encoding="utf-8").splitlines() if x.strip()}


def mark_applied(job_id: str) -> None:
    with APPLIED_FILE.open("a", encoding="utf-8") as f:
        f.write(job_id + "\n")


def load_queue(platform_name: str | None = None) -> list[dict]:
    if not QUEUE_JSON.exists():
        return []
    try:
        data = json.loads(QUEUE_JSON.read_text(encoding="utf-8"))
        jobs = data.get("jobs", [])
        if platform_name:
            jobs = [j for j in jobs if j.get("platform", "").lower() == platform_name.lower()]
        return jobs
    except Exception:
        return []


def has_credentials(platform_name: str) -> bool:
    cfg = PLATFORMS[platform_name]
    return bool(os.environ.get(cfg["email_env"], "").strip() and os.environ.get(cfg["password_env"], "").strip())


def has_saved_cookies(platform_name: str) -> bool:
    return bool(r2_sync.load_platform_cookies(platform_name))


def has_profile_session(platform_name: str) -> bool:
    pdir = PLATFORMS[platform_name]["profile_dir"]
    return pdir.is_dir() and any(pdir.iterdir())


def has_any_session_source(platform_name: str) -> bool:
    return has_profile_session(platform_name) or has_saved_cookies(platform_name) or has_credentials(platform_name)


def is_gated(page) -> bool:
    """Detect CAPTCHA / anti-bot / Cloudflare gates and abort cleanly (never bypass)."""
    try:
        url = (page.url or "").lower()
        if any(k in url for k in ("captcha", "challenge", "cdn-cgi")):
            return True
        txt = (page.inner_text("body") or "")[:2500].lower()
        return any(
            k in txt
            for k in (
                "verify you are human",
                "checking your browser",
                "just a moment...",
                "recaptcha",
                "hcaptcha",
                "access denied",
                "enter the otp",
                "verification code",
            )
        )
    except Exception:
        return False


def is_logged_out(platform_name: str, url: str) -> bool:
    u = (url or "").lower()
    return any(m in u for m in PLATFORMS[platform_name]["logged_out_markers"])


# Modern React SPAs (Cutshort, Hirist) blank out/stall under the 192MB Render
# V8 heap cap and disabled VizDisplayCompositor, so use clean Chromium flags.
CLEAN_BROWSER_ARGS = [
    "--no-sandbox",
    "--disable-setuid-sandbox",
    "--disable-dev-shm-usage",
    "--disable-gpu",
    "--no-first-run",
    "--no-default-browser-check",
]


def _launch_kwargs(platform_name: str, headless: bool) -> dict:
    kwargs = la._browser_launch_kwargs(headless=headless)
    kwargs["user_data_dir"] = str(PLATFORMS[platform_name]["profile_dir"])
    kwargs["args"] = CLEAN_BROWSER_ARGS
    PLATFORMS[platform_name]["profile_dir"].mkdir(parents=True, exist_ok=True)
    return kwargs


def _inject_platform_session(platform_name: str, context) -> int:
    """Auto-restore from R2 (if missing locally) and inject saved cookies."""
    cookies = r2_sync.load_platform_cookies(platform_name)
    if not cookies and r2_sync.configured():
        r2_sync.restore_platform_session(platform_name)
        cookies = r2_sync.load_platform_cookies(platform_name)
    if not cookies:
        return 0
    try:
        context.add_cookies(cookies)
        log(f"{platform_name}: auto-injected {len(cookies)} saved session cookies")
        return len(cookies)
    except Exception as exc:
        log(f"{platform_name}: cookie inject skipped ({exc.__class__.__name__})")
        return 0


def _save_and_sync_session(platform_name: str, context) -> int:
    """Export live cookies from context and push them to Cloudflare R2."""
    n = r2_sync.export_platform_cookies_from_context(platform_name, context)
    if n:
        r2_sync.upload_platform_session(platform_name)
        log(f"{platform_name}: saved & synced {n} session cookies")
    return n


def _try_auto_login(platform_name: str, page, context) -> bool:
    """Attempt credential login using tools/.platforms.env if cookies expired.

    Stops cleanly if a CAPTCHA, OTP, or anti-bot challenge appears (never bypasses).
    """
    if not has_credentials(platform_name):
        return False
    cfg = PLATFORMS[platform_name]
    email = os.environ[cfg["email_env"]].strip()
    password = os.environ[cfg["password_env"]].strip()

    try:
        log(f"{platform_name}: attempting auto-login from tools/.platforms.env...")
        page.goto(cfg["login_url"], wait_until="domcontentloaded", timeout=35_000)
        time.sleep(2.5)
        if is_gated(page):
            log(f"{platform_name}: CAPTCHA/OTP gate on login page — run --login {platform_name} manually")
            return False

        # Fill email
        filled_email = False
        for sel in cfg["email_selectors"]:
            try:
                loc = page.locator(sel).first
                if loc.is_visible(timeout=2500):
                    loc.click(timeout=1500)
                    loc.fill(email)
                    filled_email = True
                    break
            except Exception:
                continue
        if not filled_email:
            log(f"{platform_name}: email input not found — run --login {platform_name} manually")
            return False

        # Fill password (some portals show it after clicking Continue/Next)
        filled_pw = False
        for sel in cfg["password_selectors"]:
            try:
                loc = page.locator(sel).first
                if loc.is_visible(timeout=1500):
                    loc.click(timeout=1500)
                    loc.fill(password)
                    filled_pw = True
                    break
            except Exception:
                continue

        if not filled_pw:
            # Click Continue/Next to reveal password step
            for sel in cfg["submit_selectors"]:
                try:
                    btn = page.locator(sel).first
                    if btn.is_visible(timeout=1500):
                        btn.click()
                        time.sleep(2.5)
                        break
                except Exception:
                    continue
            for sel in cfg["password_selectors"]:
                try:
                    loc = page.locator(sel).first
                    if loc.is_visible(timeout=3000):
                        loc.click(timeout=1500)
                        loc.fill(password)
                        filled_pw = True
                        break
                except Exception:
                    continue

        if not filled_pw:
            log(f"{platform_name}: password input not found (OTP/SSO flow?) — run --login {platform_name}")
            return False

        # Submit login form
        for sel in cfg["submit_selectors"]:
            try:
                btn = page.locator(sel).first
                if btn.is_visible(timeout=2000):
                    btn.click()
                    break
            except Exception:
                continue

        time.sleep(4.5)
        if is_gated(page):
            log(f"{platform_name}: CAPTCHA/OTP required after submit — run --login {platform_name} once manually")
            return False

        if not is_logged_out(platform_name, page.url):
            _save_and_sync_session(platform_name, context)
            log(f"{platform_name}: auto-login SUCCEEDED! Session cached + synced to R2.")
            return True

        log(f"{platform_name}: auto-login did not complete (still at {page.url})")
        return False
    except Exception as exc:
        log(f"{platform_name}: auto-login error ({exc.__class__.__name__})")
        return False


def ensure_logged_in(platform_name: str, page, context) -> bool:
    """Guarantee a logged-in session using (1) profile/cookies, then (2) auto-login."""
    _inject_platform_session(platform_name, context)
    cfg = PLATFORMS[platform_name]
    try:
        page.goto(cfg["home_url"], wait_until="domcontentloaded", timeout=30_000)
        time.sleep(2.0)
        if is_gated(page):
            log(f"{platform_name}: gated by CAPTCHA/anti-bot")
            return False
        if not is_logged_out(platform_name, page.url):
            return True
    except Exception:
        pass
    # Session missing or expired -> try credential auto-login if configured
    return _try_auto_login(platform_name, page, context)


def interactive_login(platform_name: str) -> int:
    """Open a visible browser once; saves cookies locally AND pushes them to R2."""
    if platform_name not in PLATFORMS:
        print(f"Unknown platform: {platform_name}. Choose from: {', '.join(PLATFORMS)}")
        return 2
    cfg = PLATFORMS[platform_name]
    from patchright.sync_api import sync_playwright

    print(f"[login] Opening {platform_name} ({cfg['login_url']}).")
    print("[login] Complete login once in the browser window, then press ENTER here.")
    print("[login] Cookies will automatically be saved & synced to Cloudflare R2 (never login again!).")
    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(**_launch_kwargs(platform_name, headless=False))
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(cfg["login_url"], wait_until="domcontentloaded", timeout=45_000)
            input("Press ENTER once you are logged in... ")
            n = _save_and_sync_session(platform_name, ctx)
            print(f"[login] Saved {n} cookies for {platform_name} (local + R2).")
        finally:
            ctx.close()
    return 0


def sync_all_sessions() -> int:
    """Export cookies from every existing local browser profile and push to R2."""
    from patchright.sync_api import sync_playwright

    synced = 0
    for name in PLATFORMS:
        if has_profile_session(name):
            with sync_playwright() as pw:
                ctx = pw.chromium.launch_persistent_context(**_launch_kwargs(name, headless=True))
                try:
                    n = _save_and_sync_session(name, ctx)
                    if n:
                        synced += 1
                finally:
                    ctx.close()
        elif has_saved_cookies(name):
            if r2_sync.upload_platform_session(name):
                synced += 1
    log(f"Synced {synced} platform session(s) to R2.")
    return 0


def restore_all_sessions() -> int:
    """Pull all saved platform sessions (plus LinkedIn) from Cloudflare R2."""
    ok = r2_sync.restore_session()
    log(f"Restore from R2: {'OK' if ok else 'no remote objects or R2 not configured'}")
    return 0 if ok else 1


def _first_visible(page, selector: str, timeout_ms: int = 3500):
    """Return the first VISIBLE element matching selector (avoids hidden duplicates)."""
    try:
        loc = page.locator(selector)
        deadline = time.time() + (timeout_ms / 1000.0)
        while time.time() < deadline:
            cnt = min(loc.count(), 12)
            for i in range(cnt):
                cand = loc.nth(i)
                try:
                    if cand.is_visible(timeout=250):
                        return cand
                except Exception:
                    continue
            time.sleep(0.3)
    except Exception:
        pass
    return None


def _safe_click(el) -> None:
    """Scroll into view and click cleanly, falling back to DOM click if obscured."""
    try:
        el.scroll_into_view_if_needed(timeout=4000)
        el.click(timeout=6000)
    except Exception:
        el.evaluate("node => node.click()")


def _try_upload_pdf(page, resume_path: Path) -> bool:
    if not resume_path.exists():
        return False
    try:
        fi = page.locator("input[type='file']").first
        if fi.count() > 0:
            fi.set_input_files(str(resume_path))
            time.sleep(0.8)
            return True
    except Exception:
        pass
    return False


def apply_internshala(max_jobs: int = 5, headless: bool = True) -> int:
    if not has_any_session_source("internshala"):
        log("Internshala: no saved session or credentials yet -> add tools/.platforms.env or run --login internshala")
        return 0
    jobs = [j for j in load_queue("Internshala") if j["id"] not in load_applied()][:max_jobs]
    if not jobs:
        log("Internshala: no unapplied queued jobs (run multi_platform.py first)")
        return 0

    from patchright.sync_api import sync_playwright
    submitted = 0
    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(**_launch_kwargs("internshala", headless=headless))
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.set_default_timeout(25_000)
        try:
            if not ensure_logged_in("internshala", page, ctx):
                log("Internshala: unable to log in automatically — skipping.")
                return 0
            for job in jobs:
                try:
                    page.goto(job["url"], wait_until="domcontentloaded", timeout=30_000)
                    time.sleep(1.5)
                    if is_gated(page):
                        log(f"Internshala SKIP (captcha/gate): {job['title']}")
                        break
                    apply_btn = _first_visible(
                        page,
                        "button:has-text('Apply now'), #easy_apply_button, #continue_button",
                        timeout_ms=5000,
                    )
                    if not apply_btn:
                        log(f"Internshala SKIP (already applied / no visible button): {job['title']}")
                        continue
                    _safe_click(apply_btn)
                    time.sleep(2.5)
                    if is_logged_out("internshala", page.url) or "registration/student" in (page.title() or "").lower():
                        log("Internshala session expired/incomplete -> run: python tools/multi_platform_apply.py --login internshala")
                        break
                    proceed = _first_visible(
                        page,
                        "button:has-text('Proceed to application'), button:has-text('Continue')",
                        timeout_ms=3000,
                    )
                    if proceed:
                        _safe_click(proceed)
                        time.sleep(2.0)
                    _try_upload_pdf(page, Path(job.get("resume_pdf") or DEFAULT_RESUME))
                    submit_btn = _first_visible(
                        page,
                        "input#submit, button#submit, button:has-text('Submit')",
                        timeout_ms=4000,
                    )
                    if submit_btn:
                        cover = _first_visible(
                            page,
                            "textarea[name*='cover_letter' i], textarea#cover_letter_holder, textarea",
                            timeout_ms=1200,
                        )
                        try:
                            if cover and not cover.input_value().strip():
                                cover.fill(
                                    f"I am a 2026 B.E. CSE graduate (CGPA 7.83/10) with hands-on internship "
                                    f"experience in Android/Flutter and Generative AI. Excited to contribute to "
                                    f"{job['title']} at {job.get('company') or 'your team'} and available immediately."
                                )
                        except Exception:
                            pass
                        _safe_click(submit_btn)
                        time.sleep(2.5)
                        if is_gated(page):
                            log(f"Internshala SKIP (captcha on submit): {job['title']}")
                            break
                        body = (page.inner_text("body") or "").lower()
                        if "application has been submitted" in body or "already applied" in body or "submitted successfully" in body:
                            mark_applied(job["id"])
                            submitted += 1
                            log(f"Internshala DONE:submitted -> {job['title']} @ {job.get('company')}")
                        else:
                            log(f"Internshala REVIEW (needs custom answer): {job['title']}")
                    else:
                        log(f"Internshala SKIP (no submit button / custom form): {job['title']}")
                    time.sleep(random.uniform(4, 8))
                except Exception as exc:
                    log(f"Internshala error on {job['title']}: {exc.__class__.__name__}")
            _save_and_sync_session("internshala", ctx)
        finally:
            ctx.close()
    return submitted


def apply_naukri(max_jobs: int = 5, headless: bool = True, refresh_profile: bool = True) -> int:
    if not has_any_session_source("naukri"):
        log("Naukri: no saved session or credentials yet -> add tools/.platforms.env or run --login naukri")
        return 0

    from patchright.sync_api import sync_playwright
    submitted = 0
    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(**_launch_kwargs("naukri", headless=headless))
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.set_default_timeout(25_000)
        try:
            if not ensure_logged_in("naukri", page, ctx):
                log("Naukri: unable to log in automatically — skipping.")
                return 0
            if refresh_profile:
                page.goto("https://www.naukri.com/mnjuser/profile", wait_until="domcontentloaded", timeout=30_000)
                time.sleep(2.5)
                if not is_gated(page):
                    edit = page.locator("span.edit.icon, em.edit").first
                    if edit.is_visible(timeout=4000):
                        edit.click()
                        time.sleep(1.2)
                        save = page.get_by_role("button", name="Save").first
                        if save.is_visible(timeout=4000):
                            save.click()
                            time.sleep(1.5)
                            log("Naukri profile refreshed (boosts recruiter search ranking)!")
            if max_jobs <= 0:
                _save_and_sync_session("naukri", ctx)
                return 0

            search_url = "https://www.naukri.com/software-developer-python-react-fresher-jobs-in-bengaluru?experience=0"
            page.goto(search_url, wait_until="domcontentloaded", timeout=30_000)
            time.sleep(3)
            if is_gated(page):
                log("Naukri SKIP (captcha/gate on search)")
                return 0
            links = page.locator("a.title").all()[: max_jobs * 2]
            job_urls: list[tuple[str, str]] = []
            for a in links:
                try:
                    href = a.get_attribute("href") or ""
                    title = (a.inner_text() or "").strip()
                    if href and "naukri.com/job-listings" in href and f"naukri:{href[-24:]}" not in load_applied():
                        job_urls.append((title, href))
                except Exception:
                    continue
            for title, jurl in job_urls:
                if submitted >= max_jobs:
                    break
                try:
                    page.goto(jurl, wait_until="domcontentloaded", timeout=25_000)
                    time.sleep(2)
                    if is_gated(page):
                        log(f"Naukri SKIP (captcha/gate): {title}")
                        break
                    ext = page.locator("button:has-text('Apply on company site')").first
                    if ext.is_visible(timeout=1200):
                        continue
                    apply_btn = page.locator("#apply-button, button:has-text('Apply')").first
                    if not apply_btn.is_visible(timeout=3000):
                        continue
                    btn_txt = (apply_btn.inner_text() or "").lower()
                    if "applied" in btn_txt or "company site" in btn_txt:
                        continue
                    apply_btn.click()
                    time.sleep(2.5)
                    body = (page.inner_text("body") or "").lower()
                    if "you have successfully applied" in body or "already applied" in body:
                        mark_applied(f"naukri:{jurl[-24:]}")
                        submitted += 1
                        log(f"Naukri DONE:submitted -> {title}")
                    else:
                        log(f"Naukri SKIP (chatbot/custom screening): {title}")
                    time.sleep(random.uniform(4, 8))
                except Exception as exc:
                    log(f"Naukri error on {title}: {exc.__class__.__name__}")
            _save_and_sync_session("naukri", ctx)
        finally:
            ctx.close()
    return submitted


def apply_instahyre(max_jobs: int = 5, headless: bool = True) -> int:
    if not has_any_session_source("instahyre"):
        log("Instahyre: no saved session or credentials yet -> add tools/.platforms.env or run --login instahyre")
        return 0
    jobs = [j for j in load_queue("Instahyre") if j["id"] not in load_applied()][:max_jobs]
    if not jobs:
        log("Instahyre: no unapplied queued jobs")
        return 0

    from patchright.sync_api import sync_playwright
    submitted = 0
    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(**_launch_kwargs("instahyre", headless=headless))
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.set_default_timeout(25_000)
        try:
            if not ensure_logged_in("instahyre", page, ctx):
                log("Instahyre: unable to log in automatically — skipping.")
                return 0
            for job in jobs:
                try:
                    page.goto(job["url"], wait_until="domcontentloaded", timeout=30_000)
                    time.sleep(2)
                    if is_gated(page):
                        log(f"Instahyre SKIP (captcha/gate): {job['title']}")
                        break
                    btn = page.locator("button:has-text('Apply')").first
                    if btn.is_visible(timeout=3500):
                        btn.click()
                        time.sleep(2)
                        mark_applied(job["id"])
                        submitted += 1
                        log(f"Instahyre DONE:submitted -> {job['title']} @ {job.get('company')}")
                    time.sleep(random.uniform(4, 7))
                except Exception as exc:
                    log(f"Instahyre error on {job['title']}: {exc.__class__.__name__}")
            _save_and_sync_session("instahyre", ctx)
        finally:
            ctx.close()
    return submitted


def _is_allowed_location(loc: str) -> bool:
    """Strictly keep only Mysore, Bengaluru/Bangalore, or Remote roles."""
    s = (loc or "").lower()
    return any(k in s for k in ("mysore", "mysuru", "bengaluru", "bangalore", "remote", "work from home", "anywhere"))


def apply_cutshort(max_jobs: int = 5, headless: bool = True) -> int:
    if not has_any_session_source("cutshort"):
        log("Cutshort: no saved session or credentials yet -> add tools/.platforms.env or run --login cutshort")
        return 0
    jobs = [
        j for j in load_queue("Cutshort")
        if j["id"] not in load_applied() and _is_allowed_location(j.get("location", ""))
    ][:max_jobs]
    if not jobs:
        log("Cutshort: no unapplied queued jobs")
        return 0

    from patchright.sync_api import sync_playwright
    submitted = 0
    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(**_launch_kwargs("cutshort", headless=headless))
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.set_default_timeout(25_000)
        try:
            if not ensure_logged_in("cutshort", page, ctx):
                log("Cutshort: unable to log in automatically — skipping.")
                return 0
            for job in jobs:
                try:
                    page.goto(job["url"], wait_until="domcontentloaded", timeout=30_000)
                    time.sleep(2)
                    if is_gated(page):
                        log(f"Cutshort SKIP (captcha/gate): {job['title']}")
                        break
                    btn = _first_visible(
                        page,
                        "button:has-text('Apply to this job'), button:has-text('Apply now')",
                        timeout_ms=6000,
                    )
                    if not btn:
                        log(f"Cutshort SKIP (no visible Apply button): {job['title']}")
                        continue
                    _safe_click(btn)

                    # Step through Cutshort's SPA flow:
                    # job page ("Apply to this job") -> all-jobs?jobid=... ("Apply now")
                    # -> "Please verify your data" ("Save and continue") -> final confirm/applied.
                    done = False
                    clicked_send = False
                    for step in range(8):
                        time.sleep(3.0)
                        if is_gated(page):
                            log(f"Cutshort SKIP (captcha/gate): {job['title']}")
                            return submitted
                        if is_logged_out("cutshort", page.url):
                            log("Cutshort redirected to login — session expired")
                            return submitted
                        body_low = (page.inner_text("body") or "").lower()
                        strict_markers = (
                            "you have applied",
                            "already applied",
                            "application sent",
                            "applied successfully",
                            "application submitted",
                            "your application has been",
                        )
                        matched = next((m for m in strict_markers if m in body_low), "")
                        if not matched and clicked_send and "view conversation" in body_low:
                            matched = "view conversation (after send)"
                        if matched:
                            mark_applied(job["id"])
                            submitted += 1
                            log(f"Cutshort DONE:submitted [{matched}] -> {job['title']} @ {job.get('company')}")
                            done = True
                            break
                        # Handle Cutshort's "Please verify your data before applying" required fields
                        if "not working currently" in body_low:
                            try:
                                nwc = page.get_by_text("Not working currently", exact=True).first
                                if nwc.is_visible(timeout=1000):
                                    nwc.scroll_into_view_if_needed(timeout=2000)
                                    nwc.click(timeout=3000)
                                    time.sleep(0.4)
                            except Exception:
                                pass
                        if "i hereby declare" in body_low:
                            try:
                                decl = page.get_by_text("I hereby declare", exact=False).first
                                if decl.is_visible(timeout=1000):
                                    decl.scroll_into_view_if_needed(timeout=2000)
                                    cb = page.locator("input[type='checkbox']").last
                                    if cb.count() > 0 and not cb.is_checked():
                                        decl.click(timeout=3000)
                                        time.sleep(0.4)
                            except Exception:
                                pass

                        # Prefer modal confirm/save/send buttons over background 'Apply now'
                        nxt = None
                        for btn_sel in (
                            "button:has-text('Send application')",
                            "button:has-text('Submit application')",
                            "button:has-text('Save and continue')",
                            "button:has-text('Apply without completing profile')",
                            "button:has-text('Confirm')",
                            "button:has-text('Submit')",
                            "button:has-text('Send')",
                        ):
                            cand = _first_visible(page, btn_sel, timeout_ms=1000)
                            if cand:
                                nxt = cand
                                break
                        if not nxt and step == 0:
                            nxt = _first_visible(page, "button:has-text('Apply now')", timeout_ms=2500)
                        elif not nxt and "all-jobs" in page.url and step <= 2:
                            nxt = _first_visible(page, "button:has-text('Apply now')", timeout_ms=1500)
                        if nxt:
                            nxt_txt = (nxt.inner_text() or "").strip()
                            if any(k in nxt_txt.lower() for k in ("send", "submit", "confirm", "save and continue")):
                                clicked_send = True
                            log(f"Cutshort step {step}: clicking {nxt_txt!r} ({job['title']})")
                            _safe_click(nxt)
                            continue
                        # Wait once more for SPA hydration if body is still sparse
                        if len(body_low.strip()) < 80:
                            time.sleep(3.0)
                            continue
                        break
                    if not done:
                        log(f"Cutshort REVIEW (needs manual step): {job['title']}")
                    time.sleep(random.uniform(4, 8))
                except Exception as exc:
                    log(f"Cutshort error on {job['title']}: {exc.__class__.__name__}: {str(exc)[:80]}")
            _save_and_sync_session("cutshort", ctx)
        finally:
            ctx.close()
    return submitted


def _hirist_confirms_applied(page) -> str:
    """Return non-empty reason ONLY when Hirist explicitly confirms *this* application."""
    try:
        cur_url = (page.url or "").lower()
        if "/job/applied" in cur_url:
            return f"url={cur_url}"
        body_low = (page.inner_text("body") or "").lower()
        for phrase in (
            "applied successfully",
            "application submitted",
            "you have applied",
            "already applied",
            "successfully applied",
            "thank you for applying",
        ):
            if phrase in body_low:
                return f"banner={phrase}"
        # Check if an exact 'Applied' button replaced the 'Apply' button
        has_exact_applied = page.evaluate(
            """() => Array.from(document.querySelectorAll('button, a'))
                .some(el => el.offsetParent !== null && /^\\s*applied\\s*$/i.test(el.innerText || ''))"""
        )
        if has_exact_applied:
            return "button=Applied"
    except Exception:
        pass
    return ""


def _fill_hirist_screening(page) -> str:
    """Fill Hirist's screening questionnaire using linkedin_apply rules + AI fallback."""
    # Wait for the screening form SPA to finish hydrating
    for _ in range(15):
        txt = (page.inner_text("body") or "").strip()
        if "submit application" in txt.lower() or "submit a form" in txt.lower():
            break
        time.sleep(1.0)

    # Answer every visible empty textarea using its question container text
    tas = page.locator("textarea")
    for i in range(tas.count()):
        ta = tas.nth(i)
        try:
            if not ta.is_visible(timeout=400) or (ta.input_value() or "").strip():
                continue
            q_text = ta.evaluate(
                """el => {
                    let n = el.parentElement;
                    for (let d = 0; d < 7 && n; d++) {
                        const t = (n.innerText || '').trim();
                        const cleaned = t.replace(/\\d+\\s*characters left/gi, '').trim();
                        if (cleaned && cleaned.length > 8 && cleaned.length < 400) return cleaned;
                        n = n.parentElement;
                    }
                    return el.placeholder || '';
                }"""
            )
            ans = la.resolve_question(q_text)
            if ans is None and la.ai_assist is not None and q_text.strip():
                try:
                    ans = la.ai_assist.answer_question(q_text)
                except Exception:
                    pass
            if ans is None:
                ql = q_text.lower()
                if any(k in ql for k in ("notice", "availability", "ctc", "salary")):
                    ans = "0"
                elif any(k in ql for k in ("experience", "years")):
                    ans = "1"
                else:
                    ans = "Yes"
            ta.click(timeout=1500)
            ta.fill(str(ans))
            q_short = " ".join(q_text.split())[:60]
            log(f"Hirist answered textarea[{i}]: {q_short!r} -> {str(ans)[:40]}")
        except Exception as exc:
            log(f"Hirist textarea[{i}] error: {exc.__class__.__name__}")

    # Answer YES/NO radio/button groups on Hirist screening
    try:
        yes_btns = page.locator("label:has-text('YES'), label:has-text('Yes'), input[type='radio']")
        # Prefer clicking YES labels for office/relocation/skill questions
        for i in range(min(page.locator("label").count(), 20)):
            lbl = page.locator("label").nth(i)
            try:
                if not lbl.is_visible(timeout=200):
                    continue
                lt = (lbl.inner_text() or "").strip().upper()
                if lt == "YES":
                    _safe_click(lbl)
                    time.sleep(0.2)
            except Exception:
                continue
        # Fallback if rendered as clickable text/div without <label>
        page.evaluate(
            """() => {
                const els = Array.from(document.querySelectorAll('span, div, button'));
                for (const el of els) {
                    if (el.offsetParent === null) continue;
                    const t = (el.innerText || '').trim().toUpperCase();
                    if (t === 'YES' && el.children.length === 0) {
                        const parentTxt = ((el.parentElement && el.parentElement.innerText) || '').toUpperCase();
                        if (parentTxt.includes('NO')) el.click();
                    }
                }
            }"""
        )
    except Exception:
        pass

    # Submit the screening form
    sub = _first_visible(page, "button:has-text('Submit Application'), button[type='submit']:has-text('Submit')", timeout_ms=4000)
    if not sub:
        return ""
    _safe_click(sub)
    time.sleep(5.0)
    return _hirist_confirms_applied(page)


def apply_hirist(max_jobs: int = 5, headless: bool = True) -> int:
    """Open Hirist jobfeed filtered to 0-1 yrs / fresher roles and click Apply."""
    if not has_any_session_source("hirist"):
        log("Hirist: no saved session yet -> run --login hirist")
        return 0

    # Verify Hirist session & fresher jobfeed cleanly (0-1 yrs filter)
    import llm_filter
    from patchright.sync_api import sync_playwright
    submitted = 0
    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(**_launch_kwargs("hirist", headless=headless))
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.set_default_timeout(25_000)
        try:
            _inject_platform_session("hirist", ctx)
            # /jobfeed returns personalized 0-3 yr matching tech jobs directly
            page.goto("https://www.hirist.com/jobfeed", wait_until="domcontentloaded", timeout=30_000)
            time.sleep(4.0)
            if is_gated(page):
                log("Hirist SKIP (captcha/gate)")
                return 0
            if is_logged_out("hirist", page.url):
                log("Hirist session expired -> re-run --login hirist")
                return 0
            log(f"Hirist loaded jobfeed: {page.url}")
            raw_links = page.evaluate(
                """() => Array.from(document.querySelectorAll('a[href*="/j/"]')).slice(0, 20)
                    .map(a => {
                        const card = a.closest('div[class*="job"], li, article') || a.parentElement?.parentElement || a.parentElement;
                        return {t: (a.innerText || '').trim(), c: (card ? card.innerText : '').trim(), h: a.href.split('?')[0]};
                    })"""
            )
            applied_set = load_applied()
            seen_urls: set[str] = set()
            candidates: list[tuple[str, str]] = []
            for item in raw_links:
                h = item.get("h") or ""
                t = (item.get("t") or "").splitlines()[0].strip() if item.get("t") else ""
                if not h or h in seen_urls or f"hirist:{h.split('-')[-1]}" in applied_set:
                    continue
                seen_urls.add(h)
                if not t or llm_filter.is_title_disqualified(t):
                    continue
                # Only apply to fresher/junior/0-2 yr roles in Mysore, Bengaluru, or Remote
                full_t = ((item.get("c") or "") + " " + (item.get("t") or "")).lower()
                if (
                    any(k in full_t for k in ("0 - ", "1 - 2", "junior", "intern", "fresher"))
                    and _is_allowed_location(full_t)
                ):
                    candidates.append((t[:70], h))

            for title, jurl in candidates[:max_jobs]:
                try:
                    page.goto(jurl, wait_until="domcontentloaded", timeout=30_000)
                    time.sleep(3.0)
                    if is_gated(page):
                        log(f"Hirist SKIP (captcha/gate): {title}")
                        break
                    apply_btn = _first_visible(page, "button:has-text('Apply')", timeout_ms=4000)
                    if not apply_btn:
                        continue
                    # Skip if button already says 'Applied'
                    if (apply_btn.inner_text() or "").strip().lower() == "applied":
                        continue
                    _safe_click(apply_btn)
                    time.sleep(5.0)
                    if "screening" in page.url.lower():
                        log(f"Hirist filling screening form: {title}")
                        reason = _fill_hirist_screening(page)
                        if reason:
                            mark_applied(f"hirist:{jurl.split('-')[-1]}")
                            submitted += 1
                            log(f"Hirist DONE:submitted [{reason}] -> {title}")
                        else:
                            log(f"Hirist REVIEW (screening not confirmed): {title} -> {page.url}")
                    else:
                        reason = _hirist_confirms_applied(page)
                        if reason:
                            mark_applied(f"hirist:{jurl.split('-')[-1]}")
                            submitted += 1
                            log(f"Hirist DONE:submitted [{reason}] -> {title}")
                        else:
                            log(f"Hirist REVIEW (no confirm banner/button): {title} -> {page.url}")
                    time.sleep(random.uniform(3, 6))
                except Exception as exc:
                    log(f"Hirist error on {title}: {exc.__class__.__name__}")
            if not candidates:
                log("Hirist: logged in cleanly on jobfeed (no 0-2 yr matches right now).")
            _save_and_sync_session("hirist", ctx)
        finally:
            ctx.close()
    return submitted


def show_status() -> int:
    print("=== Multi-Platform Zero-Login Session Status ===")
    print(f"  {'linkedin':12s} | cookies={'YES' if r2_sync.load_cookies() else 'NO':3s} | r2={'ON' if r2_sync.configured() else 'OFF'}")
    for name in PLATFORMS:
        prof = "Y" if has_profile_session(name) else "N"
        cook = "Y" if has_saved_cookies(name) else "N"
        cred = "Y" if has_credentials(name) else "N"
        q_count = len(load_queue(name))
        print(f"  {name:12s} | profile={prof} cookies={cook} env_creds={cred} | queued: {q_count}")
    print(f"  {'naukri':12s} | note: Akamai blocks headless — run with --headed or manually")
    print(f"  {'instahyre':12s} | note: Cloudflare blocks headless — open in normal browser")
    print(f"  {'hiringcafe':12s} | MANUAL (Cloudflare)  | https://hiringcafe.com/")
    print(f"  {'wellfound':12s} | MANUAL (anti-bot)    | https://wellfound.com/role/l/software-engineer/bengaluru")
    print(f"Total multi-platform applied: {len(load_applied())}")
    return 0


def main() -> int:
    args = sys.argv[1:]
    if "--status" in args or not args:
        return show_status()
    if "--sync-sessions" in args:
        return sync_all_sessions()
    if "--restore-sessions" in args:
        return restore_all_sessions()
    if "--login" in args:
        idx = args.index("--login")
        target = args[idx + 1].lower() if idx + 1 < len(args) else ""
        return interactive_login(target)

    headless = "--headed" not in args
    if "--auto-login" in args:
        idx = args.index("--auto-login")
        target = args[idx + 1].lower() if idx + 1 < len(args) else "all"
        names = list(PLATFORMS) if target == "all" else [target]
        from patchright.sync_api import sync_playwright
        for name in names:
            if name not in PLATFORMS:
                continue
            if not has_credentials(name):
                log(f"{name}: no creds in tools/.platforms.env — skipping auto-login")
                continue
            with sync_playwright() as pw:
                ctx = pw.chromium.launch_persistent_context(**_launch_kwargs(name, headless=headless))
                try:
                    page = ctx.pages[0] if ctx.pages else ctx.new_page()
                    ensure_logged_in(name, page, ctx)
                finally:
                    ctx.close()
        return 0

    max_jobs = 5
    if "--max" in args:
        idx = args.index("--max")
        if idx + 1 < len(args):
            max_jobs = int(args[idx + 1])

    if "--naukri-refresh" in args:
        apply_naukri(max_jobs=0, headless=headless, refresh_profile=True)
        return 0

    if "--apply" in args:
        idx = args.index("--apply")
        target = args[idx + 1].lower() if idx + 1 < len(args) else "all"
        total = 0
        if target in ("internshala", "all"):
            total += apply_internshala(max_jobs=max_jobs, headless=headless)
        if target in ("naukri", "all"):
            total += apply_naukri(max_jobs=max_jobs, headless=headless, refresh_profile=True)
        if target in ("cutshort", "all"):
            total += apply_cutshort(max_jobs=max_jobs, headless=headless)
        if target in ("instahyre", "all"):
            total += apply_instahyre(max_jobs=max_jobs, headless=headless)
        if target in ("hirist", "all"):
            total += apply_hirist(max_jobs=max_jobs, headless=headless)
        if total > 0 and r2_sync.configured():
            if r2_sync.upload_state_file(".multi_platform_applied.txt"):
                log("synced .multi_platform_applied.txt to R2")
        log(f"Multi-platform run finished: +{total} submitted")
        return 0

    print(__doc__)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
