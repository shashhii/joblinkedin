# Running the 24/7 Job Automation on Your Android Phone

Your Android phone has a **residential mobile/Wi-Fi IP**, which LinkedIn trusts far more than cloud/datacenter IPs. You have **two ways** to run 24/7 from your phone:

---

## Option 1 (Recommended): 100% On Your Phone (Termux + Debian Chromium)

Runs completely on your phone — **no PC or cloud server required**. Uses Termux + a lightweight `proot-distro` Debian container so native ARM64 Chromium runs smoothly with Patchright.

### Step 1: Install Termux (from F-Droid, NOT Play Store)
1. Install **Termux** from [F-Droid](https://f-droid.org/en/packages/com.termux/).
2. *(Optional for auto-start after phone reboot)* Install **Termux:Boot** from F-Droid and open it once.

### Step 2: One-Command Setup
Open Termux and paste:

```bash
pkg update -y && pkg install -y git && \
git clone https://github.com/shashhii/joblinkedin.git ~/joblinkedin && \
cd ~/joblinkedin && chmod +x termux_setup.sh run_termux.sh && \
./termux_setup.sh
```

*(Takes ~5–10 min the first time while Debian + Chromium install. Needs ~1.5 GB free storage and Wi-Fi.)*

### Step 3: Add Your Keys & LinkedIn Session (One Time)
Run the interactive setup wizard:

```bash
cd ~/joblinkedin
./run_termux.sh --setup-keys
```

You can configure:
- **Cloudflare R2** (`R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_BUCKET`) — automatically pulls your live LinkedIn session & applied-job history so you don't have to log in on the phone!
- **Gemini AI key** (`GEMINI_API_KEY`) — answers custom screening questions & generates health summaries.
- *(Alternative without R2)* Copy your `tools/.session/cookies.json` from PC to your phone and pass `--cookies /path/to/cookies.json`.

### Step 4: Verify Everything Is Ready
```bash
./run_termux.sh --doctor
```
Confirm packages, Chromium, resume generator, R2/AI, and LinkedIn cookies (`li_at`) all show `[OK]`.

### Step 5: Start 24/7 With Live Applications Dashboard
```bash
start
```
*(Or `jstart` / `./run_termux.sh --start`.)*

Starting the automation launches it 24/7 in the background **and** opens a realtime dashboard refreshing every 3 seconds (total applied, LinkedIn + multi-platform breakdown, session delta, recent confirmed submissions, and live activity).

Press **Ctrl+C** to close the live view — the automation **keeps running 24/7 in the background**.

Easy 1-word terminal commands (installed automatically by `./termux_setup.sh` or `./termux_setup.sh --shortcuts`):
```bash
start       # Start 24/7 in bg + open realtime dashboard (alias: jstart)
stop        # Stop background automation cleanly (alias: jstop)
status      # Instant snapshot of counts & recent applies (alias: jstatus)
jwatch      # Re-open the realtime dashboard anytime
logs        # Tail raw live logs (alias: jlogs)
```

Full launcher commands:
```bash
./run_termux.sh --bg                # Start in bg without opening dashboard
./run_termux.sh --platforms         # Scan Internshala/Cutshort/Instahyre + tailored fresher PDFs
./run_termux.sh --apply-others      # Run auto-apply on logged-in platforms (after --login)
./run_termux.sh --login internshala # One-time login (internshala | naukri | cutshort | instahyre | hirist)
./run_termux.sh --stop              # Stop the background engine
./run_termux.sh --target 500        # Override application target
```

### Zero-Repeat-Login Setup Across All Platforms
- **LinkedIn** is already synced to Cloudflare R2 (auto-restored on every boot!).
- For **Internshala, Naukri, Cutshort, Instahyre, and Hirist**:
  1. Either copy `tools/.platforms.env.example` → `tools/.platforms.env` and fill your email/password once (gitignored — never committed!), then run `python tools/multi_platform_apply.py --auto-login all`, **OR** run `python tools/multi_platform_apply.py --login <site>` once on PC.
  2. Cookies are automatically saved locally AND uploaded to **Cloudflare R2** (`session/<site>_cookies.json`).
  3. On your phone, `./run_termux.sh --setup-keys` restores **all** platform sessions from R2 automatically — and every run auto-injects them so you don't log in again!
  4. *(If a site asks for CAPTCHA/OTP, it pauses cleanly instead of bypassing.)*

### Step 6: Keep Android From Killing Termux
1. **Settings → Apps → Termux → Battery → Unrestricted** (disable Battery Optimization / Sleeping Apps).
2. Keep the persistent *"Termux wake lock acquired"* notification active.
3. Keep the phone on Wi-Fi and charger when running overnight.
4. *(If your manufacturer aggressively kills background apps, e.g. Xiaomi/Realme/OnePlus/Samsung)* Lock Termux in the Recents switcher and turn off "Pause app activity if unused".

### Automatic Updates & Self-Healing
- The background `git_updater` thread checks GitHub every **5 minutes**, pulls clean fast-forward updates, installs changed packages, and reloads the marathon automatically.
- Crashes, stale locks, and lingering Chromium processes are cleaned up and restarted automatically.
- If LinkedIn redirects to the authwall (`SESSION EXPIRED`), refresh your session on PC with `python tools/seed_session.py` — the phone pulls the fresh session from R2 automatically.

---

## Option 2: Low-Battery Phone Setup (Cloud Render + Tailscale Exit Node)

If you want your phone to use almost **zero RAM/battery**:
1. Deploy this repo to **Render** using [DEPLOY.md](DEPLOY.md) (plus the Cloudflare Worker keep-alive in `worker/`).
2. Install **Tailscale** on your Android phone and enable **Use as Exit Node**.
3. Set `TAILSCALE_AUTH_KEY`, `TAILSCALE_EXIT_NODE=<phone-tailscale-ip>`, and `PROXY_URL=socks5://127.0.0.1:1053` in Render's environment variables.
4. Render runs headless Chromium 24/7 while exiting through your phone's residential IP.

---

## Safety Limits Built In
- **Daily cap:** `DAILY_CAP` defaults to **90/day** with gentler pacing to reduce LinkedIn throttling (override via env var, e.g. `DAILY_CAP=100 ./run_termux.sh --bg`).
- **Role filtering:** Automatically skips senior/lead/staff/manager/architect/`SDE-2`/`SDE-3`/`3+ years` and non-dev roles using both keyword filters and `tools/llm_filter.py`.
- **Modal-scoped applying:** Only interacts with inputs/dropdowns inside the Easy Apply dialog (never touches LinkedIn's footer language selector).
- **Accurate tracking:** Only counts jobs as applied when LinkedIn confirms submission.
- **Storage hygiene:** Tailored PDFs in `tools/.ai_resumes/` are pruned to the latest 40 files.
