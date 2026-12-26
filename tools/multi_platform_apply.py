"""Session-backed multi-platform auto-apply runner (PC + Android Termux Debian).

Supports the non-Cloudflare platforms from the user's spreadsheet:
  - Internshala  (freshers & internships — #1 callback source)
  - Naukri       (daily profile refresh + 0-1 yr quick-apply)
  - Cutshort     (Indian product startups)
  - Instahyre    (one-click matched roles)
  - Hirist       (tech-only sister site of Naukri)

HiringCafe and Wellfound are Cloudflare/anti-bot-gated and intentionally kept
manual (links live in tools/MULTI_PLATFORM_QUEUE.md). This script NEVER
bypasses CAPTCHAs, login walls, or anti-bot checks — if one appears, it skips
that job/site cleanly and logs it.

Usage:
    # 1. Log in once per platform (opens visible browser):
    python tools/multi_platform_apply.py --login internshala
    python tools/multi_platform_apply.py --login naukri
    python tools/multi_platform_apply.py --login cutshort
    python tools/multi_platform_apply.py --login instahyre
    python tools/multi_platform_apply.py --login hirist

    # 2. Run automated applications (using queue built by multi_platform.py):
    python tools/multi_platform_apply.py --apply internshala --max 5
    python tools/multi_platform_apply.py --apply naukri --max 5
    python tools/multi_platform_apply.py --apply all --max 5
    python tools/multi_platform_apply.py --naukri-refresh
    python tools/multi_platform_apply.py --status
"""
from __future__ import annotations

import json
import random
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import linkedin_apply as la

QUEUE_JSON = HERE / ".multi_platform_queue.json"
APPLIED_FILE = HERE / ".multi_platform_applied.txt"
LOG_FILE = HERE / ".multi_platform_log.txt"
DEFAULT_RESUME = HERE / "resume" / "Shashhii.pdf"

PLATFORMS = {
    "internshala": {
        "profile_dir": Path.home() / ".internshala-mcp" / "profile",
        "login_url": "https://internshala.com/login/student",
        "logged_out_markers": ("/login", "registration/student"),
    },
    "naukri": {
        "profile_dir": Path.home() / ".naukri-mcp" / "profile",
        "login_url": "https://www.naukri.com/nlogin/login",
        "logged_out_markers": ("nlogin", "/login"),
    },
    "cutshort": {
        "profile_dir": Path.home() / ".cutshort-mcp" / "profile",
        "login_url": "https://cutshort.io/profile/candidate-dashboard",
        "logged_out_markers": ("/login", "signin", "sign-in"),
    },
    "instahyre": {
        "profile_dir": Path.home() / ".instahyre-mcp" / "profile",
        "login_url": "https://www.instahyre.com/login/",
        "logged_out_markers": ("/login",),
    },
    "hirist": {
        "profile_dir": Path.home() / ".hirist-mcp" / "profile",
        "login_url": "https://www.hirist.com/login",
        "logged_out_markers": ("/login",),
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


def has_profile_session(platform_name: str) -> bool:
    pdir = PLATFORMS[platform_name]["profile_dir"]
    return pdir.is_dir() and any(pdir.iterdir())


def is_gated(page) -> bool:
    """Detect CAPTCHA / anti-bot / Cloudflare gates and abort cleanly (never bypass)."""
    try:
        url = (page.url or "").lower()
        if any(k in url for k in ("captcha", "challenge", "cdn-cgi")):
            return True
        txt = (page.inner_text("body") or "")[:2000].lower()
        return any(
            k in txt
            for k in (
                "verify you are human",
                "checking your browser",
                "just a moment...",
                "recaptcha",
                "hcaptcha",
                "access denied",
            )
        )
    except Exception:
        return False


def _launch_kwargs(platform_name: str, headless: bool) -> dict:
    kwargs = la._browser_launch_kwargs(headless=headless)
    kwargs["user_data_dir"] = str(PLATFORMS[platform_name]["profile_dir"])
    PLATFORMS[platform_name]["profile_dir"].mkdir(parents=True, exist_ok=True)
    return kwargs


def interactive_login(platform_name: str) -> int:
    """Open a visible browser so the user can log into a platform once."""
    if platform_name not in PLATFORMS:
        print(f"Unknown platform: {platform_name}. Choose from: {', '.join(PLATFORMS)}")
        return 2
    cfg = PLATFORMS[platform_name]
    from patchright.sync_api import sync_playwright

    print(f"[login] Opening {platform_name} ({cfg['login_url']}).")
    print("[login] Complete login in the browser window, then press ENTER here to save the session.")
    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(**_launch_kwargs(platform_name, headless=False))
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(cfg["login_url"], wait_until="domcontentloaded", timeout=45_000)
            input("Press ENTER once you are logged in... ")
            print(f"[login] Saved session for {platform_name} -> {cfg['profile_dir']}")
        finally:
            ctx.close()
    return 0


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
    if not has_profile_session("internshala"):
        log("Internshala not logged in yet -> run: python tools/multi_platform_apply.py --login internshala")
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
            for job in jobs:
                try:
                    page.goto(job["url"], wait_until="domcontentloaded", timeout=30_000)
                    time.sleep(1.5)
                    if is_gated(page):
                        log(f"Internshala SKIP (captcha/gate): {job['title']}")
                        break
                    if "/login" in page.url:
                        log("Internshala session expired -> re-run --login internshala")
                        break
                    apply_btn = page.locator("button:has-text('Apply now'), #easy_apply_button, #continue_button").first
                    if not apply_btn.is_visible(timeout=5000):
                        log(f"Internshala SKIP (already applied / no button): {job['title']}")
                        continue
                    apply_btn.click()
                    time.sleep(1.5)
                    # Optional "Proceed to application" step
                    proceed = page.locator("button:has-text('Proceed to application')").first
                    if proceed.is_visible(timeout=2500):
                        proceed.click()
                        time.sleep(1.5)
                    resume_pdf = Path(job.get("resume_pdf") or DEFAULT_RESUME)
                    _try_upload_pdf(page, resume_pdf)
                    # Only auto-submit when there are no blocking blank required essays
                    submit_btn = page.locator("input#submit, button:has-text('Submit')").first
                    if submit_btn.is_visible(timeout=3000):
                        # Fill cover letter textarea if present & empty with concise grounded pitch
                        cover = page.locator("textarea[name*='cover_letter' i], textarea#cover_letter_holder").first
                        try:
                            if cover.count() > 0 and cover.is_visible(timeout=800) and not cover.input_value().strip():
                                cover.fill(
                                    f"I am a 2026 B.E. CSE graduate (CGPA 7.83/10) with hands-on internship "
                                    f"experience in Android/Flutter and Generative AI. Excited to contribute to "
                                    f"{job['title']} at {job.get('company') or 'your team'} and available to join immediately."
                                )
                        except Exception:
                            pass
                        submit_btn.click()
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
        finally:
            ctx.close()
    return submitted


def apply_naukri(max_jobs: int = 5, headless: bool = True, refresh_profile: bool = True) -> int:
    if not has_profile_session("naukri"):
        log("Naukri not logged in yet -> run: python tools/multi_platform_apply.py --login naukri")
        return 0

    from patchright.sync_api import sync_playwright
    submitted = 0
    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(**_launch_kwargs("naukri", headless=headless))
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.set_default_timeout(25_000)
        try:
            # 1. Daily profile refresh (highest recruiter visibility lever in India)
            if refresh_profile:
                page.goto("https://www.naukri.com/mnjuser/profile", wait_until="domcontentloaded", timeout=30_000)
                time.sleep(2.5)
                if is_gated(page):
                    log("Naukri SKIP (captcha/gate on profile)")
                    return 0
                if "nlogin" in page.url or "/login" in page.url:
                    log("Naukri session expired -> re-run --login naukri")
                    return 0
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
                return 0

            # 2. Search 0-1 yr fresher software/AI jobs & quick-apply (skip external sites)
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
                    # Only click direct Naukri Apply (skip "Apply on company site")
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
        finally:
            ctx.close()
    return submitted


def apply_instahyre(max_jobs: int = 5, headless: bool = True) -> int:
    if not has_profile_session("instahyre"):
        log("Instahyre not logged in yet -> run: python tools/multi_platform_apply.py --login instahyre")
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
            for job in jobs:
                try:
                    page.goto(job["url"], wait_until="domcontentloaded", timeout=30_000)
                    time.sleep(2)
                    if is_gated(page):
                        log(f"Instahyre SKIP (captcha/gate): {job['title']}")
                        break
                    if "/login" in page.url:
                        log("Instahyre session expired -> re-run --login instahyre")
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
        finally:
            ctx.close()
    return submitted


def apply_cutshort(max_jobs: int = 5, headless: bool = True) -> int:
    if not has_profile_session("cutshort"):
        log("Cutshort not logged in yet -> run: python tools/multi_platform_apply.py --login cutshort")
        return 0
    jobs = [j for j in load_queue("Cutshort") if j["id"] not in load_applied()][:max_jobs]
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
            for job in jobs:
                try:
                    page.goto(job["url"], wait_until="domcontentloaded", timeout=30_000)
                    time.sleep(2)
                    if is_gated(page):
                        log(f"Cutshort SKIP (captcha/gate): {job['title']}")
                        break
                    if any(m in page.url.lower() for m in PLATFORMS["cutshort"]["logged_out_markers"]):
                        log("Cutshort session expired -> re-run --login cutshort")
                        break
                    btn = page.locator("button:has-text('Apply now'), button:has-text('Apply')").first
                    if not btn.is_visible(timeout=3500):
                        continue
                    btn.click()
                    time.sleep(2)
                    resume_pdf = Path(job.get("resume_pdf") or DEFAULT_RESUME)
                    _try_upload_pdf(page, resume_pdf)
                    confirm = page.locator("button:has-text('Send application'), button:has-text('Submit'), button:has-text('Confirm')").first
                    if confirm.is_visible(timeout=3000):
                        confirm.click()
                        time.sleep(2)
                        mark_applied(job["id"])
                        submitted += 1
                        log(f"Cutshort DONE:submitted -> {job['title']} @ {job.get('company')}")
                    else:
                        log(f"Cutshort REVIEW (manual form): {job['title']}")
                    time.sleep(random.uniform(4, 8))
                except Exception as exc:
                    log(f"Cutshort error on {job['title']}: {exc.__class__.__name__}")
        finally:
            ctx.close()
    return submitted


def show_status() -> int:
    print("=== Multi-Platform Session Status ===")
    for name, cfg in PLATFORMS.items():
        ready = "LOGGED_IN_PROFILE" if has_profile_session(name) else "NOT_LOGGED_IN"
        q_count = len(load_queue(name))
        print(f"  {name:12s} | {ready:18s} | queued: {q_count}")
    print(f"  {'hiringcafe':12s} | {'MANUAL (Cloudflare)':18s} | open https://hiringcafe.com/")
    print(f"  {'wellfound':12s} | {'MANUAL (anti-bot)':18s} | open https://wellfound.com/role/l/software-engineer/bengaluru")
    print(f"Total multi-platform applied: {len(load_applied())}")
    return 0


def main() -> int:
    args = sys.argv[1:]
    if "--status" in args or not args:
        return show_status()

    if "--login" in args:
        idx = args.index("--login")
        target = args[idx + 1].lower() if idx + 1 < len(args) else ""
        return interactive_login(target)

    headless = "--headed" not in args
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
        log(f"Multi-platform run finished: +{total} submitted")
        return 0

    print(__doc__)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
