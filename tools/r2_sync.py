"""R2 session sync — persist the LinkedIn login + progress across Render boots.

Render's free tier has no persistent disk, so everything that must survive a
restart lives in Cloudflare R2 (S3-compatible, 10 GB free):

    session/cookies.json          LinkedIn cookies (Playwright format)
    state/applied_jobs.txt        submitted job ids
    state/tried_jobs.txt          attempted job ids
    state/daily_count.txt         "<day> <count>" daily-cap counter
    state/autopilot_results.txt   per-job results history

Credentials come from environment variables (set in Render's dashboard):
    R2_ACCOUNT_ID       Cloudflare account id
    R2_ACCESS_KEY_ID    R2 API token access key id
    R2_SECRET_ACCESS_KEY R2 API token secret
    R2_BUCKET           bucket name (e.g. "linkedin-marathon")

Local runs without these vars are a no-op (the module degrades gracefully).

CLI:
    python tools/r2_sync.py --status     show config + remote object listing
    python tools/r2_sync.py --upload     push local session + state to R2
    python tools/r2_sync.py --restore    pull R2 session + state to local
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
SESSION_DIR = HERE / ".session"
COOKIES_FILE = SESSION_DIR / "cookies.json"

PLATFORM_SESSIONS = ["internshala", "naukri", "cutshort", "instahyre", "hirist"]

# State files that must survive a Render/phone restart (relative to tools/).
STATE_FILES = [
    ".applied_jobs.txt",
    ".tried_jobs.txt",
    ".daily_count.txt",
    ".autopilot_results.txt",
    ".multi_platform_applied.txt",
]

# Append-only ID lists: union-merge local & remote so devices never clobber each other.
MERGE_LINE_FILES = {
    ".applied_jobs.txt",
    ".tried_jobs.txt",
    ".multi_platform_applied.txt",
}


def _merge_lines(local_text: str, remote_text: str) -> str:
    seen: set[str] = set()
    out: list[str] = []
    for raw in (local_text.splitlines() + remote_text.splitlines()):
        line = raw.strip()
        if line and line not in seen:
            seen.add(line)
            out.append(line)
    return ("\n".join(out) + "\n") if out else ""


def _merge_daily_count(local_text: str, remote_text: str) -> str:
    def _parse(s: str) -> tuple[str, int]:
        parts = s.strip().split()
        if len(parts) >= 2 and parts[1].isdigit():
            return parts[0], int(parts[1])
        return "", 0

    ld, lc = _parse(local_text)
    rd, rc = _parse(remote_text)
    if ld > rd:
        return f"{ld} {lc}\n"
    if rd > ld:
        return f"{rd} {rc}\n"
    if ld:
        return f"{ld} {max(lc, rc)}\n"
    return remote_text or local_text


def upload_state_file(name: str) -> bool:
    """Safely push a single state file to R2 (union-merging ID lists first)."""
    if not configured():
        return False
    p = HERE / name
    if not p.exists():
        return False
    try:
        local_text = p.read_text(encoding="utf-8", errors="replace")
        remote_key = f"state/{name.lstrip('.')}"
        if name in MERGE_LINE_FILES:
            remote_text = _get_text(remote_key) or ""
            merged = _merge_lines(local_text, remote_text)
            if merged and merged != local_text:
                p.write_text(merged, encoding="utf-8")
            _put_text(remote_key, merged)
        elif name == ".daily_count.txt":
            remote_text = _get_text(remote_key) or ""
            merged = _merge_daily_count(local_text, remote_text)
            _put_text(remote_key, merged)
        else:
            _put_text(remote_key, local_text)
        return True
    except Exception as exc:
        log(f"state upload failed ({name}): {exc.__class__.__name__}")
        return False

R2_PREFIX = "linkedin-marathon"


def log(msg: str) -> None:
    print(f"[r2] {msg}", flush=True)


def _env() -> dict[str, str]:
    return {
        "account_id": os.environ.get("R2_ACCOUNT_ID", "").strip(),
        "access_key_id": os.environ.get("R2_ACCESS_KEY_ID", "").strip(),
        "secret_access_key": os.environ.get("R2_SECRET_ACCESS_KEY", "").strip(),
        "bucket": os.environ.get("R2_BUCKET", "").strip(),
    }


def configured() -> bool:
    e = _env()
    return all([e["account_id"], e["access_key_id"], e["secret_access_key"], e["bucket"]])


def _client():
    """Build a boto3 S3 client pointed at R2. Raises if not configured."""
    if not configured():
        raise RuntimeError("R2 not configured (missing R2_* env vars)")
    import boto3
    from botocore.client import Config

    e = _env()
    endpoint = f"https://{e['account_id']}.r2.cloudflarestorage.com"
    return boto3.client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id=e["access_key_id"],
        aws_secret_access_key=e["secret_access_key"],
        config=Config(s3={"addressing_style": "virtual"}),
    )


def _bucket() -> str:
    return _env()["bucket"]


# ---------------------------------------------------------------------------
# Local cookie file (used by linkedin_apply.py / linkedin_search.py)
# ---------------------------------------------------------------------------

def load_cookies() -> list[dict]:
    """Read LinkedIn cookies from tools/.session/cookies.json ([] if absent)."""
    try:
        data = json.loads(COOKIES_FILE.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return data
    except (OSError, ValueError):
        pass
    return []


def save_cookies(cookies: list[dict]) -> None:
    """Write Playwright cookies to tools/.session/cookies.json."""
    try:
        SESSION_DIR.mkdir(exist_ok=True)
        COOKIES_FILE.write_text(json.dumps(cookies, indent=1), encoding="utf-8")
    except OSError as exc:
        log(f"cookie save failed: {exc}")


def export_cookies_from_context(context) -> int:
    """Pull cookies out of a live browser context and save them locally.

    Safety guard: refuse to overwrite a valid LinkedIn session file if the
    browser context is logged out (missing ``li_at`` cookie).
    """
    try:
        cookies = context.cookies()
        has_li_at = any(c.get("name") == "li_at" and c.get("value") for c in cookies)
        if not has_li_at:
            log("refusing to overwrite cookies.json: context has no li_at (logged out)")
            return 0
        save_cookies(cookies)
        return len(cookies)
    except Exception as exc:
        log(f"cookie export failed: {exc.__class__.__name__}")
        return 0


# ---------------------------------------------------------------------------
# R2 upload / restore
# ---------------------------------------------------------------------------

def _put_text(key: str, text: str) -> None:
    _client().put_object(Bucket=_bucket(), Key=f"{R2_PREFIX}/{key}",
                         Body=text.encode("utf-8"))


def _get_text(key: str) -> str | None:
    try:
        obj = _client().get_object(Bucket=_bucket(), Key=f"{R2_PREFIX}/{key}")
        return obj["Body"].read().decode("utf-8")
    except Exception:
        return None


def platform_cookies_file(platform: str) -> Path:
    return SESSION_DIR / f"{platform.lower()}_cookies.json"


def load_platform_cookies(platform: str) -> list[dict]:
    p = platform_cookies_file(platform)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return data
    except (OSError, ValueError):
        pass
    return []


def save_platform_cookies(platform: str, cookies: list[dict]) -> None:
    try:
        SESSION_DIR.mkdir(exist_ok=True)
        platform_cookies_file(platform).write_text(
            json.dumps(cookies, indent=1), encoding="utf-8"
        )
    except OSError as exc:
        log(f"{platform} cookie save failed: {exc}")


def export_platform_cookies_from_context(platform: str, context) -> int:
    try:
        cookies = context.cookies()
        save_platform_cookies(platform, cookies)
        return len(cookies)
    except Exception as exc:
        log(f"{platform} cookie export failed: {exc.__class__.__name__}")
        return 0


def upload_platform_session(platform: str) -> bool:
    """Push a single platform's cookies JSON to R2."""
    if not configured():
        return False
    p = platform_cookies_file(platform)
    if not p.exists():
        return False
    try:
        _put_text(f"session/{platform.lower()}_cookies.json", p.read_text(encoding="utf-8"))
        log(f"uploaded {platform} session to R2")
        return True
    except Exception as exc:
        log(f"{platform} R2 upload failed: {exc.__class__.__name__}")
        return False


def restore_platform_session(platform: str) -> bool:
    """Pull a single platform's cookies JSON from R2."""
    if not configured():
        return False
    text = _get_text(f"session/{platform.lower()}_cookies.json")
    if not text:
        return False
    try:
        data = json.loads(text)
        if isinstance(data, list) and data:
            save_platform_cookies(platform, data)
            log(f"restored {platform} session from R2 ({len(data)} cookies)")
            return True
    except ValueError:
        log(f"remote {platform}_cookies.json was invalid JSON; skipped")
    return False


def upload_all_platform_sessions() -> int:
    count = 0
    for name in PLATFORM_SESSIONS:
        if upload_platform_session(name):
            count += 1
    return count


def restore_all_platform_sessions() -> int:
    count = 0
    for name in PLATFORM_SESSIONS:
        if restore_platform_session(name):
            count += 1
    return count


def upload_session() -> bool:
    """Push local cookies + state files (LinkedIn + multi-platform) to R2."""
    if not configured():
        return False
    uploaded = 0
    if COOKIES_FILE.exists():
        try:
            c_data = json.loads(COOKIES_FILE.read_text(encoding="utf-8"))
            if isinstance(c_data, list) and any(c.get("name") == "li_at" and c.get("value") for c in c_data):
                _put_text("session/cookies.json", COOKIES_FILE.read_text(encoding="utf-8"))
                uploaded += 1
            else:
                log("skipping cookies.json upload: missing valid li_at token")
        except Exception:
            log("skipping cookies.json upload: invalid JSON")
    uploaded += upload_all_platform_sessions()
    for name in STATE_FILES:
        if upload_state_file(name):
            uploaded += 1
    log(f"uploaded {uploaded} objects to R2")
    return uploaded > 0


def restore_session() -> bool:
    """Pull cookies + state files (LinkedIn + multi-platform) from R2."""
    if not configured():
        return False
    restored = 0
    cookies_text = _get_text("session/cookies.json")
    if cookies_text:
        try:
            data = json.loads(cookies_text)
            if isinstance(data, list) and data:
                SESSION_DIR.mkdir(exist_ok=True)
                COOKIES_FILE.write_text(json.dumps(data, indent=1), encoding="utf-8")
                restored += 1
        except ValueError:
            log("remote cookies.json was not valid JSON; skipped")
    restored += restore_all_platform_sessions()
    for name in STATE_FILES:
        text = _get_text(f"state/{name.lstrip('.')}")
        if text is None:
            continue
        p = HERE / name
        try:
            if name in MERGE_LINE_FILES:
                local_text = p.read_text(encoding="utf-8", errors="replace") if p.exists() else ""
                merged = _merge_lines(local_text, text)
                p.write_text(merged, encoding="utf-8")
            elif name == ".daily_count.txt":
                local_text = p.read_text(encoding="utf-8", errors="replace") if p.exists() else ""
                p.write_text(_merge_daily_count(local_text, text), encoding="utf-8")
            elif name == ".autopilot_results.txt" and p.exists():
                local_text = p.read_text(encoding="utf-8", errors="replace")
                if len(text) >= len(local_text):
                    p.write_text(text, encoding="utf-8")
            else:
                p.write_text(text, encoding="utf-8")
            restored += 1
        except OSError:
            pass
    log(f"restored {restored} objects from R2")
    return restored > 0


def list_remote() -> list[str]:
    """List object keys currently in the R2 bucket (for --status)."""
    if not configured():
        return []
    try:
        resp = _client().list_objects_v2(Bucket=_bucket(), Prefix=f"{R2_PREFIX}/")
        return [o["Key"] for o in resp.get("Contents", [])]
    except Exception as exc:
        log(f"list failed: {exc.__class__.__name__}")
        return []


def main() -> int:
    args = sys.argv[1:]
    if "--status" in args:
        if not configured():
            print("R2 not configured (set R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, "
                  "R2_SECRET_ACCESS_KEY, R2_BUCKET)")
            return 1
        print(f"bucket: {_bucket()}")
        keys = list_remote()
        if not keys:
            print("(no objects yet)")
        for k in keys:
            print(f"  {k}")
        return 0
    if "--upload" in args:
        ok = upload_session()
        print("UPLOAD_OK" if ok else "UPLOAD_FAILED")
        return 0 if ok else 1
    if "--restore" in args:
        ok = restore_session()
        print("RESTORE_OK" if ok else "RESTORE_FAILED")
        return 0 if ok else 1
    print(__doc__)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
