"""Autonomous LinkedIn application marathon — target: 100 submissions.

Runs unattended in a loop. No browser window, no permission prompts:

  1. COUNT submissions already made (tools/.applied_jobs.txt).
  2. If the job list is missing or older than 1 hour, DELETE it and extract a
     FRESH list from LinkedIn (new job IDs -> no 'job does not exist' errors).
     The tried-jobs list is reset on each refresh so transient failures get
     one retry with the fresh list.
  3. Filter relevant entry-level Easy Apply dev roles, skip applied/tried.
  4. Apply in one headless batched browser session (up to BATCH_SIZE jobs).
  5. Log everything; sleep briefly; repeat until TARGET is reached.

Usage:
    python tools/linkedin_marathon.py [--target 100] [--headed]

Files (inside tools/):
    .applied_jobs.txt      one job id per line, appended on each DONE submit
    .tried_jobs.txt        every attempted job id (reset on hourly refresh)
    .marathon_status.txt   live progress summary
    .marathon_log.txt      full step-by-step log
    .autopilot_results.txt per-job results history
"""

from __future__ import annotations

import os
import random
import signal
import subprocess
import sys
import time
from pathlib import Path

if sys.stdout and hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
if sys.stderr and hasattr(sys.stderr, "reconfigure"):
    try:
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# Optional AI workflow monitor (Gemini/Grok). Degrades gracefully when no
# API key is configured in tools/.ai.env.
try:
    import ai_assist
except Exception:
    ai_assist = None

# Optional R2 session sync (Render has no persistent disk). Degrades
# gracefully when R2 credentials are not configured (local runs).
try:
    import r2_sync
except Exception:
    r2_sync = None

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

# Load local .env files if launched directly (no-op if already set in env).
def _load_env_file(name: str) -> None:
    p = HERE / name
    if not p.exists():
        return
    try:
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k, v = k.strip(), v.strip().strip('"').strip("'")
            if k and k not in os.environ:
                os.environ[k] = v
    except OSError:
        pass

_load_env_file(".r2.env")
_load_env_file(".ai.env")

# Optional LLM job filter (fast heuristic + Gemini fallback).
try:
    import llm_filter
except Exception:
    llm_filter = None

RESULTS_FILE = HERE / ".search_results.txt"
APPLIED_FILE = HERE / ".applied_jobs.txt"
TRIED_FILE = HERE / ".tried_jobs.txt"
PERM_SKIP_FILE = HERE / ".perm_skip_jobs.txt"
MULTI_WANT_LOCK = HERE / ".multi_want_browser"
STATUS_FILE = HERE / ".marathon_status.txt"
MARATHON_LOG = HERE / ".marathon_log.txt"
RESULTS_LOG = HERE / ".autopilot_results.txt"
SEARCH_SCRIPT = HERE / "linkedin_search.py"
APPLY_SCRIPT = HERE / "linkedin_apply.py"
BATCH_URLS_FILE = HERE / ".batch_urls.txt"
BATCH_RESULTS_FILE = HERE / ".batch_results.txt"
LOCK_FILE = HERE / ".marathon.lock"
BROWSER_LOCK = HERE / ".browser.lock"


def _wait_and_acquire_browser_lock(max_wait_s: int = 420) -> bool:
    """Serialize Chromium across LinkedIn + multi-platform so Termux never OOMs.

    Also yields politely when multi-platform sets .multi_want_browser so
    Cutshort/Hirist never starve behind nonstop LinkedIn batches.
    """
    # Wait briefly if multi-platform requested its turn (up to 6 min)
    yield_deadline = time.time() + 360
    while MULTI_WANT_LOCK.exists() and time.time() < yield_deadline:
        time.sleep(5)
    deadline = time.time() + max_wait_s
    while time.time() < deadline:
        busy = False
        if BROWSER_LOCK.exists():
            try:
                pid = int(BROWSER_LOCK.read_text(encoding="utf-8").strip())
                if pid > 0 and pid != os.getpid():
                    os.kill(pid, 0)
                    busy = True
            except (ValueError, OSError):
                busy = False
        if not busy:
            try:
                BROWSER_LOCK.write_text(str(os.getpid()), encoding="utf-8")
                return True
            except OSError:
                return False
        time.sleep(5)
    return False


def _release_browser_lock() -> None:
    try:
        if BROWSER_LOCK.exists():
            if BROWSER_LOCK.read_text(encoding="utf-8").strip() == str(os.getpid()):
                BROWSER_LOCK.unlink(missing_ok=True)
    except OSError:
        pass
# Default resume. Prefer official Shashhii.pdf bundled in tools/resume/.
_SHASHHII_RESUME = HERE / "resume" / "Shashhii.pdf"
_BUNDLED_RESUME = HERE / "resume" / "cv-pragma-edge-trainee.pdf"
_CAREEROPS_RESUME = HERE.parent / "career-ops" / "output" / "cv-pragma-edge-trainee.pdf"
DEFAULT_RESUME = (
    _SHASHHII_RESUME if _SHASHHII_RESUME.exists()
    else (_BUNDLED_RESUME if _BUNDLED_RESUME.exists() else _CAREEROPS_RESUME)
)

TARGET_DEFAULT = int(os.environ.get("TARGET", "1000"))
REFRESH_SECONDS = 1800          # delete + re-extract the job list every 30 mins
EXHAUSTED_COOLDOWN = 120        # pool empty -> wait 2 min before refreshing
BATCH_SIZE = 10                 # 10 jobs per batch for faster throughput
INTER_BATCH_PAUSE = 45          # 45s base pause (+30-90s jitter) to avoid hourly throttle
# Higher safer daily cap for residential phone IP (override via DAILY_CAP env).
DAILY_CAP = int(os.environ.get("DAILY_CAP", "90"))
DAILY_COUNT_FILE = HERE / ".daily_count.txt"
# When LinkedIn bounces us to the authwall, wait this long for a fresh
# session to be restored from R2 before retrying.
SESSION_EXPIRED_COOLDOWN = 1800

# LinkedIn throttles datacenter IPs: when a search comes back with 0 jobs the
# IP is rate-limited, and retrying every 15 min only EXTENDS the throttle.
# Back off exponentially (2h -> 4h -> 8h -> 12h cap) so the IP can cool down.
# The counter resets as soon as a search finds jobs again.
THROTTLE_BACKOFF_FILE = HERE / ".throttle_backoff.txt"
THROTTLE_BACKOFF_MIN = 2 * 3600     # first backoff: 2 hours
THROTTLE_BACKOFF_MAX = 12 * 3600    # cap: 12 hours

# Dev-specific role keywords (same curated set as the autopilot).
RELEVANT_KEYWORDS = [
    "software engineer", "software developer", "software development",
    "sde", "full stack", "fullstack", "full-stack",
    "python developer", "python/django", "java developer", "java full stack",
    "java software", "backend developer", "back end developer", "backend engineer",
    "front end developer", "frontend developer", "front-end developer",
    "front end engineer", "frontend engineer", "front-end engineer",
    "react developer", "react js", "reactjs", "react.js", "node.js", "nodejs",
    "java - fullstack", "fullstack developer", "full-stack developer",
    "android developer", "mobile developer", "mobile application",
    "flutter developer", "ios developer",
    "ai engineer", "ai software", "ai/ml", "ai-ml", "machine learning",
    "ml engineer", "ml intern", "genai", "gen ai", "llm",
    "data scientist", "data analyst", "data engineer",
    "application engineer", "application developer", "web developer",
    "django", "fastapi", "javascript developer", "typescript",
    "graduate trainee", "graduate software", "software intern",
    "developer intern", "engineering intern", "sde intern",
    "dotnet developer", ".net developer", "associate software",
    "junior software", "qa engineer", "devops", "golang", "node-js",
]

EXCLUDE_KEYWORDS = [
    "copywriter", "video editor", "social media", "marketing",
    "human resources", "hr intern", "recruiter", "talent",
    "trainer", "labeling", "quality analyst", "performance analyst",
    "hr data", "marketo", "defi quant", "sounding rockets", "ham radio",
    "sr. associate", "sr.", "senior", "lead ", " lead", "staff ", "principal",
    "manager", "director", "architect", "sde-2", "sde 2", "sde ii",
    "sde-3", "sde 3", "sde iii", "engineer-2", "engineer 2", "engineer ii",
    "engineer iii", "4+yrs", "5+ years", "3+ years", "4+ years", "7-10 years",
    "5-8 years", "4-6 years", "3-5 years",
    "content writer", "graphic design", "ui/ux design", "business analyst",
    "sales", "operations", "customer support", "bali",
]

PREFERRED_LOCATIONS = ["mysore", "bengaluru", "bangalore", "remote", "work from home"]


def is_allowed_location(location: str) -> bool:
    """Strictly allow ONLY Mysore, Bengaluru/Bangalore, or Remote roles."""
    loc = (location or "").lower()
    return any(k in loc for k in ("mysore", "mysuru", "bengaluru", "bangalore", "remote", "work from home"))


def log(msg: str) -> None:
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(f"[marathon] {msg}", flush=True)
    try:
        with MARATHON_LOG.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def write_status(applied: int, target: int, note: str) -> None:
    try:
        STATUS_FILE.write_text(
            f"applied: {applied}/{target}\n"
            f"updated: {time.strftime('%Y-%m-%d %H:%M:%S')}\n"
            f"note: {note}\n",
            encoding="utf-8",
        )
    except OSError:
        pass


def count_applied() -> int:
    if not APPLIED_FILE.exists():
        return 0
    return len([x for x in APPLIED_FILE.read_text(encoding="utf-8").split() if x])


def _today() -> str:
    return time.strftime("%Y-%m-%d")


def daily_submitted() -> int:
    """Applications submitted on the current local day (0 if none/other day)."""
    try:
        parts = DAILY_COUNT_FILE.read_text(encoding="utf-8").split()
        if parts and parts[0] == _today():
            return int(parts[1])
    except (OSError, ValueError, IndexError):
        pass
    return 0


def bump_daily(n: int = 1) -> None:
    """Record n more applications submitted today (resets on a new day)."""
    day = _today()
    cur = 0
    try:
        parts = DAILY_COUNT_FILE.read_text(encoding="utf-8").split()
        if parts and parts[0] == day:
            cur = int(parts[1])
    except (OSError, ValueError, IndexError):
        pass
    try:
        DAILY_COUNT_FILE.write_text(f"{day} {cur + n}", encoding="utf-8")
    except OSError:
        pass


def wait_until_next_day() -> None:
    """Sleep until ~00:05 the next local day (used after hitting the cap)."""
    now = time.localtime()
    next_day = time.mktime((now.tm_year, now.tm_mon, now.tm_mday + 1,
                            0, 5, 0, 0, 0, -1))
    secs = max(60, int(next_day - time.time()))
    log(f"daily cap {DAILY_CAP} reached; resting {secs // 3600}h until next day")
    time.sleep(secs)


def r2_restore() -> None:
    """Pull the latest LinkedIn session from R2 (no-op without credentials)."""
    if r2_sync is None:
        return
    try:
        if r2_sync.restore_session():
            log("R2: restored LinkedIn session from cloud")
    except Exception as exc:
        log(f"R2 restore error: {exc.__class__.__name__}")


def r2_upload() -> None:
    """Push the current LinkedIn session to R2 (no-op without credentials)."""
    if r2_sync is None:
        return
    try:
        if r2_sync.upload_session():
            log("R2: uploaded LinkedIn session to cloud")
    except Exception as exc:
        log(f"R2 upload error: {exc.__class__.__name__}")


def load_ids(path: Path) -> set[str]:
    if path.exists():
        return {x for x in path.read_text(encoding="utf-8").split() if x}
    return set()


def mark_id(path: Path, job_id: str) -> None:
    with path.open("a", encoding="utf-8") as f:
        f.write(job_id + "\n")


def _pid_alive(pid: int) -> bool:
    """Return True if a process with this PID is currently running."""
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            out = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                capture_output=True, text=True, timeout=10,
            ).stdout
            return str(pid) in out
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return False


def _try_create_lock() -> bool:
    """Atomically create the lock file. Returns True if we got it."""
    try:
        fd = os.open(str(LOCK_FILE), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
        return True
    except FileExistsError:
        return False
    except OSError:
        return False


def acquire_lock() -> bool:
    """Single-instance guard. Returns False if another live marathon holds the lock.

    Two marathon instances launching Chromium on the same profile corrupt the
    session (Easy Apply modal stops rendering), so only one may run at a time.
    Uses an atomic O_CREAT|O_EXCL create so two starters cannot both win.
    """
    if _try_create_lock():
        return True
    # Lock exists: check whether the holder is still alive.
    try:
        pid = int(LOCK_FILE.read_text(encoding="utf-8").strip() or "0")
    except (ValueError, OSError):
        pid = 0
    if pid and _pid_alive(pid):
        log(f"another marathon is already running (pid {pid}); exiting to avoid "
            "double-launching the browser on the same profile")
        return False
    # Stale lock from a dead process: remove and retry the atomic create once.
    try:
        LOCK_FILE.unlink()
    except OSError:
        return False
    return _try_create_lock()


def release_lock() -> None:
    try:
        if LOCK_FILE.exists() and LOCK_FILE.read_text(encoding="utf-8").strip() == str(os.getpid()):
            LOCK_FILE.unlink()
    except OSError:
        pass


def results_age_seconds() -> float:
    if not RESULTS_FILE.exists():
        return float("inf")
    return time.time() - RESULTS_FILE.stat().st_mtime


def is_relevant(title: str) -> bool:
    t = title.lower()
    if any(k in t for k in EXCLUDE_KEYWORDS):
        return False
    if llm_filter is not None and llm_filter.is_title_disqualified(title):
        return False
    return any(k in t for k in RELEVANT_KEYWORDS)


def location_score(location: str) -> int:
    loc = location.lower()
    for i, pref in enumerate(PREFERRED_LOCATIONS):
        if pref in loc:
            return 100 - i * 10
    return 0


def parse_candidates(applied: set[str], tried: set[str]) -> list[dict]:
    candidates = []
    if not RESULTS_FILE.exists():
        return candidates
    for line in RESULTS_FILE.read_text(encoding="utf-8").splitlines():
        parts = [p.strip() for p in line.split("|")]
        if len(parts) < 6:
            continue
        # Titles may contain '|', so parse fixed fields from both ends.
        job_id = parts[0]
        url = parts[-1]
        easy = parts[-2]
        location = parts[-3]
        company = parts[-4]
        title = " | ".join(parts[1:-4])
        if easy != "EASY":
            continue
        if job_id in applied or job_id in tried:
            continue
        if not is_allowed_location(location):
            continue
        if not is_relevant(title):
            continue
        candidates.append({
            "id": job_id, "title": title, "company": company,
            "location": location, "url": url,
            "score": location_score(location),
        })
    candidates.sort(key=lambda c: -c["score"])
    return candidates


def do_refresh(headed: bool, reason: str) -> bool:
    """Delete the old job list + tried list, extract a fresh one (new IDs)."""
    log(f"refresh ({reason}): deleting old job list, extracting fresh jobs...")
    try:
        if TRIED_FILE.exists():
            TRIED_FILE.unlink()  # reset retries with the fresh list
    except OSError:
        pass
    return fresh_search(headed)


def _kill_process_tree(proc) -> None:
    """Kill a process and ALL its children (cross-platform).

    On Windows, ``proc.kill()`` only kills the direct child, leaving
    orphaned Chromium processes that keep the stdout/stderr pipes open —
    which makes ``communicate()`` block forever. ``taskkill /F /T`` kills
    the whole tree. On POSIX we use ``os.killpg`` (needs start_new_session).
    """
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                           capture_output=True, timeout=20)
        else:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def fresh_search(headed: bool) -> bool:
    """Delete the old list and extract a fresh one (new job IDs)."""
    log("extracting fresh jobs from LinkedIn...")
    cmd = [sys.executable, str(SEARCH_SCRIPT), "--fresh"]
    if headed:
        cmd.append("--headed")
    timed_out = False
    try:
        # start_new_session=True puts the search in its own process group so
        # we can kill the WHOLE tree (Python + Chromium) on timeout. Without
        # this, a timed-out search leaves orphaned Chromium running, which
        # leaks memory and OOM-kills the Render service (512MB limit).
        proc = subprocess.Popen(
            cmd, cwd=str(HERE.parent),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
            start_new_session=True,
        )
        try:
            proc.communicate(timeout=1800)
        except subprocess.TimeoutExpired:
            _kill_process_tree(proc)
            try:
                proc.kill()
            except Exception:
                pass
            try:
                proc.communicate(timeout=10)
            except Exception:
                try:
                    if proc.stdout:
                        proc.stdout.close()
                    if proc.stderr:
                        proc.stderr.close()
                except Exception:
                    pass
            log("search timed out (killed process tree)")
            timed_out = True
    except Exception as exc:
        log(f"search failed: {exc}")
        return False
    # Count jobs even on timeout: the search saves results incrementally
    # after each page, so a partial/throttled search still yields usable jobs.
    n = 0
    if RESULTS_FILE.exists():
        n = len([x for x in RESULTS_FILE.read_text(encoding="utf-8").splitlines() if x])
    if timed_out:
        log(f"search timed out but {n} jobs were saved incrementally")
    else:
        log(f"fresh search done: {n} jobs in list")
    return n > 0


def throttle_backoff() -> None:
    """Sleep an exponentially growing backoff after a 0-job (throttled) search.

    LinkedIn rate-limits datacenter IPs; hammering it every 15 min only
    extends the throttle. Back off 2h -> 4h -> 8h -> 12h (cap) until a
    search finds jobs again.
    """
    streak = 0
    try:
        if THROTTLE_BACKOFF_FILE.exists():
            streak = int(THROTTLE_BACKOFF_FILE.read_text(encoding="utf-8").strip() or 0)
    except (OSError, ValueError):
        streak = 0
    streak += 1
    secs = min(THROTTLE_BACKOFF_MIN * (2 ** (streak - 1)), THROTTLE_BACKOFF_MAX)
    try:
        THROTTLE_BACKOFF_FILE.write_text(str(streak), encoding="utf-8")
    except OSError:
        pass
    log(f"LinkedIn appears to be throttling this IP (0 jobs); "
        f"backing off {secs // 3600}h {secs % 3600 // 60}min (streak {streak})")
    time.sleep(secs)


def throttle_backoff_reset() -> None:
    """Clear the throttle streak once a search finds jobs again."""
    try:
        if THROTTLE_BACKOFF_FILE.exists():
            THROTTLE_BACKOFF_FILE.unlink()
    except OSError:
        pass


def run_batch(job_urls: list[str], resume: Path, headed: bool) -> dict[str, str]:
    """One headless browser session applies to all jobs in the batch."""
    BATCH_URLS_FILE.write_text("\n".join(job_urls), encoding="utf-8")
    try:
        if BATCH_RESULTS_FILE.exists():
            BATCH_RESULTS_FILE.unlink()
    except OSError:
        pass
    # Clean stale Chromium profile locks left by a killed/crashed process
    prof = Path.home() / ".linkedin-mcp" / "profile"
    for lk in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
        p_lk = prof / lk
        if p_lk.exists() or p_lk.is_symlink():
            try:
                p_lk.unlink()
            except OSError:
                pass
    cmd = [sys.executable, str(APPLY_SCRIPT), "--batch", str(BATCH_URLS_FILE),
           str(resume), "--submit", "--autonomous"]
    if headed:
        cmd.append("--headed")
    try:
        child_env = os.environ.copy()
        child_env["PYTHONUNBUFFERED"] = "1"
        proc = subprocess.Popen(cmd, cwd=str(HERE.parent),
                                env=child_env,
                                stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT,
                                text=True, encoding="utf-8", errors="replace")
        try:
            out, _ = proc.communicate(timeout=300 + 300 * len(job_urls))
        except subprocess.TimeoutExpired:
            # Kill the WHOLE tree (Python + Chromium + node).
            _kill_process_tree(proc)
            # Also kill the direct child in case taskkill missed it
            # (e.g. the Python apply process is stuck in evaluate() talking
            # to a dead browser — it won't exit on its own).
            try:
                proc.kill()
            except Exception:
                pass
            try:
                out, _ = proc.communicate(timeout=10)
            except Exception:
                # If communicate still hangs, close pipes manually
                out = ""
                try:
                    if proc.stdout:
                        proc.stdout.close()
                except Exception:
                    pass
            log("batch timed out (killed process tree)")
        if out:
            lines = out.splitlines()
            for line in lines:
                if line.startswith("[batch]"):
                    log(line)
            # Never swallow crashes silently: log the tail if exit code != 0 or no results
            if proc.returncode not in (0, None) or not BATCH_RESULTS_FILE.exists():
                log(f"batch exited rc={proc.returncode} (no results? {not BATCH_RESULTS_FILE.exists()}) — tail:")
                for tail_line in lines[-12:]:
                    log(f"  | {tail_line[:160]}")
    except Exception as exc:
        log(f"batch failed: {exc}")
    results: dict[str, str] = {}
    if BATCH_RESULTS_FILE.exists():
        for line in BATCH_RESULTS_FILE.read_text(encoding="utf-8").splitlines():
            if " | " in line:
                # Split from the LEFT: URLs never contain ' | ', statuses may.
                url, st = line.split(" | ", 1)
                results[url.strip()] = st.strip()
    return results


def ai_monitor_report(target: int = 1000) -> None:
    """Ask the AI to analyze the pipeline health and log its report."""
    if ai_assist is None or not ai_assist.ai_available():
        return
    try:
        status_text = STATUS_FILE.read_text(encoding="utf-8") if STATUS_FILE.exists() else ""
        log_tail = MARATHON_LOG.read_text(encoding="utf-8")[-3000:] if MARATHON_LOG.exists() else ""
        results_tail = ""
        if RESULTS_LOG.exists():
            results_tail = RESULTS_LOG.read_text(encoding="utf-8")[-2000:]
        report = ai_assist.monitor_workflow(status_text, log_tail, results_tail, target=target)
        if report:
            log("AI MONITOR REPORT:\n" + report)
    except Exception as exc:
        log(f"ai monitor error: {exc.__class__.__name__}")


def linkedin_session_alive() -> bool:
    """Fast 1-request pre-flight check so marathon never wastes batches on a revoked li_at."""
    cookie_file = HERE / ".session" / "cookies.json"
    if not cookie_file.exists():
        return False
    try:
        import json as _json
        import requests
        cookies = _json.loads(cookie_file.read_text(encoding="utf-8"))
        li_at = [c.get("value") for c in cookies if c.get("name") == "li_at" and c.get("value")]
        if not li_at:
            return False
        r = requests.get(
            "https://www.linkedin.com/feed/",
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0.0.0"},
            cookies={"li_at": li_at[0]},
            timeout=12,
            allow_redirects=False,
        )
        sc = r.headers.get("set-cookie", "").lower()
        loc = (r.headers.get("location") or "").lower()
        if "li_at=delete" in sc or ("li_at=" in sc and r.status_code == 302) or "/login" in loc or "authwall" in loc:
            return False
        return r.status_code == 200
    except Exception:
        # Network glitch -> don't falsely treat as revoked
        return True


def main() -> int:
    target = TARGET_DEFAULT
    if "--target" in sys.argv:
        idx = sys.argv.index("--target")
        if idx + 1 < len(sys.argv):
            target = int(sys.argv[idx + 1])
    headed = "--headed" in sys.argv

    if not acquire_lock():
        return 1

    log(f"=== marathon start: target {target} applications (already applied: {count_applied()}) ===")

    # Render has no persistent disk: restore the LinkedIn session from R2 so
    # a fresh container can pick up where the last one left off.
    r2_restore()
    just_restored = True

    try:
        while True:
            applied_count = count_applied()
            if applied_count >= target:
                log(f"TARGET REACHED: {applied_count}/{target} applications submitted")
                write_status(applied_count, target, "target reached")
                break

            # Pre-flight session check: if li_at is revoked on LinkedIn's servers,
            # don't burn searches or batches — wait cleanly for a fresh R2 session.
            if not linkedin_session_alive():
                if not just_restored:
                    r2_restore()
                just_restored = False
                if not linkedin_session_alive():
                    write_status(applied_count, target,
                                 "SESSION EXPIRED - upload fresh li_at to R2 (import_cookie.py)")
                    log(f"SESSION EXPIRED (pre-flight check): li_at revoked; "
                        f"re-checking R2 in {SESSION_EXPIRED_COOLDOWN // 60} min")
                    time.sleep(SESSION_EXPIRED_COOLDOWN)
                    continue
            just_restored = False

            # Perform initial search if results file does not exist, or hourly refresh if outdated.
            if not RESULTS_FILE.exists() or results_age_seconds() >= REFRESH_SECONDS:
                write_status(applied_count, target, "LIVE - searching fresh LinkedIn jobs...")
                _wait_and_acquire_browser_lock()
                try:
                    do_refresh(headed, "initial search" if not RESULTS_FILE.exists() else "hourly")
                finally:
                    _release_browser_lock()

            applied = load_ids(APPLIED_FILE)
            tried = load_ids(TRIED_FILE) | load_ids(PERM_SKIP_FILE)
            candidates = parse_candidates(applied, tried)
            log(f"{len(candidates)} fresh candidates (applied so far: {len(applied)}/{target})")
            if candidates:
                # The search found usable jobs -> the IP is no longer
                # throttled; clear the backoff streak.
                throttle_backoff_reset()

            if not candidates:
                # Pool exhausted. If the job list is missing/empty, the search
                # found 0 jobs -> LinkedIn is throttling this IP. Back off for
                # hours (exponential) instead of hammering every 15 min, which
                # only extends the throttle.
                list_empty = not RESULTS_FILE.exists() or not any(
                    x.strip() for x in RESULTS_FILE.read_text(encoding="utf-8").splitlines()
                )
                if list_empty:
                    write_status(len(applied), target,
                                 "LinkedIn throttling this IP; long backoff active")
                    throttle_backoff()
                    if count_applied() >= target:
                        continue
                    do_refresh(headed, "throttle backoff")
                    continue
                # List exists but every job is applied/tried: brief cooldown,
                # then early refresh with a brand-new job list.
                cd_label = (f"{EXHAUSTED_COOLDOWN // 60} min"
                            if EXHAUSTED_COOLDOWN >= 60 else f"{EXHAUSTED_COOLDOWN}s")
                write_status(len(applied), target,
                             f"pool exhausted; early refresh after {cd_label} cooldown")
                log(f"pool exhausted; cooling down {cd_label} before early refresh")
                time.sleep(EXHAUSTED_COOLDOWN)
                if count_applied() >= target:
                    continue
                do_refresh(headed, "pool exhausted")
                continue

            # Daily application cap (account safety): rest until next day.
            if daily_submitted() >= DAILY_CAP:
                write_status(len(applied), target,
                             f"daily cap {DAILY_CAP} reached; resting until next day")
                wait_until_next_day()
                continue

            batch = candidates[:BATCH_SIZE]
            for c in batch:
                log(f"  queued: {c['title']} @ {c['company']} ({c['location']})")
            write_status(len(applied), target, f"applying to batch of {len(batch)}")
            _wait_and_acquire_browser_lock()
            try:
                statuses = run_batch([c["url"] for c in batch], DEFAULT_RESUME, headed)
            finally:
                _release_browser_lock()

            # Session expired: LinkedIn bounced us to the authwall. Stop
            # applying, try to pull a fresh session from R2, then wait.
            if any(st == "FAILED:session-expired" for st in statuses.values()):
                write_status(count_applied(), target,
                             "SESSION EXPIRED - waiting for fresh session from R2")
                log(f"SESSION EXPIRED: authwall detected; pausing "
                    f"{SESSION_EXPIRED_COOLDOWN // 60} min for a fresh session")
                r2_restore()
                time.sleep(SESSION_EXPIRED_COOLDOWN)
                continue

            # LinkedIn's own server-side daily Easy Apply cap hit: rest 2h
            # (handles both midnight resets and rolling 24h windows) while
            # Cutshort & Hirist keep running normally.
            if any(st == "RATE_LIMITED:daily-easy-apply-limit" for st in statuses.values()):
                total = count_applied()
                write_status(total, target, "DAILY LIMIT REACHED (LinkedIn) - auto-retries in 2h")
                log("LinkedIn daily Easy Apply limit popup detected -> resting 2h before retrying")
                time.sleep(2 * 3600)
                continue

            # Soft-throttle detected (4 consecutive modal-did-not-render): cool down
            # 15 min so LinkedIn resets while Cutshort/Hirist get a clean turn!
            rate_limited = any(st == "RATE_LIMITED:modal-throttle" for st in statuses.values())

            submitted_now = 0
            history = [f"\n=== marathon {time.strftime('%Y-%m-%d %H:%M:%S')} ==="]
            for c in batch:
                st = statuses.get(c["url"], "UNKNOWN")
                if st == "UNKNOWN":
                    continue  # don't burn unattempted jobs when batch stopped early
                mark_id(TRIED_FILE, c["id"])
                if st.startswith("FAILED:stuck-on-"):
                    # Don't re-hammer jobs that already failed required form validation
                    mark_id(PERM_SKIP_FILE, c["id"])
                if st.startswith("DONE"):
                    was_new = c["id"] not in applied
                    mark_id(APPLIED_FILE, c["id"])
                    if was_new:
                        submitted_now += 1
                log(f"  {c['title']} @ {c['company']} -> {st}")
                history.append(
                    f"{c['id']} | {c['title']} | {c['company']} | {c['location']} | {st}"
                )
            try:
                with RESULTS_LOG.open("a", encoding="utf-8") as f:
                    f.write("\n".join(history) + "\n")
            except OSError:
                pass

            total = count_applied()
            log(f"batch done: +{submitted_now} submitted (total {total}/{target})")
            write_status(total, target, "between batches")
            if submitted_now:
                bump_daily(submitted_now)
            # Persist the session to R2 so the next Render boot can resume.
            r2_upload()
            ai_monitor_report(target)
            if total >= target:
                log(f"TARGET REACHED: {total}/{target} applications submitted")
                break
            if rate_limited:
                write_status(total, target, "cooling down 15 min (LinkedIn modal throttle)")
                log("LinkedIn soft-throttle detected -> cooling down 15 min so account recovers cleanly")
                time.sleep(900)
                continue

            # Polite pause with jitter before the next batch (lets Cutshort/Hirist run if waiting
            # and keeps LinkedIn pace smooth enough to finish all 90/day without throttling).
            pause = INTER_BATCH_PAUSE + random.uniform(30, 90)
            time.sleep(pause)
    except KeyboardInterrupt:
        log(f"marathon stopped by user at {count_applied()}/{target}")
        write_status(count_applied(), target, "stopped by user")
        return 1
    finally:
        release_lock()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
