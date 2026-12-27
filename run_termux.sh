#!/usr/bin/env bash
# ==============================================================================
# 24/7 Autonomous Job Application Engine Launcher (Android Termux + Linux)
#
# Usage:
#   ./run_termux.sh                 # Run in foreground
#   ./run_termux.sh --start         # Start 24/7 in bg + open realtime dashboard
#   ./run_termux.sh --bg            # Run 24/7 in background (nohup + PID file)
#   ./run_termux.sh --watch         # Open realtime applications dashboard
#   ./run_termux.sh --stop          # Stop background engine
#   ./run_termux.sh --status        # Show live progress snapshot
#   ./run_termux.sh --logs          # Tail live logs
#   ./run_termux.sh --doctor        # Verify Python, Chromium, R2, AI, cookies
#   ./run_termux.sh --setup-keys    # Interactive R2/AI/cookie setup wizard
#   ./run_termux.sh --platforms     # Scan Internshala/Cutshort/Instahyre + build tailored PDFs
#   ./run_termux.sh --apply-others  # Apply on logged-in platforms (Internshala/Naukri/Cutshort/Instahyre)
#   ./run_termux.sh --login <site>  # Log in once: internshala | naukri | cutshort | instahyre | hirist
#   ./run_termux.sh --target 500    # Override application target
# ==============================================================================

set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$DIR"

PID_FILE="$DIR/tools/.engine.pid"
ENGINE_LOG="$DIR/tools/.engine.log"

is_termux_host() {
    [ -d "/data/data/com.termux/files/usr" ] && [ -z "${TERMUX_PROOT:-}" ]
}

host_python() {
    if command -v python3 >/dev/null 2>&1; then
        command -v python3
    elif command -v python >/dev/null 2>&1; then
        command -v python
    else
        echo ""
    fi
}

# Acquire wake-lock on Android Termux host
if command -v termux-wake-lock >/dev/null 2>&1; then
    case "${1:-}" in
        --stop|--watch|--status|--logs) ;;
        *) termux-wake-lock ;;
    esac
fi

# Handle host-level start / bg / watch / status / stop / logs commands cleanly
case "${1:-}" in
    --start)
        shift || true
        if [ -f "$PID_FILE" ] && kill -0 "$(cat "$PID_FILE" 2>/dev/null)" 2>/dev/null; then
            echo "[*] Engine already running (PID $(cat "$PID_FILE")). Opening live view..."
        else
            echo "[*] Starting 24/7 engine in background..."
            nohup "$DIR/run_termux.sh" "$@" >> "$ENGINE_LOG" 2>&1 &
            echo $! > "$PID_FILE"
            echo "[*] Started! PID=$(cat "$PID_FILE")"
        fi
        sleep 1
        HP="$(host_python)"
        if [ -n "$HP" ]; then
            exec "$HP" "$DIR/tools/live_dashboard.py"
        fi
        exec "$DIR/run_termux.sh" --watch
        ;;
    --bg)
        shift || true
        if [ -f "$PID_FILE" ] && kill -0 "$(cat "$PID_FILE" 2>/dev/null)" 2>/dev/null; then
            echo "[*] Engine already running (PID $(cat "$PID_FILE"))."
            echo "[*] Live view: jwatch   |   Status: status   |   Stop: stop"
            exit 0
        fi
        echo "[*] Starting 24/7 engine in background..."
        nohup "$DIR/run_termux.sh" "$@" >> "$ENGINE_LOG" 2>&1 &
        echo $! > "$PID_FILE"
        echo "[*] Started! PID=$(cat "$PID_FILE")"
        echo "[*] Live dashboard: jwatch  (or: ./run_termux.sh --watch)"
        echo "[*] Snapshot:       status  (or: ./run_termux.sh --status)"
        echo "[*] Live logs:      logs    (or: ./run_termux.sh --logs)"
        echo "[*] Stop engine:    stop    (or: ./run_termux.sh --stop)"
        exit 0
        ;;
    --watch)
        shift || true
        HP="$(host_python)"
        if is_termux_host && [ -n "$HP" ]; then
            exec "$HP" "$DIR/tools/live_dashboard.py" "$@"
        fi
        if ! is_termux_host && [ -n "$HP" ]; then
            exec "$HP" "$DIR/tools/live_dashboard.py" "$@"
        fi
        ;;
    --status)
        HP="$(host_python)"
        if is_termux_host && [ -n "$HP" ]; then
            exec "$HP" "$DIR/tools/live_dashboard.py" --once
        fi
        ;;
    --stop)
        if [ -f "$PID_FILE" ]; then
            PID="$(cat "$PID_FILE" 2>/dev/null || true)"
            if [ -n "$PID" ] && kill -0 "$PID" 2>/dev/null; then
                echo "[*] Stopping engine PID $PID..."
                kill -TERM "$PID" 2>/dev/null || true
                sleep 2
                kill -KILL "$PID" 2>/dev/null || true
            fi
            rm -f "$PID_FILE"
        fi
        pkill -f "tools/termux_engine.py" 2>/dev/null || true
        pkill -f "tools/linkedin_marathon.py" 2>/dev/null || true
        pkill -f "tools/multi_platform_apply.py" 2>/dev/null || true
        pkill -f "tools/multi_platform.py" 2>/dev/null || true
        pkill -f "tools/live_dashboard.py" 2>/dev/null || true
        rm -f "$DIR/tools/.marathon.lock"
        if command -v termux-wake-unlock >/dev/null 2>&1; then
            termux-wake-unlock
        fi
        echo "[*] Stopped."
        exit 0
        ;;
    --logs)
        touch "$ENGINE_LOG" "$DIR/tools/.marathon_log.txt" "$DIR/tools/.multi_platform_log.txt"
        tail -n 30 -f "$ENGINE_LOG" "$DIR/tools/.marathon_log.txt" "$DIR/tools/.multi_platform_log.txt"
        exit 0
        ;;
esac

# If invoked on native Android Termux host, seamlessly enter the Debian container
if is_termux_host; then
    if ! command -v proot-distro >/dev/null 2>&1; then
        echo "[!] proot-distro not installed yet. Run ./termux_setup.sh first."
        exit 1
    fi
    exec proot-distro login debian --shared-tmp --bind "$DIR:/root/joblinkedin" \
        -- env TERMUX_PROOT=1 CHROMIUM_PATH=/usr/bin/chromium \
        bash /root/joblinkedin/run_termux.sh "$@"
fi

# Inside Debian (proot) or standard Linux
if [ -x "/opt/joblinkedin-venv/bin/python" ]; then
    PYTHON="/opt/joblinkedin-venv/bin/python"
elif [ -x "$DIR/.venv/bin/python" ]; then
    PYTHON="$DIR/.venv/bin/python"
elif [ -n "${VIRTUAL_ENV:-}" ] && [ -x "$VIRTUAL_ENV/bin/python" ]; then
    PYTHON="$VIRTUAL_ENV/bin/python"
elif command -v python3 >/dev/null 2>&1; then
    PYTHON="$(command -v python3)"
else
    PYTHON="$(command -v python)"
fi

if [ -z "${CHROMIUM_PATH:-}" ]; then
    for c in /usr/bin/chromium /usr/bin/chromium-browser /usr/bin/google-chrome; do
        if [ -x "$c" ]; then
            export CHROMIUM_PATH="$c"
            break
        fi
    done
fi

case "${1:-}" in
    --setup-keys)
        shift || true
        exec "$PYTHON" "$DIR/tools/setup_keys.py" --interactive "$@"
        ;;
    --watch)
        shift || true
        exec "$PYTHON" "$DIR/tools/live_dashboard.py" "$@"
        ;;
    --doctor|--status)
        exec "$PYTHON" "$DIR/tools/termux_engine.py" "$@"
        ;;
    --platforms)
        shift || true
        exec "$PYTHON" "$DIR/tools/multi_platform.py" "$@"
        ;;
    --apply-others)
        shift || true
        exec "$PYTHON" "$DIR/tools/multi_platform_apply.py" --apply all "$@"
        ;;
    --login)
        shift || true
        if [ "${1:-}" = "linkedin" ]; then
            shift || true
            exec "$PYTHON" "$DIR/tools/linkedin_login.py" --headless --interactive-otp "$@"
        fi
        exec "$PYTHON" "$DIR/tools/multi_platform_apply.py" --login "$@"
        ;;
    *)
        echo "=================================================="
        echo " Starting 24/7 JobLinkedIn Autonomous Pipeline"
        echo " Python:   $PYTHON"
        echo " Chromium: ${CHROMIUM_PATH:-auto}"
        echo "=================================================="
        exec "$PYTHON" "$DIR/tools/termux_engine.py" "$@"
        ;;
esac
