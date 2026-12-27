"""24/7 Continuous Watchdog & Self-Healing Engine (Termux, Linux & Desktop).

Wraps the application marathon in a resilient supervisor loop:
  1. Manages wake-locks on Android/Termux (`termux-wake-lock`).
  2. Runs `git_updater` in a background daemon thread so remote hotfixes
     are pulled even while the marathon runs continuously.
  3. Cleans up stale locks and orphaned Chromium processes on crash/restart.
  4. Handles SIGTERM/SIGINT cleanly so phones/containers shut down safely.
  5. Provides `--doctor` (verify setup) and `--status` (live progress).

Usage:
    python tools/termux_engine.py [--target 1000]
    python tools/termux_engine.py --doctor
    python tools/termux_engine.py --status
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

PROJECT_ROOT = HERE.parent
HEALTH_FILE = HERE / ".engine_health.json"
ENGINE_LOG = HERE / ".engine.log"
STATUS_FILE = HERE / ".marathon_status.txt"
APPLIED_FILE = HERE / ".applied_jobs.txt"
DAILY_FILE = HERE / ".daily_count.txt"
MARATHON_LOG = HERE / ".marathon_log.txt"
COOKIES_FILE = HERE / ".session" / "cookies.json"

_shutdown_event = threading.Event()
_active_proc: subprocess.Popen | None = None


def log(msg: str) -> None:
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] [engine] {msg}"
    # Avoid duplicating lines into .engine.log when run_termux.sh --bg redirects stdout to it.
    if sys.stdout.isatty():
        print(line, flush=True)
    else:
        print(line, flush=True)
        return
    try:
        with ENGINE_LOG.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def is_termux() -> bool:
    """Detect if running inside Android Termux (native or proot container)."""
    return (
        "com.termux" in os.environ.get("PREFIX", "")
        or "termux" in os.environ.get("HOME", "")
        or os.environ.get("TERMUX_PROOT", "") == "1"
    )


def acquire_termux_wake_lock() -> None:
    """Keep CPU awake on Android Termux to prevent OS sleep."""
    if shutil.which("termux-wake-lock"):
        try:
            subprocess.run(["termux-wake-lock"], check=False, timeout=10)
            log("Acquired Termux wake-lock (CPU sleep disabled)")
        except Exception as exc:
            log(f"Wake-lock error: {exc}")


def release_termux_wake_lock() -> None:
    """Release wake-lock on exit."""
    if shutil.which("termux-wake-unlock"):
        try:
            subprocess.run(["termux-wake-unlock"], check=False, timeout=10)
        except Exception:
            pass


def cleanup_lingering_browsers() -> None:
    """Kill orphaned headless browser instances to free memory."""
    try:
        if os.name == "nt":
            kill_script = HERE / "_kill_browsers.py"
            if kill_script.exists():
                subprocess.run(
                    [sys.executable, str(kill_script)],
                    timeout=30, capture_output=True,
                )
        else:
            for pattern in ("chrome.*linkedin-mcp", "chromium.*linkedin-mcp"):
                subprocess.run(["pkill", "-f", pattern], capture_output=True, timeout=10)
    except Exception:
        pass


def cleanup_orphan_marathons() -> None:
    """Ensure no orphaned linkedin_marathon.py survives from a previous cycle."""
    if os.name == "nt":
        return
    try:
        subprocess.run(
            ["pkill", "-f", "tools/linkedin_marathon.py"],
            capture_output=True, timeout=10,
        )
    except Exception:
        pass


def _terminate_active_proc(timeout: int = 10) -> None:
    """Terminate the active marathon process AND its entire process group."""
    proc = _active_proc
    if proc is None or proc.poll() is not None:
        return
    try:
        if os.name != "nt":
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        else:
            proc.terminate()
        proc.wait(timeout=timeout)
    except Exception:
        try:
            if os.name != "nt":
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            else:
                proc.kill()
        except Exception:
            pass
    cleanup_orphan_marathons()


def count_applied() -> int:
    if not APPLIED_FILE.exists():
        return 0
    try:
        return len([x for x in APPLIED_FILE.read_text(encoding="utf-8").splitlines() if x.strip()])
    except OSError:
        return 0


def write_health(restarts: int, status: str, last_exit_code: int = 0) -> None:
    """Write heartbeat status for external monitoring."""
    health = {
        "status": status,
        "updated": time.strftime("%Y-%m-%d %H:%M:%S"),
        "restarts": restarts,
        "last_exit_code": last_exit_code,
        "applied_count": count_applied(),
        "environment": "termux" if is_termux() else sys.platform,
        "python": sys.version.split()[0],
    }
    try:
        HEALTH_FILE.write_text(json.dumps(health, indent=2), encoding="utf-8")
    except OSError:
        pass


def _start_git_updater_thread(poll_interval: int = 300) -> None:
    """Poll GitHub for hotfixes in the background without blocking marathon."""
    if os.environ.get("DISABLE_GIT_UPDATER", "").strip() == "1":
        return

    def _worker() -> None:
        try:
            import git_updater
        except Exception as exc:
            log(f"git_updater unavailable: {exc}")
            return
        while not _shutdown_event.is_set():
            try:
                if git_updater.check_and_apply_updates():
                    log("Remote hotfix pulled from GitHub; restarting marathon on next cycle")
                    _terminate_active_proc(timeout=10)
            except Exception as exc:
                log(f"git_updater check error: {exc}")
            _shutdown_event.wait(poll_interval)

    t = threading.Thread(target=_worker, name="git-updater", daemon=True)
    t.start()


BROWSER_LOCK = HERE / ".browser.lock"
MULTI_WANT_LOCK = HERE / ".multi_want_browser"


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _browser_lock_busy() -> bool:
    """Return True if another Chromium job (LinkedIn or multi-platform) holds the lock."""
    if BROWSER_LOCK.exists():
        try:
            pid = int(BROWSER_LOCK.read_text(encoding="utf-8").strip())
            if _pid_alive(pid):
                return True
            BROWSER_LOCK.unlink(missing_ok=True)
        except Exception:
            pass
    if os.name != "nt":
        try:
            r = subprocess.run(
                ["pgrep", "-f", "tools/linkedin_apply.py|tools/linkedin_search.py"],
                capture_output=True, timeout=5,
            )
            if r.returncode == 0:
                return True
        except Exception:
            pass
    return False


def _acquire_browser_lock(max_wait_s: int = 900) -> bool:
    """Wait until no other Chromium instance is active, then claim the lock."""
    deadline = time.time() + max_wait_s
    while not _shutdown_event.is_set() and time.time() < deadline:
        if not _browser_lock_busy():
            try:
                BROWSER_LOCK.write_text(str(os.getpid()), encoding="utf-8")
                return True
            except OSError:
                return False
        _shutdown_event.wait(10)
    return False


def _release_browser_lock() -> None:
    try:
        if BROWSER_LOCK.exists():
            BROWSER_LOCK.unlink(missing_ok=True)
    except OSError:
        pass


def _linkedin_paused() -> bool:
    try:
        if not STATUS_FILE.exists():
            return False
        txt = STATUS_FILE.read_text(encoding="utf-8", errors="replace")
        return "SESSION EXPIRED" in txt or "DAILY LIMIT REACHED" in txt
    except OSError:
        return False


def _start_multi_platform_refresh_thread(interval_s: int = 3600) -> None:
    """Periodically refresh queue + tailored PDFs AND apply on Cutshort/Hirist.

    Serializes browser usage via .browser.lock so a 5.5 GB Android phone NEVER
    runs LinkedIn Chromium and Cutshort/Hirist Chromium at the same time (OOM).
    """
    if os.environ.get("DISABLE_MULTI_REFRESH", "").strip() == "1":
        return

    def _worker() -> None:
        # Let LinkedIn finish its initial search/batch before running multi-platform
        if _shutdown_event.wait(180):
            return
        scan_script = HERE / "multi_platform.py"
        apply_script = HERE / "multi_platform_apply.py"
        while not _shutdown_event.is_set():
            try:
                if scan_script.exists():
                    log("Refreshing multi-platform queue (Internshala/Cutshort/Instahyre)...")
                    subprocess.run(
                        [sys.executable, str(scan_script), "--limit", "10"],
                        cwd=str(PROJECT_ROOT),
                        timeout=300,
                        capture_output=True,
                    )
                if apply_script.exists() and os.environ.get("DISABLE_MULTI_APPLY", "").strip() != "1":
                    # Signal LinkedIn marathon to yield cleanly after its current batch
                    try:
                        MULTI_WANT_LOCK.write_text(str(os.getpid()), encoding="utf-8")
                    except OSError:
                        pass
                    try:
                        for plat in ("cutshort", "hirist"):
                            if _shutdown_event.is_set():
                                break
                            if not _acquire_browser_lock(max_wait_s=900):
                                log(f"Skipping {plat}: browser busy with LinkedIn")
                                continue
                            try:
                                log(f"Running multi-platform auto-apply ({plat}, --max 5)...")
                                proc = subprocess.run(
                                    [sys.executable, str(apply_script), "--apply", plat, "--max", "5"],
                                    cwd=str(PROJECT_ROOT),
                                    timeout=360,
                                    capture_output=True,
                                    text=True,
                                    encoding="utf-8",
                                    errors="replace",
                                )
                                for ln in (proc.stdout or "").splitlines():
                                    if "DONE:" in ln or "finished:" in ln or "expired" in ln.lower() or "synced" in ln.lower():
                                        log(ln)
                            finally:
                                _release_browser_lock()
                    finally:
                        try:
                            MULTI_WANT_LOCK.unlink(missing_ok=True)
                        except OSError:
                            pass
            except Exception as exc:
                log(f"multi-platform cycle error: {exc.__class__.__name__}")
            # Run every 30m while LinkedIn waits on a fresh li_at, else every 1h
            wait_s = 1800 if _linkedin_paused() else interval_s
            log(f"Next multi-platform cycle in {wait_s // 60} min")
            _shutdown_event.wait(wait_s)

    t = threading.Thread(target=_worker, name="multi-refresh", daemon=True)
    t.start()


def _handle_signal(signum, _frame) -> None:
    log(f"Received signal {signum}; shutting down gracefully...")
    _shutdown_event.set()
    _terminate_active_proc(timeout=15)


def find_chromium() -> str | None:
    env_bin = os.environ.get("CHROMIUM_PATH", "").strip()
    if env_bin and Path(env_bin).is_file():
        return env_bin
    for cand in ("/usr/bin/chromium", "/usr/bin/chromium-browser", "/usr/bin/google-chrome"):
        if Path(cand).is_file():
            return cand
    return shutil.which("chromium") or shutil.which("chromium-browser") or shutil.which("google-chrome")


def run_doctor() -> int:
    """Verify every dependency and credential needed for 24/7 operation."""
    import run_local
    run_local.load_env_file(".r2.env")
    run_local.load_env_file(".ai.env")

    print("=== Career-Ops / LinkedIn Marathon Setup Check ===")
    print(f"Python:   {sys.version.split()[0]} ({sys.executable})")
    print(f"Platform: {'Termux' if is_termux() else sys.platform}")

    ok_all = True

    # 1. Required Python modules
    required = ["requests", "reportlab", "boto3", "flask", "patchright"]
    optional = ["google.genai", "openai"]
    for mod in required:
        try:
            __import__(mod)
            print(f"[OK]   package: {mod}")
        except Exception as e:
            print(f"[FAIL] package: {mod} ({e.__class__.__name__})")
            ok_all = False
    for mod in optional:
        try:
            __import__(mod)
            print(f"[OK]   optional: {mod}")
        except Exception:
            print(f"[WARN] optional missing: {mod}")

    # 2. Chromium availability
    sys_chrome = find_chromium()
    if sys_chrome:
        print(f"[OK]   system Chromium: {sys_chrome}")
    else:
        # Check Playwright/Patchright bundled browser
        found_pw = False
        for root in (
            os.environ.get("PLAYWRIGHT_BROWSERS_PATH", ""),
            "/ms-playwright",
            str(Path.home() / ".cache" / "ms-playwright"),
            str(Path.home() / "AppData" / "Local" / "ms-playwright"),
        ):
            if root and Path(root).is_dir():
                if any(p.name.startswith("chromium") for p in Path(root).iterdir()):
                    print(f"[OK]   Patchright Chromium dir: {root}")
                    found_pw = True
                    break
        if not found_pw:
            print("[FAIL] No Chromium found (install chromium via apt on Debian/Termux or run `python -m patchright install chromium`)")
            ok_all = False

    # 3. Resume generator + official Shashhii.pdf
    shashhii_pdf = HERE / "resume" / "Shashhii.pdf"
    bundled_pdf = HERE / "resume" / "cv-pragma-edge-trainee.pdf"
    resume_py = HERE / "resume" / "resume.py"
    print(f"[{'OK' if resume_py.exists() else 'FAIL'}]   resume generator: {resume_py.name}")
    print(f"[{'OK' if shashhii_pdf.exists() else 'WARN'}]   official resume PDF: {shashhii_pdf.name}")
    print(f"[{'OK' if bundled_pdf.exists() else 'WARN'}]   fallback resume PDF: {bundled_pdf.name}")
    if not resume_py.exists():
        ok_all = False

    # 3b. Disk headroom (helpful on Android phones)
    try:
        usage = shutil.disk_usage(str(PROJECT_ROOT))
        free_mb = usage.free // (1024 * 1024)
        tag = "OK" if free_mb >= 500 else "WARN"
        print(f"[{tag}]   free disk space: {free_mb} MB")
    except Exception:
        pass

    # 4. R2 sync
    try:
        import r2_sync
        if r2_sync.configured():
            print("[OK]   R2 configured (tools/.r2.env or env vars)")
        else:
            print("[WARN] R2 not configured — session will stay local only")
    except Exception as exc:
        print(f"[WARN] R2 check failed: {exc}")

    # 5. AI provider
    try:
        import ai_assist
        prov = ai_assist.provider()
        if prov:
            cfg = ai_assist.get_config()
            model = cfg["gemini_model"] if prov == "gemini" else cfg["grok_model"]
            print(f"[OK]   AI provider: {prov} ({model})")
        else:
            print("[WARN] AI key not set — falling back to rule-based answers only")
    except Exception as exc:
        print(f"[WARN] AI check failed: {exc}")

    # 6. LinkedIn session cookies
    if COOKIES_FILE.exists():
        try:
            cookies = json.loads(COOKIES_FILE.read_text(encoding="utf-8"))
            li_at = [c for c in cookies if c.get("name") == "li_at" and c.get("value")]
            if li_at:
                exp = li_at[0].get("expires", -1)
                if exp > 0 and exp < time.time():
                    print("[FAIL] LinkedIn cookie li_at is EXPIRED — run `python tools/import_cookie.py`")
                    ok_all = False
                else:
                    exp_s = time.strftime("%Y-%m-%d", time.localtime(exp)) if exp > 0 else "session"
                    # Live server check so doctor never falsely reports a revoked li_at as [OK]
                    live_status = "unverified"
                    try:
                        import requests
                        r = requests.get(
                            "https://www.linkedin.com/feed/",
                            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0.0.0"},
                            cookies={"li_at": li_at[0]["value"]},
                            timeout=12,
                            allow_redirects=False,
                        )
                        sc = r.headers.get("set-cookie", "").lower()
                        loc = (r.headers.get("location") or "").lower()
                        if "li_at=delete" in sc or ("li_at=" in sc and r.status_code == 302) or "/login" in loc or "authwall" in loc:
                            live_status = "REVOKED"
                        elif r.status_code == 200:
                            live_status = "LIVE"
                        else:
                            live_status = f"HTTP {r.status_code}"
                    except Exception:
                        live_status = "offline"
                    if live_status == "REVOKED":
                        print(f"[FAIL] LinkedIn li_at is REVOKED on server ({len(cookies)} cookies, local exp {exp_s}) — refresh with `python tools/import_cookie.py`")
                        ok_all = False
                    else:
                        print(f"[OK]   LinkedIn cookies: {len(cookies)} loaded (li_at expires {exp_s}, server={live_status})")
            else:
                print("[FAIL] LinkedIn cookies.json missing li_at token")
                ok_all = False
        except Exception as exc:
            print(f"[FAIL] Could not read cookies.json: {exc}")
            ok_all = False
    else:
        print("[WARN] No local tools/.session/cookies.json yet (will pull from R2 on start if configured)")

    # 6b. Multi-platform R2 cookie files
    try:
        import r2_sync
        synced_platforms = [p for p in r2_sync.PLATFORM_SESSIONS if r2_sync.load_platform_cookies(p)]
        if synced_platforms:
            print(f"[OK]   multi-platform cookies: {', '.join(synced_platforms)}")
        else:
            print("[WARN] no extra platform cookies yet (LinkedIn still works standalone)")
    except Exception:
        pass

    # 7. Progress
    print(f"[INFO] Applied so far: {count_applied()}")
    print("=== Result:", "READY ===" if ok_all else "ISSUES FOUND (see [FAIL] lines above) ===")
    return 0 if ok_all else 1


def show_status() -> int:
    print("=== LinkedIn Marathon Status ===")
    if STATUS_FILE.exists():
        print(STATUS_FILE.read_text(encoding="utf-8").strip())
    else:
        print("applied: (no status file yet)")
    mp_applied = HERE / ".multi_platform_applied.txt"
    if mp_applied.exists():
        lines = [x.strip() for x in mp_applied.read_text(encoding="utf-8").splitlines() if x.strip()]
        print(f"multi-platform applied: {len(lines)}")
    if DAILY_FILE.exists():
        print(f"today:   {DAILY_FILE.read_text(encoding='utf-8').strip()}")
    if HEALTH_FILE.exists():
        print(f"health:  {HEALTH_FILE.read_text(encoding='utf-8').strip()}")
    if MARATHON_LOG.exists():
        lines = MARATHON_LOG.read_text(encoding="utf-8", errors="replace").splitlines()
        print("--- Recent marathon log ---")
        for line in lines[-12:]:
            print(line)
    return 0


def run_supervisor(target: int = 1000, extra_args: list[str] | None = None) -> None:
    """Infinite self-healing watchdog loop."""
    global _active_proc
    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    log("==================================================")
    log("24/7 Autonomous Job Application Engine Starting...")
    log(f"Platform: {'Android Termux' if is_termux() else sys.platform}")
    log(f"Target: {target} applications")
    log("==================================================")

    acquire_termux_wake_lock()
    _start_git_updater_thread(poll_interval=300)
    _start_multi_platform_refresh_thread(interval_s=3600)

    def _heartbeat_loop() -> None:
        while not _shutdown_event.is_set():
            write_health(restarts, "running", 0)
            _shutdown_event.wait(60)

    threading.Thread(target=_heartbeat_loop, name="health-heartbeat", daemon=True).start()

    restarts = 0
    consecutive_fast_crashes = 0
    marathon_script = HERE / "run_local.py"

    try:
        while not _shutdown_event.is_set():
            try:
                # 1. Cleanup stale locks, orphaned marathons & orphaned browsers
                cleanup_orphan_marathons()
                for stale_name in (".marathon.lock", ".browser.lock", ".multi_want_browser"):
                    lf = HERE / stale_name
                    if lf.exists():
                        try:
                            lf.unlink()
                        except OSError:
                            pass
                cleanup_lingering_browsers()

                # 2. Update Health Status
                write_health(restarts, "running", 0)

                # 3. Launch Marathon Process (own process group so kill cleans children)
                start_time = time.time()
                log(f"[Cycle {restarts + 1}] Launching marathon process...")

                cmd = [sys.executable, str(marathon_script), "--target", str(target)]
                if extra_args:
                    cmd.extend(extra_args)
                popen_kwargs: dict = {"cwd": str(PROJECT_ROOT)}
                if os.name != "nt":
                    popen_kwargs["start_new_session"] = True
                _active_proc = subprocess.Popen(cmd, **popen_kwargs)
                exit_code = _active_proc.wait()

                duration = time.time() - start_time
                log(f"Marathon process exited with code {exit_code} (ran for {duration:.1f}s)")

                if _shutdown_event.is_set():
                    break

                # Clean exit with target reached -> stop restarting
                if exit_code == 0 and count_applied() >= target:
                    write_health(restarts, "target_reached", 0)
                    log(f"Target {target} reached! Watchdog exiting cleanly.")
                    break

                restarts += 1
                write_health(restarts, "crashed" if exit_code != 0 else "restarting", exit_code)

                if duration < 15:
                    consecutive_fast_crashes += 1
                    cooldown = min(180, 10 * (2 ** (consecutive_fast_crashes - 1)))
                    log(f"Rapid exit detected ({consecutive_fast_crashes} in a row); cooling down {cooldown}s...")
                    _shutdown_event.wait(cooldown)
                else:
                    consecutive_fast_crashes = 0
                    _shutdown_event.wait(5)

            except Exception as exc:
                log(f"Supervisor error: {exc}; self-healing in 10s...")
                _shutdown_event.wait(10)
    finally:
        write_health(restarts, "stopped", 0)
        release_termux_wake_lock()
        log("Watchdog stopped.")


def main() -> int:
    if "--doctor" in sys.argv:
        return run_doctor()
    if "--status" in sys.argv:
        return show_status()

    target_count = int(os.environ.get("TARGET", "1000"))
    extra: list[str] = []
    skip_next = False
    for i, arg in enumerate(sys.argv[1:], start=1):
        if skip_next:
            skip_next = False
            continue
        if arg == "--target" and i + 1 < len(sys.argv):
            target_count = int(sys.argv[i + 1])
            skip_next = True
        elif arg in ("--headed",):
            extra.append(arg)

    run_supervisor(target_count, extra)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
