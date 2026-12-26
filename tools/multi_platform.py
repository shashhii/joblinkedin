"""Multi-Platform Job Discovery, Fresher Filtering & Tailored Resume Queue.

Covers all 7 platforms from the user's Google Sheet:
  1. Internshala  — Direct HTTP discovery (freshers & internships, #1 callback source)
  2. Cutshort     — Direct JSON (__NEXT_DATA__) discovery (Indian startups, expRange filtered)
  3. Instahyre    — Direct HTTP discovery (product/tech roles)
  4. Hirist       — Tech-focused portal (SPA/browser link tracked cleanly)
  5. Naukri       — Highest recruiter volume in India + optional daily profile refresh
  6. HiringCafe   — Direct-to-ATS listings (Cloudflare-gated; manual link tracked cleanly)
  7. Wellfound    — Early-stage startups (anti-bot-gated; "Recently Active" link tracked cleanly)

Strictly respects anti-bot/Cloudflare boundaries (never bypasses challenges or CAPTCHAs).
Generates strictly fresher-bounded, zero-hallucination tailored PDF resumes grounded
solely in Shashhii.pdf (via tools/resume/resume.py).

Usage:
    python tools/multi_platform.py                     # Scan open platforms + build queue + PDFs
    python tools/multi_platform.py --no-pdf            # Fast discovery only
    python tools/multi_platform.py --limit 15          # Max tailored PDFs per run
    python tools/multi_platform.py --naukri-refresh    # Refresh Naukri profile (requires login)
"""
from __future__ import annotations

import html
import json
import re
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
if str(HERE / "resume") not in sys.path:
    sys.path.insert(0, str(HERE / "resume"))

QUEUE_JSON = HERE / ".multi_platform_queue.json"
QUEUE_MD = HERE / "MULTI_PLATFORM_QUEUE.md"
RESUMES_DIR = HERE / ".multi_platform_resumes"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

MANUAL_PLATFORMS = [
    {
        "platform": "HiringCafe",
        "status": "MANUAL (Cloudflare-gated)",
        "url": "https://hiringcafe.com/",
        "note": "High interview rate (direct-to-ATS). Open in browser; filter India/Remote + Entry Level.",
    },
    {
        "platform": "Wellfound",
        "status": "MANUAL (anti-bot-gated)",
        "url": "https://wellfound.com/role/l/software-engineer/bengaluru",
        "note": "Filter by 'Recently Active' startups; use generated fresher PDFs from tools/.multi_platform_resumes/.",
    },
    {
        "platform": "Hirist",
        "status": "MANUAL (client-rendered SPA)",
        "url": "https://www.hirist.com/k/software-developer-jobs?minexp=0&maxexp=1",
        "note": "Tech-only sister site of Naukri. Link pre-filtered to 0-1 yrs experience.",
    },
    {
        "platform": "Naukri",
        "status": "HYBRID (profile refresh + search)",
        "url": "https://www.naukri.com/software-developer-fresher-jobs-in-bengaluru?experience=0",
        "note": "Highest recruiter search volume in India. Run daily profile refresh for top visibility.",
    },
]

# Keywords matching Shashhii.pdf (fresher CS grad: Python, Java, React, Node, Flutter, Android, AI/ML)
TARGET_KEYWORDS = [
    "software", "developer", "engineer", "sde", "full stack", "fullstack", "full-stack",
    "backend", "back end", "frontend", "front end", "react", "node", "python", "java",
    "django", "fastapi", "flask", "next.js", "typescript", "javascript", "android",
    "flutter", "mobile", "app dev", "ai", "ml", "machine learning", "gen ai", "genai",
    "llm", "data analyst", "data engineer", "web dev", "cloud", "qa", "devops",
]


def _clean(raw: str) -> str:
    txt = html.unescape(re.sub(r"<[^>]+>", " ", raw or ""))
    return re.sub(r"\s+", " ", txt).strip()


def _slug(text: str) -> str:
    return (re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:55]) or "role"


def _is_fresher_role(title: str, exp_min: int | None = None) -> bool:
    import llm_filter
    if exp_min is not None and exp_min > 1:
        return False
    if llm_filter.is_title_disqualified(title):
        return False
    t = (title or "").lower()
    return any(k in t for k in TARGET_KEYWORDS)


def fetch_internshala(max_jobs: int = 30) -> list[dict]:
    """Fetch fresh software/AI/mobile/web internships from Internshala."""
    import requests

    urls = [
        "https://internshala.com/internships/software-development-internship/",
        "https://internshala.com/internships/python-django-internship/",
        "https://internshala.com/internships/mobile-app-development-internship/",
        "https://internshala.com/internships/artificial-intelligence-ai-internship/",
    ]
    seen: set[str] = set()
    jobs: list[dict] = []

    for url in urls:
        if len(jobs) >= max_jobs:
            break
        try:
            r = requests.get(url, headers=HEADERS, timeout=15)
            if r.status_code != 200:
                continue
            # Split around individual internship containers cleanly
            blocks = re.findall(
                r'<div[^>]*class="[^"]*individual_internship[^"]*"[^>]*>(.*?)</div>\s*</div>\s*</div>\s*</div>',
                r.text, re.DOTALL,
            )
            # Fallback: extract directly from detail hrefs
            if not blocks:
                for m in re.finditer(r'href="(/internship/detail/([^"]+))"[^>]*>([^<]*)</a>', r.text):
                    href, slug, inner = m.group(1), m.group(2), _clean(m.group(3))
                    if href in seen:
                        continue
                    seen.add(href)
                    title = inner or slug.split("-at-")[0].replace("-", " ").title()
                    comp = slug.split("-at-")[-1].rstrip("0123456789").replace("-", " ").title() if "-at-" in slug else ""
                    loc = "Remote" if "work-from-home" in slug else "India"
                    if not _is_fresher_role(title):
                        continue
                    jobs.append({
                        "platform": "Internshala",
                        "id": f"internshala:{slug[:60]}",
                        "title": title,
                        "company": comp,
                        "location": loc,
                        "url": f"https://internshala.com{href}",
                        "skills": [],
                        "exp": "0 yrs (Internship)",
                        "jd": f"{title} internship at {comp} ({loc})",
                    })
                    if len(jobs) >= max_jobs:
                        break
            else:
                for b in blocks:
                    mh = re.search(r'href="(/internship/detail/([^"]+))"', b)
                    if not mh:
                        continue
                    href, slug = mh.group(1), mh.group(2)
                    if href in seen:
                        continue
                    seen.add(href)
                    mt = re.search(r'class="[^"]*job-internship-name[^"]*"[^>]*>\s*<a[^>]*>(.*?)</a>', b, re.DOTALL)
                    title = _clean(mt.group(1)) if mt else slug.split("-at-")[0].replace("-", " ").title()
                    mc = re.search(r'class="[^"]*company-name[^"]*"[^>]*>(.*?)</', b, re.DOTALL)
                    comp = _clean(mc.group(1)) if mc else ""
                    loc = "Work From Home" if "work-from-home" in slug else "India"
                    if not _is_fresher_role(title):
                        continue
                    jobs.append({
                        "platform": "Internshala",
                        "id": f"internshala:{slug[:60]}",
                        "title": title,
                        "company": comp,
                        "location": loc,
                        "url": f"https://internshala.com{href}",
                        "skills": [],
                        "exp": "0 yrs (Internship)",
                        "jd": f"{title} internship at {comp} ({loc})",
                    })
                    if len(jobs) >= max_jobs:
                        break
            time.sleep(0.5)
        except Exception as exc:
            print(f"[multi] Internshala error on {url}: {exc.__class__.__name__}", flush=True)
    return jobs


def fetch_cutshort(max_jobs: int = 30) -> list[dict]:
    """Fetch fresher/entry-level jobs from Cutshort __NEXT_DATA__ JSON."""
    import requests

    urls = [
        "https://cutshort.io/jobs/software-engineering-jobs",
        "https://cutshort.io/jobs/python-jobs",
        "https://cutshort.io/jobs/react-jobs",
        "https://cutshort.io/jobs/nodejs-jobs",
        "https://cutshort.io/jobs/java-jobs",
    ]
    seen: set[str] = set()
    jobs: list[dict] = []

    for url in urls:
        if len(jobs) >= max_jobs:
            break
        try:
            r = requests.get(url, headers=HEADERS, timeout=15)
            if r.status_code != 200:
                continue
            m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', r.text, re.DOTALL)
            if not m:
                continue
            data = json.loads(m.group(1))
            page_props = ((data.get("props") or {}).get("pageProps")) or {}
            queries = ((page_props.get("dehydratedState") or {}).get("queries")) or []
            if not queries:
                continue
            q0 = queries[0] if isinstance(queries[0], dict) else {}
            raw_jobs = (
                ((q0.get("state") or {}).get("data") or {})
                .get("data", {}) or {}
            )
            raw_jobs = ((raw_jobs.get("pageData") or {}).get("jobs")) or []
            for j in raw_jobs:
                if not isinstance(j, dict):
                    continue
                jid = str(j.get("_id") or "")
                if not jid or jid in seen:
                    continue
                seen.add(jid)
                title = _clean(j.get("headline") or "")
                exp_range = j.get("expRange") if isinstance(j.get("expRange"), dict) else {}
                exp_min = exp_range.get("min")
                exp_max = exp_range.get("max")
                if not _is_fresher_role(title, exp_min=exp_min if isinstance(exp_min, (int, float)) else None):
                    continue
                skills = [str(s) for s in (j.get("allSkills") or []) if s][:12]
                locs = [str(l) for l in (j.get("locations") or []) if l]
                comp_d = j.get("companyDetails") if isinstance(j.get("companyDetails"), dict) else {}
                comp = _clean(comp_d.get("name") or "")
                pub_url = j.get("publicUrl") or ""
                if not pub_url.startswith("http"):
                    continue
                exp_str = f"{exp_min}-{exp_max} yrs" if exp_min is not None else "Entry"
                jobs.append({
                    "platform": "Cutshort",
                    "id": f"cutshort:{jid}",
                    "title": title,
                    "company": comp,
                    "location": ", ".join(locs[:3]) or "India",
                    "url": pub_url,
                    "skills": skills,
                    "exp": exp_str,
                    "jd": f"{title} at {comp}. Skills: {', '.join(skills)}",
                })
                if len(jobs) >= max_jobs:
                    break
            time.sleep(0.5)
        except Exception as exc:
            print(f"[multi] Cutshort error on {url}: {exc.__class__.__name__}", flush=True)
    return jobs


def fetch_instahyre(max_jobs: int = 25) -> list[dict]:
    """Fetch software engineering job links from Instahyre public listing HTML."""
    import requests

    urls = [
        "https://www.instahyre.com/software-engineering-jobs-in-bangalore/",
        "https://www.instahyre.com/python-jobs-in-bangalore/",
    ]
    seen: set[str] = set()
    jobs: list[dict] = []

    for url in urls:
        if len(jobs) >= max_jobs:
            break
        try:
            r = requests.get(url, headers=HEADERS, timeout=15)
            if r.status_code != 200:
                continue
            for m in re.finditer(
                r'<li>\s*<a href="(https://www\.instahyre\.com/job-(\d+)[^"]+)">(.*?)</a>\s*,?\s*([^<]*)</li>',
                r.text, re.DOTALL,
            ):
                jurl, jid, raw_label, raw_loc = m.group(1), m.group(2), m.group(3), m.group(4)
                if jid in seen:
                    continue
                seen.add(jid)
                label = _clean(raw_label)
                if " - " in label:
                    comp, title = label.split(" - ", 1)
                else:
                    comp, title = "", label
                if not _is_fresher_role(title):
                    continue
                jobs.append({
                    "platform": "Instahyre",
                    "id": f"instahyre:{jid}",
                    "title": title.strip(),
                    "company": comp.strip(),
                    "location": _clean(raw_loc) or "Bengaluru",
                    "url": jurl,
                    "skills": [],
                    "exp": "Check JD",
                    "jd": f"{title.strip()} at {comp.strip()} ({_clean(raw_loc)})",
                })
                if len(jobs) >= max_jobs:
                    break
            time.sleep(0.5)
        except Exception as exc:
            print(f"[multi] Instahyre error on {url}: {exc.__class__.__name__}", flush=True)
    return jobs


def _prune_resumes(max_files: int = 40) -> None:
    if not RESUMES_DIR.is_dir():
        return
    try:
        pdfs = sorted(RESUMES_DIR.glob("*.pdf"), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in pdfs[max_files:]:
            try:
                old.unlink()
            except OSError:
                pass
    except OSError:
        pass


def build_tailored_resume(job: dict) -> tuple[str, list[str], list[str]]:
    """Generate a strictly fresher-bounded PDF grounded ONLY in Shashhii.pdf."""
    import resume as res_mod

    RESUMES_DIR.mkdir(exist_ok=True)
    filename = f"{job['platform'].lower()}-{_slug(job['title'] + ' ' + job['company'])}.pdf"
    out_path = RESUMES_DIR / filename

    jd = f"Role: {job['title']}"
    if job.get("company"):
        jd += f" at {job['company']}"
    if job.get("jd"):
        jd += f"\n\n{job['jd']}"

    kws = res_mod.extract_keywords(jd)
    allowed = res_mod.get_allowed_skills(res_mod.RESUME_DATA["skills"])
    covered, missing = res_mod.compute_skill_coverage(kws, allowed)

    if not out_path.exists() or out_path.stat().st_size < 1000:
        res_mod.generate_resume(res_mod.RESUME_DATA, jd, str(out_path))

    return str(out_path), covered, missing


def score_jobs(jobs: list[dict]) -> list[dict]:
    import llm_filter
    for j in jobs:
        sc = llm_filter.fast_heuristic_score(j["title"], j.get("company", ""), j.get("jd", ""))
        j["match_score"] = sc["score"]
        j["matching_skills"] = sc["matching_skills"]
        j["verdict"] = sc["verdict"]
    # Sort: Internshala & higher match score first for fresher callbacks
    prio = {"Internshala": 5, "Cutshort": 4, "Instahyre": 2}
    jobs.sort(key=lambda j: (-(j["match_score"] + prio.get(j["platform"], 0)), j["platform"]))
    return jobs


def save_queue(jobs: list[dict]) -> None:
    # Load existing IDs to preserve historical queue entries if needed
    payload = {
        "updated": time.strftime("%Y-%m-%d %H:%M:%S"),
        "source_resume": "tools/resume/Shashhii.pdf (CGPA 7.83/10, fresher-bounded)",
        "total_discovered": len(jobs),
        "jobs": jobs,
        "manual_platforms": MANUAL_PLATFORMS,
    }
    QUEUE_JSON.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")

    lines = [
        "# Multi-Platform Job Queue (Fresher-Bounded)",
        "",
        f"Updated: `{payload['updated']}` · Master Resume: `Shashhii.pdf` (no fabricated skills)",
        f"Total matched opportunities: **{len(jobs)}**",
        "",
        "## Live Discovered Jobs (Ready to Apply)",
        "",
        "| Score | Platform | Role | Company | Location | Exp | Tailored Resume | Link |",
        "|------:|----------|------|---------|----------|-----|-----------------|------|",
    ]
    for j in jobs:
        pdf_cell = f"`{Path(j['resume_pdf']).name}`" if j.get("resume_pdf") else "-"
        lines.append(
            f"| {j.get('match_score', 0)} | {j['platform']} | {j['title']} | "
            f"{j.get('company') or '-'} | {j.get('location') or '-'} | {j.get('exp') or '-'} | "
            f"{pdf_cell} | [Apply]({j['url']}) |"
        )

    lines.extend([
        "",
        "## Additional Platforms From Your Sheet",
        "",
        "| Platform | Automation Mode | Pre-filtered Link | Notes |",
        "|----------|-----------------|-------------------|-------|",
    ])
    for mp in MANUAL_PLATFORMS:
        lines.append(
            f"| **{mp['platform']}** | {mp['status']} | [Open]({mp['url']}) | {mp['note']} |"
        )

    QUEUE_MD.write_text("\n".join(lines) + "\n", encoding="utf-8")


def run_naukri_profile_refresh() -> int:
    """Refresh Naukri profile headline (daily touch boosts recruiter search ranking).

    Requires an existing logged-in session in ~/.naukri-mcp/profile.
    """
    from patchright.sync_api import sync_playwright
    import linkedin_apply as la

    profile_dir = Path.home() / ".naukri-mcp" / "profile"
    kwargs = la._browser_launch_kwargs(headless=False)
    kwargs["user_data_dir"] = str(profile_dir)

    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(**kwargs)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto("https://www.naukri.com/mnjuser/profile", wait_until="domcontentloaded", timeout=30_000)
            time.sleep(3)
            if "nlogin" in page.url or "login" in page.url:
                print("[naukri] Not logged in yet. Log in once in the browser window, then re-run.", flush=True)
                time.sleep(45)
                return 1
            edit_btn = page.locator("span.edit.icon, em.edit").first
            if edit_btn.is_visible(timeout=5000):
                edit_btn.click()
                time.sleep(1.5)
                save_btn = page.get_by_role("button", name="Save").first
                if save_btn.is_visible(timeout=5000):
                    save_btn.click()
                    time.sleep(2)
                    print("[naukri] Profile refreshed successfully!", flush=True)
                    return 0
            print("[naukri] Profile page opened; edit button not found (check layout).", flush=True)
            return 1
        finally:
            ctx.close()


def main() -> int:
    if "--naukri-refresh" in sys.argv:
        return run_naukri_profile_refresh()

    no_pdf = "--no-pdf" in sys.argv
    pdf_limit = 15
    if "--limit" in sys.argv:
        idx = sys.argv.index("--limit")
        if idx + 1 < len(sys.argv):
            pdf_limit = int(sys.argv[idx + 1])

    print("[multi] Scanning Internshala, Cutshort, Instahyre...", flush=True)
    internshala = fetch_internshala(max_jobs=25)
    cutshort = fetch_cutshort(max_jobs=25)
    instahyre = fetch_instahyre(max_jobs=20)
    print(
        f"[multi] Found: Internshala={len(internshala)}, Cutshort={len(cutshort)}, "
        f"Instahyre={len(instahyre)}",
        flush=True,
    )

    all_jobs = score_jobs(internshala + cutshort + instahyre)
    # Keep only APPLY verdict (fresher + relevant skills)
    matched = [j for j in all_jobs if j.get("verdict") == "APPLY"]
    print(f"[multi] Fresher-matched APPLY roles: {len(matched)} / {len(all_jobs)}", flush=True)

    if not no_pdf and matched:
        _prune_resumes()
        for j in matched[:pdf_limit]:
            try:
                pdf_path, covered, missing = build_tailored_resume(j)
                j["resume_pdf"] = pdf_path
                j["covered_skills"] = covered
                j["missing_skills"] = missing
            except Exception as exc:
                print(f"[multi] PDF error for {j['title']}: {exc}", flush=True)

    save_queue(matched)
    print(f"[multi] Saved queue -> {QUEUE_JSON} and {QUEUE_MD}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
