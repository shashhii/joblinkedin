#!/data/data/com.termux/files/usr/bin/bash
# ==============================================================================
# One-Command 24/7 Setup for Android Termux (uses proot-distro Debian + Chromium)
#
# Why Debian via proot-distro?
#   Native Android Termux uses bionic libc, so Playwright/Patchright Chromium
#   binaries cannot run directly. Running inside a lightweight Debian proot
#   gives you native ARM64 Chromium + full glibc Python wheels while using
#   your phone's residential IP directly 24/7.
# ==============================================================================

set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$DIR"

echo "=================================================="
echo " Setting up JobLinkedIn 24/7 Engine on Android"
echo "=================================================="

is_termux_host() {
    [ -d "/data/data/com.termux/files/usr" ] && [ -z "${TERMUX_PROOT:-}" ]
}

install_inside_debian() {
    echo "[*] Installing system packages + ARM64 Chromium inside Debian..."
    export DEBIAN_FRONTEND=noninteractive
    export PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD=1

    apt-get update -y
    apt-get install -y --no-install-recommends \
        python3 python3-venv python3-pip git curl ca-certificates \
        chromium fonts-liberation libnss3 libgbm1 libatk1.0-0 \
        libatk-bridge2.0-0 libcups2 libdrm2 libxkbcommon0 \
        libxcomposite1 libxdamage1 libxfixes3 libxrandr2 libpango-1.0-0 \
        libcairo2 build-essential libffi-dev libssl-dev \
        libjpeg-dev zlib1g-dev libfreetype6-dev || true

    # Handle Debian Trixie/Bookworm libasound2 package rename cleanly
    apt-get install -y --no-install-recommends libasound2t64 2>/dev/null \
        || apt-get install -y --no-install-recommends libasound2 2>/dev/null \
        || true

    VENV="/opt/joblinkedin-venv"
    if [ ! -x "$VENV/bin/python" ]; then
        echo "[*] Creating Python virtual environment at $VENV..."
        python3 -m venv "$VENV"
    fi

    echo "[*] Installing Python dependencies..."
    "$VENV/bin/pip" install --upgrade pip
    "$VENV/bin/pip" install --no-cache-dir \
        requests python-dotenv reportlab boto3 flask \
        google-genai openai patchright

    # Verify Chromium path
    CHROME="$(command -v chromium || command -v chromium-browser || true)"
    echo "[*] Detected Chromium: ${CHROME:-NOT FOUND}"

    echo "[*] Running setup doctor check..."
    export TERMUX_PROOT=1
    export CHROMIUM_PATH="${CHROME:-/usr/bin/chromium}"
    cd /root/joblinkedin
    "$VENV/bin/python" tools/termux_engine.py --doctor || true
}

install_shortcuts() {
    if ! is_termux_host; then
        echo "[*] Shortcuts installer is for Termux host only."
        return 0
    fi
    local bin_dir="${PREFIX:-/data/data/com.termux/files/usr}/bin"
    mkdir -p "$bin_dir"
    chmod +x "$DIR/run_termux.sh"

    local marker="# joblinkedin-shortcut"
    write_cmd() {
        local name="$1"
        local flag="$2"
        local target="$bin_dir/$name"
        # Do not overwrite unrelated system binaries
        if [ -e "$target" ] && ! grep -q "$marker" "$target" 2>/dev/null; then
            echo "[!] Skipping '$name' (existing system command at $target)"
            return 0
        fi
        cat > "$target" <<EOF
#!/data/data/com.termux/files/usr/bin/sh
$marker
exec "$DIR/run_termux.sh" $flag "\$@"
EOF
        chmod +x "$target"
        echo "[+] Installed command: $name -> run_termux.sh $flag"
    }

    # Unambiguous j* commands (always safe)
    write_cmd jstart  --start
    write_cmd jstop   --stop
    write_cmd jstatus --status
    write_cmd jwatch  --watch
    write_cmd jlogs   --logs

    # Ultra-short aliases (only installed when free / ours)
    write_cmd start   --start
    write_cmd stop    --stop
    write_cmd status  --status
    write_cmd logs    --logs
}

if [ "${1:-}" = "--inside-debian" ]; then
    install_inside_debian
    exit 0
fi

if [ "${1:-}" = "--shortcuts" ]; then
    install_shortcuts
    exit 0
fi

if is_termux_host; then
    echo "[*] Available storage:"
    df -h "$HOME" 2>/dev/null || true

    echo "[1/4] Updating Termux host packages..."
    pkg update -y
    pkg install -y git proot-distro curl
    pkg install -y termux-api 2>/dev/null || true

    if [ -d "$DIR/.git" ]; then
        echo "[*] Pulling latest fixes from GitHub..."
        git pull --ff-only 2>/dev/null || true
    fi

    echo "[2/4] Ensuring Debian container is installed (proot-distro)..."
    if ! proot-distro list 2>/dev/null | grep -qiE "debian.*installed"; then
        proot-distro install debian
    else
        echo "[*] Debian already installed."
    fi

    echo "[3/4] Installing Chromium + Python engine inside Debian..."
    chmod +x "$DIR/run_termux.sh" "$DIR/termux_setup.sh"
    proot-distro login debian --shared-tmp --bind "$DIR:/root/joblinkedin" \
        -- bash /root/joblinkedin/termux_setup.sh --inside-debian

    echo "[4/4] Installing optional Termux:Boot auto-start script..."
    mkdir -p "$HOME/.termux/boot"
    cat > "$HOME/.termux/boot/joblinkedin.sh" <<EOF
#!/data/data/com.termux/files/usr/bin/sh
termux-wake-lock
sleep 15
cd "$DIR" && ./run_termux.sh --bg
EOF
    chmod +x "$HOME/.termux/boot/joblinkedin.sh"

    if command -v termux-wake-lock >/dev/null 2>&1; then
        termux-wake-lock
        echo "[*] Termux wake-lock enabled (CPU stays active when screen is off)."
    fi

    install_shortcuts
else
    # Standard Linux / WSL / already inside Debian
    chmod +x "$DIR/run_termux.sh" "$DIR/termux_setup.sh"
    if [ "$(id -u)" -eq 0 ] && command -v apt-get >/dev/null 2>&1; then
        install_inside_debian
    else
        echo "[*] Non-Termux environment detected — installing into local .venv..."
        python3 -m venv "$DIR/.venv"
        "$DIR/.venv/bin/pip" install --upgrade pip
        PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD=1 "$DIR/.venv/bin/pip" install -r "$DIR/requirements.txt"
        "$DIR/.venv/bin/python" "$DIR/tools/termux_engine.py" --doctor || true
    fi
fi

echo ""
echo "=================================================="
echo " Setup Complete!"
echo " Next steps:"
echo "   1. Configure R2/AI/cookies (once):"
echo "        ./run_termux.sh --setup-keys"
echo "   2. Verify everything is green:"
echo "        ./run_termux.sh --doctor"
echo "   3. Start 24/7 with realtime dashboard:"
echo "        start   (or jstart)"
echo "   4. Easy 1-word commands anytime:"
echo "        start | stop | status | logs | jwatch"
echo "=================================================="
