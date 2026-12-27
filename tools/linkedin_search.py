"""Search LinkedIn for fresh Easy Apply jobs and save results to a file.

Uses a fast direct HTTP endpoint first (works natively on Android Termux,
Linux, Windows, macOS, and Cloud with zero browser overhead), and falls back
to headless Chromium (Patchright) if HTTP returns 0 jobs.

Also exports ``BROWSER_ARGS`` and ``extract_jobs(page)`` for ``server.py``
diagnostics (``/probe``).
"""
from __future__ import annotations

import html
import json
import os
import random
import re
import sys
import time
from pathlib import Path
from urllib.parse import quote_plus

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

RESULTS_FILE = HERE / ".search_results.txt"
COOKIE_FILE = HERE / ".session" / "cookies.json"
PROFILE_DIR = Path.home() / ".linkedin-mcp" / "profile"

# Shared Chromium flags (used by browser fallback and server.py /probe).
BROWSER_ARGS = [
    "--start-maximized",
    "--no-sandbox",
    "--disable-setuid-sandbox",
    "--disable-dev-shm-usage",
    "--disable-gpu",
    "--disable-extensions",
    "--no-first-run",
    "--no-default-browser-check",
    "--js-flags=--max-old-space-size=192",
    "--disable-features=Translate,OptimizationHints,InterestFeedContentSuggestions,"
    "PrivacySandboxSettings4,ThirdPartyStoragePartitioning,VizDisplayCompositor,"
    "PaintHolding,MediaRouter,AudioService",
    "--disable-background-networking",
    "--disable-component-update",
    "--mute-audio",
    "--disable-logging",
    "--disable-breakpad",
    "--disable-crash-reporter",
    "--disable-hang-monitor",
    "--disable-notifications",
    "--disable-sync",
]

# (keywords, location) — broad search across India's top tech hubs and remote.
SEARCHES = [
    # Bengaluru Hub
    ("software engineer", "Bengaluru"),
    ("full stack developer", "Bengaluru"),
    ("python developer", "Bengaluru"),
    ("android developer", "Bengaluru"),
    ("backend developer", "Bengaluru"),
    ("frontend developer", "Bengaluru"),
    ("java developer", "Bengaluru"),
    ("react developer", "Bengaluru"),
    ("machine learning", "Bengaluru"),
    ("data analyst", "Bengaluru"),
    ("data engineer", "Bengaluru"),
    ("devops engineer", "Bengaluru"),
    ("software developer", "Bengaluru"),
    ("web developer", "Bengaluru"),
    ("AI engineer", "Bengaluru"),
    ("cloud engineer", "Bengaluru"),
    ("mobile developer", "Bengaluru"),
    ("flutter developer", "Bengaluru"),
    ("software engineer intern", "Bengaluru"),
    ("fresher software developer", "Bengaluru"),
    # Mysore & Karnataka Hubs
    ("software developer", "Mysore"),
    ("software engineer", "Mysore"),
    ("python developer", "Mysore"),
    ("intern software", "Mysore"),
    # Hyderabad Hub
    ("software engineer", "Hyderabad"),
    ("full stack developer", "Hyderabad"),
    ("python developer", "Hyderabad"),
    ("java developer", "Hyderabad"),
    ("react developer", "Hyderabad"),
    ("data engineer", "Hyderabad"),
    ("AI engineer", "Hyderabad"),
    # Pune Hub
    ("software developer", "Pune"),
    ("python developer", "Pune"),
    ("full stack developer", "Pune"),
    ("react developer", "Pune"),
    ("java developer", "Pune"),
    # Chennai Hub
    ("software engineer", "Chennai"),
    ("python developer", "Chennai"),
    ("full stack developer", "Chennai"),
    # Delhi NCR / Noida / Gurgaon
    ("software developer", "Noida"),
    ("software engineer", "Gurugram"),
    ("python developer", "Noida"),
    ("full stack developer", "Gurugram"),
    # Mumbai Hub
    ("software engineer", "Mumbai"),
    ("full stack developer", "Mumbai"),
    # Remote / India-wide
    ("AI engineer", "India"),
    ("prompt engineer", "India"),
    ("gen ai engineer", "India"),
    ("frontend developer", "India"),
    ("react developer", "India"),
    ("backend developer", "India"),
    ("full stack developer", "India"),
    ("python developer", "India"),
    ("django developer", "India"),
    ("fastapi developer", "India"),
    ("node.js developer", "India"),
    ("golang developer", "India"),
    ("dotnet developer", "India"),
    ("qa engineer", "India"),
    ("software engineer", "India"),
    ("data analyst", "India"),
    ("data engineer", "India"),
    ("web developer", "India"),
    ("flutter developer", "India"),
    ("intern software", "India"),
    ("graduate engineer trainee", "India"),
    ("associate software engineer", "India"),
    ("junior developer", "India"),
    ("fresher python developer", "India"),
    ("junior software engineer", "India"),
]


def _clean_text(raw: str) -> str:
    """Decode HTML entities, collapse whitespace, and strip pipe delimiters."""
    text = html.unescape(re.sub(r"<[^>]+>", " ", raw or ""))
    text = re.sub(r"\s+", " ", text).strip()
    return text.replace("|", " - ")


def load_session_credentials() -> tuple[dict, str]:
    """Load session cookies and CSRF token."""
    cookies_dict = {}
    csrf_token = ""
    if not COOKIE_FILE.exists():
        try:
            import r2_sync
            r2_sync.restore_session()
        except Exception:
            pass

    if COOKIE_FILE.exists():
        try:
            raw_cookies = json.loads(COOKIE_FILE.read_text(encoding="utf-8"))
            for c in raw_cookies:
                cookies_dict[c["name"]] = c["value"]
                if c["name"] == "JSESSIONID":
                    csrf_token = c["value"].strip('"')
        except Exception:
            pass
    return cookies_dict, csrf_token


def _save_results(all_jobs: dict[str, dict]) -> None:
    """Write the current results to RESULTS_FILE (incremental save)."""
    try:
        lines = []
        for j in all_jobs.values():
            lines.append(
                f"{j['id']} | {_clean_text(j['title'])} | {_clean_text(j['company'])} | "
                f"{_clean_text(j['location'])} | {'EASY' if j['easy'] else 'EXTERNAL'} | {j['url']}"
            )
        RESULTS_FILE.write_text("\n".join(lines), encoding="utf-8")
    except OSError:
        pass


def _parse_job_cards(html_text: str, location_fallback: str, title_fallback: str,
                     requested_easy: bool) -> list[dict]:
    """Parse job cards from LinkedIn seeMoreJobPostings HTML response."""
    jobs: list[dict] = []
    cards = re.findall(r"<li[^>]*>(.*?)</li>", html_text, re.DOTALL)
    for card in cards:
        m_id = (
            re.search(r'data-entity-urn="urn:li:jobPosting:(\d+)"', card)
            or re.search(r"/jobs/view/(\d+)", card)
            or re.search(r"jobPosting:(\d+)", card)
        )
        if not m_id:
            continue
        job_id = m_id.group(1)

        m_title = re.search(
            r'<h3[^>]*class="[^"]*base-search-card__title[^"]*"[^>]*>(.*?)</h3>',
            card, re.DOTALL,
        )
        title = _clean_text(m_title.group(1)) if m_title else _clean_text(title_fallback)

        m_comp = (
            re.search(
                r'<h4[^>]*class="[^"]*base-search-card__subtitle[^"]*"[^>]*>\s*<a[^>]*>(.*?)</a>',
                card, re.DOTALL,
            )
            or re.search(
                r'<h4[^>]*class="[^"]*base-search-card__subtitle[^"]*"[^>]*>(.*?)</h4>',
                card, re.DOTALL,
            )
        )
        company = _clean_text(m_comp.group(1)) if m_comp else ""

        m_loc = re.search(
            r'<span[^>]*class="[^"]*job-search-card__location[^"]*"[^>]*>(.*?)</span>',
            card, re.DOTALL,
        )
        job_loc = _clean_text(m_loc.group(1)) if m_loc else _clean_text(location_fallback)

        # Guest API often ignores f_AL=true; only trust explicit marker or fallback flag.
        easy = ("easy apply" in card.lower()) or requested_easy

        jobs.append({
            "id": job_id,
            "title": title,
            "company": company,
            "location": job_loc,
            "easy": easy,
            "url": f"https://www.linkedin.com/jobs/view/{job_id}/",
        })
    return jobs


def http_search(max_target_jobs: int = 160, pages_per_query: int = 2) -> dict[str, dict]:
    """High-speed direct HTTP job search engine with pagination and backoff."""
    import requests

    cookies_dict, csrf_token = load_session_credentials()
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    if csrf_token:
        headers["csrf-token"] = csrf_token

    all_jobs: dict[str, dict] = {}
    search_list = list(SEARCHES)
    random.shuffle(search_list)
    rate_limit_hits = 0

    print(
        f"[search] starting HTTP search ({len(search_list)} queries, "
        f"target {max_target_jobs} jobs)...",
        flush=True,
    )

    for keywords, location in search_list:
        if len(all_jobs) >= max_target_jobs:
            break

        for page_idx in range(pages_per_query):
            if len(all_jobs) >= max_target_jobs:
                break
            start = page_idx * 25
            url = (
                "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search?"
                f"keywords={quote_plus(keywords)}&location={quote_plus(location)}"
                f"&f_AL=true&f_E=1%2C2%2C3&f_TPR=r604800&sortBy=DD&start={start}"
            )
            try:
                # Guest endpoint works best without auth cookies (avoids invalidating li_at),
                # only send cookies if explicitly requested via SEARCH_USE_COOKIES=1.
                use_cookies = os.environ.get("SEARCH_USE_COOKIES", "").strip() == "1"
                r = requests.get(
                    url,
                    headers=headers,
                    cookies=cookies_dict if use_cookies else None,
                    timeout=15,
                )
                if r.status_code == 429:
                    rate_limit_hits += 1
                    print(
                        f"[search] 429 rate-limited on '{keywords}' @ {location} "
                        f"(hit {rate_limit_hits})",
                        flush=True,
                    )
                    if rate_limit_hits >= 3:
                        print("[search] stopping HTTP search early due to rate limit", flush=True)
                        return all_jobs
                    time.sleep(random.uniform(3.0, 6.0))
                    continue

                if r.status_code != 200 or not r.text:
                    break

                rate_limit_hits = 0
                parsed = _parse_job_cards(
                    r.text,
                    location_fallback=location,
                    title_fallback=keywords.title(),
                    requested_easy="f_al=true" in url.lower(),
                )
                if not parsed:
                    break

                new_in_page = 0
                for job in parsed:
                    if job["id"] not in all_jobs:
                        all_jobs[job["id"]] = job
                        new_in_page += 1

                if new_in_page > 0:
                    print(
                        f"[search] '{keywords}' @ {location} (start={start}): "
                        f"+{new_in_page} jobs (total {len(all_jobs)})",
                        flush=True,
                    )
                    _save_results(all_jobs)

                if len(parsed) < 10:
                    break
            except Exception as exc:
                print(f"[search] query error '{keywords}' @ {location}: {exc.__class__.__name__}", flush=True)
                break

            time.sleep(random.uniform(0.5, 1.1))

    return all_jobs


# LinkedIn geoIds so the new /jobs/search-results/ SPA respects target cities
# instead of collapsing every query to the account's home city.
GEO_IDS = {
    "india": "102713980",
    "bengaluru": "105214831",
    "bangalore": "105214831",
    "hyderabad": "105556991",
    "pune": "114806696",
    "chennai": "106888327",
    "mumbai": "115884833",
    "noida": "104869687",
    "gurugram": "115828290",
}


def extract_jobs(page) -> list[dict]:
    """Extract job cards from new /jobs/search-results/ SPA AND classic /jobs/search/."""
    try:
        raw = page.evaluate(
            """() => {
                const seen = new Set();
                const out = [];
                const isNoise = (s) => !s || /^(selected,|are these results helpful|your feedback helps|verified|promoted|easy apply|viewed|applied|actively reviewing|be an early applicant|saved|\\d+ (?:hour|day|minute|week|month)s? ago|within the past|\\d+ school alumni|\\d+ connection)/i.test(s);
                const addJob = (id, title, company, location, easy) => {
                    if (!id || !/^\\d{8,12}$/.test(id) || seen.has(id)) return;
                    const cleanTitle = (title || '').replace(/^Selected,\\s*/i, '').replace(/\\s*\\(Verified job\\)\\s*/gi, '').trim().split('\\n')[0].slice(0, 140);
                    if (isNoise(cleanTitle)) return;
                    seen.add(id);
                    out.push({
                        id,
                        title: cleanTitle,
                        company: (company || '').trim().split('\\n')[0].slice(0, 100),
                        location: (location || '').trim().split('\\n')[0].slice(0, 100),
                        easy: Boolean(easy),
                        url: `https://www.linkedin.com/jobs/view/${id}/`,
                    });
                };

                // 1. Primary (2026 LinkedIn SDUI SPA): componentkey="job-card-component-ref-<id>"
                for (const el of document.querySelectorAll('[componentkey^="job-card-component-ref-"]')) {
                    const ck = el.getAttribute('componentkey') || '';
                    const id = ck.replace('job-card-component-ref-', '').trim();
                    const lines = (el.innerText || '').split('\\n').map(s => s.trim()).filter(Boolean);
                    // Typical card lines: [aria title, visible title, company, location, meta...]
                    let title = '';
                    let company = '';
                    let location = '';
                    if (lines.length >= 2) {
                        const t0 = lines[0].replace(/^Selected,\\s*/i, '').replace(/\\s*\\(Verified job\\)\\s*/gi, '').trim();
                        const t1 = lines[1].replace(/^Selected,\\s*/i, '').replace(/\\s*\\(Verified job\\)\\s*/gi, '').trim();
                        if (t0 === t1 || t0.includes(t1)) {
                            title = t1;
                            company = lines[2] || '';
                            location = lines[3] || '';
                        } else {
                            title = t0;
                            company = lines[1] || '';
                            location = lines[2] || '';
                        }
                    } else if (lines.length === 1) {
                        title = lines[0];
                    }
                    addJob(id, title, company, location, true);
                }

                // 2. Classic links: /jobs/view/<id> AND ?currentJobId=<id>
                if (out.length < 3) {
                    const links = document.querySelectorAll("a[href*='/jobs/view/'], a[href*='currentJobId=']");
                    for (const a of links) {
                        const href = a.getAttribute('href') || '';
                        const m = href.match(/\\/jobs\\/view\\/(\\d{8,12})/) || href.match(/currentJobId=(\\d{8,12})/);
                        if (!m) continue;
                        const id = m[1];
                        const card = a.closest('li, [role="listitem"], .job-card-container, .base-card, [data-job-id], [data-occludable-job-id]') || a.parentElement?.parentElement || a.parentElement;
                        const lines = ((card ? card.innerText : a.innerText) || '').split('\\n').map(s => s.trim()).filter(s => !isNoise(s));
                        const titleEl = card ? card.querySelector('.job-card-list__title--link, .base-search-card__title, h3, strong') : null;
                        const compEl = card ? card.querySelector('.artdeco-entity-lockup__subtitle, .job-card-container__primary-description, .base-search-card__subtitle, h4') : null;
                        const locEl = card ? card.querySelector('.job-card-container__metadata-wrapper, .job-search-card__location') : null;
                        const title = (titleEl ? titleEl.innerText : '') || (a.innerText || '').trim().split('\\n')[0] || lines[0] || '';
                        const company = (compEl ? compEl.innerText : '') || (lines.length > 1 ? lines[1] : '');
                        const location = (locEl ? locEl.innerText : '') || (lines.length > 2 ? lines[2] : '');
                        addJob(id, title, company, location, true);
                    }
                }

                // 3. Classic data-job-id / data-occludable-job-id cards
                if (out.length < 3) {
                    for (const el of document.querySelectorAll('[data-occludable-job-id], [data-job-id]')) {
                        const id = (el.getAttribute('data-occludable-job-id') || el.getAttribute('data-job-id') || '').trim();
                        const lines = (el.innerText || '').split('\\n').map(s => s.trim()).filter(Boolean);
                        addJob(id, lines[0] || '', lines[1] || '', lines[2] || '', true);
                    }
                }
                return out;
            }"""
        )
        return raw if isinstance(raw, list) else []
    except Exception:
        return []


def _find_chromium_executable() -> str | None:
    """Locate system Chromium binary (essential on Android Termux proot Debian)."""
    env_bin = os.environ.get("CHROMIUM_PATH", "").strip()
    if env_bin and Path(env_bin).is_file():
        return env_bin
    for cand in ("/usr/bin/chromium", "/usr/bin/chromium-browser", "/usr/bin/google-chrome"):
        if Path(cand).is_file():
            return cand
    return None


def _proxy_kwargs() -> dict:
    url = os.environ.get("PROXY_URL", "").strip()
    if not url:
        return {}
    if "://" in url:
        scheme, rest = url.split("://", 1)
    else:
        scheme, rest = "http", url
    pw: dict = {"server": f"{scheme}://{rest}"}
    if "@" in rest:
        auth, _host = rest.split("@", 1)
        if ":" in auth:
            user, pwd = auth.split(":", 1)
            pw["username"] = user
            pw["password"] = pwd
    return {"proxy": pw}


def browser_search(headed: bool = False, max_queries: int = 8,
                   max_target_jobs: int = 80) -> dict[str, dict]:
    """Playwright/Patchright browser search fallback when HTTP yields 0 jobs."""
    from patchright.sync_api import sync_playwright

    all_jobs: dict[str, dict] = {}
    search_list = list(SEARCHES)
    random.shuffle(search_list)
    search_list = search_list[:max_queries]

    # Clean stale Chromium profile locks left by a killed/crashed process
    for lk in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
        p_lk = PROFILE_DIR / lk
        if p_lk.exists() or p_lk.is_symlink():
            try:
                p_lk.unlink()
            except OSError:
                pass
    args = list(BROWSER_ARGS)
    if os.environ.get("TERMUX_PROOT", "") == "1":
        args = [
            a for a in args
            if not a.startswith("--js-flags=--max-old-space-size=")
            and not a.startswith("--disable-features=")
        ]
    launch_kwargs = {
        "user_data_dir": str(PROFILE_DIR),
        "headless": not headed,
        "viewport": {"width": 1280, "height": 800} if not headed else None,
        "args": args,
        **_proxy_kwargs(),
    }
    if headed:
        launch_kwargs.pop("viewport", None)
        launch_kwargs["no_viewport"] = True
    exe = _find_chromium_executable()
    if exe:
        launch_kwargs["executable_path"] = exe

    print(f"[search] authenticated browser search ({len(search_list)} queries)...", flush=True)
    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(**launch_kwargs)
        try:
            try:
                import r2_sync
                cookies = r2_sync.load_cookies()
                if cookies:
                    ctx.add_cookies(cookies)
            except Exception:
                pass
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.set_default_timeout(30_000)

            for keywords, location in search_list:
                if len(all_jobs) >= max_target_jobs:
                    break
                geo_id = GEO_IDS.get(location.lower().strip(), "")
                if geo_id:
                    url = (
                        "https://www.linkedin.com/jobs/search-results/?"
                        f"keywords={quote_plus(keywords)}&geoId={geo_id}"
                        "&f_AL=true&f_E=1%2C2%2C3&f_TPR=r604800&sortBy=DD"
                    )
                else:
                    url = (
                        "https://www.linkedin.com/jobs/search-results/?"
                        f"keywords={quote_plus(keywords)}&location={quote_plus(location)}"
                        "&f_AL=true&f_E=1%2C2%2C3&f_TPR=r604800&sortBy=DD"
                    )
                try:
                    page.goto(url, wait_until="domcontentloaded", timeout=35_000)
                    time.sleep(5.0)
                    # Scroll the actual job-list pane (not only the outer window)
                    for _ in range(5):
                        try:
                            page.evaluate(
                                """() => {
                                    const link = document.querySelector("a[href*='currentJobId='], a[href*='/jobs/view/']");
                                    let n = link ? link.parentElement : null;
                                    while (n && n !== document.body) {
                                        if (n.scrollHeight > n.clientHeight + 80) {
                                            n.scrollTop += 1600;
                                            return true;
                                        }
                                        n = n.parentElement;
                                    }
                                    window.scrollBy(0, 1600);
                                    return false;
                                }"""
                            )
                        except Exception:
                            break
                        time.sleep(0.9)
                    extracted = extract_jobs(page)
                    added = 0
                    for j in extracted:
                        if j["id"] not in all_jobs:
                            # If SDUI HTML fallback had no title, seed with search keyword
                            # (linkedin_apply.py inspects the real title/company on load)
                            if not j.get("title"):
                                j["title"] = keywords.title()
                            if not j.get("location"):
                                j["location"] = location
                            j["easy"] = True  # search URL filtered by f_AL=true
                            all_jobs[j["id"]] = j
                            added += 1
                    if added:
                        print(
                            f"[search] browser '{keywords}' @ {location}: "
                            f"+{added} jobs (total {len(all_jobs)})",
                            flush=True,
                        )
                        _save_results(all_jobs)
                except Exception as exc:
                    print(
                        f"[search] browser query error '{keywords}' @ {location}: "
                        f"{exc.__class__.__name__}",
                        flush=True,
                    )
        finally:
            ctx.close()
    return all_jobs


def main() -> int:
    fresh = "--fresh" in sys.argv
    headed = "--headed" in sys.argv
    force_browser = "--browser" in sys.argv
    force_http = "--http" in sys.argv
    if fresh:
        try:
            if RESULTS_FILE.exists():
                RESULTS_FILE.unlink()
        except OSError:
            pass

    # LinkedIn's guest HTTP endpoint ignores f_AL=true (returns external apply jobs).
    # When we have a logged-in session, prefer authenticated browser search first
    # so queued jobs actually have the Easy Apply button!
    has_session = COOKIE_FILE.exists() or (PROFILE_DIR.is_dir() and any(PROFILE_DIR.iterdir()))
    if not force_http and (force_browser or has_session):
        try:
            jobs = browser_search(headed=headed, max_queries=8, max_target_jobs=80)
            if jobs:
                _save_results(jobs)
                print(f"[done] {len(jobs)} unique Easy Apply jobs (browser) -> {RESULTS_FILE}", flush=True)
                return 0
        except Exception as exc:
            print(f"[search] browser search error: {exc}", flush=True)

    # HTTP Search Fallback (when unauthenticated or browser search returned 0)
    try:
        jobs = http_search(max_target_jobs=160)
        if jobs:
            _save_results(jobs)
            print(f"[done] {len(jobs)} unique jobs (HTTP) -> {RESULTS_FILE}", flush=True)
            return 0
    except Exception as exc:
        print(f"[search] HTTP search error: {exc}", flush=True)

    print("[done] 0 jobs found", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
