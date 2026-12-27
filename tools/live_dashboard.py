"""Realtime terminal dashboard for JobLinkedIn 24/7 Automation.

Shows live application counts (LinkedIn + Multi-Platform), session status,
recent confirmed submissions, and live activity log — refreshes every 3s.
Press CTRL+C to exit the viewer (the background engine keeps running 24/7).

Usage:
    python tools/live_dashboard.py            # Live auto-refreshing view
    python tools/live_dashboard.py --once     # Print one clean snapshot & exit
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
APPLIED_FILE = HERE / ".applied_jobs.txt"
MP_APPLIED_FILE = HERE / ".multi_platform_applied.txt"
DAILY_FILE = HERE / ".daily_count.txt"
STATUS_FILE = HERE / ".marathon_status.txt"
HEALTH_FILE = HERE / ".engine_health.json"
PID_FILE = HERE / ".engine.pid"
MARATHON_LOG = HERE / ".marathon_log.txt"
APPLY_LOG = HERE / ".apply_log.txt"
MULTI_LOG = HERE / ".multi_platform_log.txt"
AUTOPILOT_RESULTS = HERE / ".autopilot_results.txt"
ENGINE_LOG = HERE / ".engine.log"

_TS_RE = re.compile(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\]")


def _dims() -> tuple[int, int]:
    try:
        sz = shutil.get_terminal_size((48, 24))
        return max(44, min(sz.columns, 76)), sz.lines
    except OSError:
        return 48, 24


def _read_lines(path: Path) -> list[str]:
    if not path.exists():
        return []
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []


def _count_nonempty(path: Path) -> int:
    return len([x for x in _read_lines(path) if x.strip()])


def _mp_breakdown() -> dict[str, int]:
    counts: dict[str, int] = {}
    for line in _read_lines(MP_APPLIED_FILE):
        line = line.strip()
        if not line:
            continue
        plat = line.split(":", 1)[0].strip().title()
        counts[plat] = counts.get(plat, 0) + 1
    return counts


def _engine_running() -> tuple[bool, str]:
    if PID_FILE.exists():
        pid_s = "".join(_read_lines(PID_FILE)).strip()
        if pid_s.isdigit():
            pid = int(pid_s)
            try:
                os.kill(pid, 0)
                return True, f"PID {pid}"
            except OSError:
                pass
    try:
        if HEALTH_FILE.exists() and (time.time() - HEALTH_FILE.stat().st_mtime) < 900:
            h = json.loads(HEALTH_FILE.read_text(encoding="utf-8"))
            if h.get("status") == "running":
                return True, "active"
    except Exception:
        pass
    return False, ""


def _status_note() -> tuple[str, str]:
    note, updated = "-", "-"
    for line in _read_lines(STATUS_FILE):
        if line.startswith("note:"):
            note = line.split(":", 1)[1].strip()
        elif line.startswith("updated:"):
            updated = line.split(":", 1)[1].strip()
    return note, updated


def _today_count() -> str:
    txt = " ".join(_read_lines(DAILY_FILE)).strip()
    parts = txt.split()
    if len(parts) >= 2 and parts[0] == time.strftime("%Y-%m-%d"):
        return parts[1]
    return "0"


def _recent_submissions(limit: int = 6, max_len: int = 44) -> list[str]:
    items: list[tuple[str, str]] = []
    current_ts = ""
    for line in _read_lines(AUTOPILOT_RESULTS):
        if line.startswith("===") and "20" in line:
            m = re.search(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", line)
            if m:
                current_ts = m.group(1)
        elif "DONE:submitted" in line and "|" in line:
            parts = [p.strip() for p in line.split("|")]
            if len(parts) >= 3:
                items.append((current_ts or "0000", f"[LI] {parts[1]} @ {parts[2]}"))

    for line in _read_lines(MULTI_LOG):
        if "DONE:submitted" not in line:
            continue
        m = _TS_RE.match(line.strip())
        ts = m.group(1) if m else "0000"
        msg = line.split("DONE:submitted ->", 1)[-1].strip() if "DONE:submitted ->" in line else line.strip()[-48:]
        plat = "MP"
        for name, tag in (
            ("Cutshort", "CS"),
            ("Hirist", "HI"),
            ("Internshala", "IN"),
            ("Naukri", "NK"),
            ("Instahyre", "IH"),
        ):
            if f"{name} DONE:submitted" in line:
                plat = tag
                break
        items.append((ts, f"[{plat}] {msg}"))

    items.sort(key=lambda x: x[0])
    out: list[str] = []
    for ts, text in items[-limit:]:
        hhmm = ts[11:16] if len(ts) >= 16 and ts != "0000" else "--:--"
        row = f"{hhmm} {text}"
        out.append(row[:max_len])
    return out


def _latest_activity(limit: int = 5, max_len: int = 44) -> list[str]:
    candidates: list[tuple[str, float, str]] = []
    for label, path in (
        ("LI", APPLY_LOG),
        ("MR", MARATHON_LOG),
        ("MP", MULTI_LOG),
        ("EN", ENGINE_LOG),
    ):
        if not path.exists():
            continue
        try:
            mt = path.stat().st_mtime
        except OSError:
            mt = 0.0
        lines = [l.strip() for l in _read_lines(path) if l.strip()]
        for idx, ln in enumerate(lines[-4:]):
            m = _TS_RE.match(ln)
            ts = m.group(1) if m else ""
            short = re.sub(r"^\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\]\s*", "", ln)
            short = short.replace("[multi-apply] ", "").replace("[marathon] ", "").replace("[engine] ", "")
            # Add tiny index tie-breaker so lines in the same second stay in order
            sort_ts = f"{ts}.{idx}" if ts else f"{mt:014.3f}.{idx}"
            candidates.append((sort_ts, mt, f"{label}: {short}"))
    candidates.sort(key=lambda x: (x[1], x[0]))
    # Deduplicate repeated messages across EN/MR/LI/MP logs, keeping newest
    deduped: list[str] = []
    seen_body: set[str] = set()
    for _, _, txt in reversed(candidates):
        body = txt.split(": ", 1)[1] if ": " in txt else txt
        if body in seen_body:
            continue
        seen_body.add(body)
        deduped.append(txt[:max_len])
        if len(deduped) >= limit:
            break
    deduped.reverse()
    return deduped


def render(baseline_total: int | None = None) -> str:
    w, h = _dims()
    compact = h < 25
    inner = w - 3
    sub_limit = 4 if compact else 6
    act_limit = 2 if compact else 5
    li_count = _count_nonempty(APPLIED_FILE)
    mp_count = _count_nonempty(MP_APPLIED_FILE)
    mp_parts = _mp_breakdown()
    total = li_count + mp_count
    running, pid_label = _engine_running()
    note, updated = _status_note()
    today = _today_count()
    daily_cap = os.environ.get("DAILY_CAP", "90").strip() or "90"
    mp_summary = ", ".join(f"{k}:{v}" for k, v in sorted(mp_parts.items())) or "none yet"

    badge = f"RUN|{pid_label}" if (compact and running and pid_label) else (
        f"RUNNING | {pid_label}" if running and pid_label else ("RUNNING" if running else "STOPPED")
    )
    delta_txt = ""
    if baseline_total is not None:
        diff = total - baseline_total
        delta_txt = f" (+{diff} new)" if diff > 0 else " (+0 new)"

    lines = [
        "=" * w,
        f" JOB LIVE [{badge}] {time.strftime('%H:%M')}"[:w] if compact else f" JOB AUTOMATION LIVE  [{badge}]",
    ]
    if not compact:
        lines.append(f" Updated: {time.strftime('%Y-%m-%d %H:%M:%S')}")
    mp_compact = ",".join(f"{k[:2]}:{v}" for k, v in sorted(mp_parts.items())) or "0"
    lines += [
        "=" * w,
        f" TOTAL APPLIED : {total}{delta_txt}"[:w],
        f" LI:{li_count}(d:{today}/{daily_cap}) | MP:{mp_count} ({mp_compact})"[:w] if compact else f"   LinkedIn    : {li_count} (today: {today}/{daily_cap})",
    ]
    if not compact:
        lines.append(f"   Multi-Plat  : {mp_count} ({mp_summary})")
    lines += [
        "-" * w,
        f" LI: {note}"[:w] if compact else f" LinkedIn : {note}"[:w],
    ]
    if not compact:
        lines.append(f" Last Upd : {updated}"[:w])
    lines += [
        "-" * w,
        " RECENT APPLIED:" if compact else " RECENT CONFIRMED SUBMISSIONS:",
    ]
    subs = _recent_submissions(limit=sub_limit, max_len=inner)
    if subs:
        for s in subs:
            lines.append(f" + {s}")
    else:
        lines.append(" (none yet)")
    lines.append("-" * w)
    lines.append(" LIVE ACTIVITY:")
    for act in _latest_activity(limit=act_limit, max_len=inner):
        lines.append(f" > {act}")
    lines.append("=" * w)
    if compact:
        lines.append(" ^C=bg | start stop status logs jwatch"[:w])
    else:
        lines.append(" CTRL+C=exit view (engine stays running)")
        lines.append(" start | stop | status | logs | jwatch")
    return "\n".join(lines)


def main() -> int:
    once = "--once" in sys.argv
    if once:
        print(render(), flush=True)
        return 0
    baseline = _count_nonempty(APPLIED_FILE) + _count_nonempty(MP_APPLIED_FILE)
    try:
        while True:
            # Move cursor home + clear below to reduce flicker on Termux
            sys.stdout.write("\033[H\033[J")
            sys.stdout.write(render(baseline_total=baseline) + "\n")
            sys.stdout.flush()
            time.sleep(3)
    except KeyboardInterrupt:
        print("\n[live view closed — automation keeps running in background; run `jstop` to stop]")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
