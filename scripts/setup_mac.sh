#!/bin/bash
# One-time (and safe to re-run) JobPilot setup for macOS.
#
#   cd ~/my-side-project-job-apply && bash scripts/setup_mac.sh
#
# It never overwrites files you've already filled in. It:
#   1. creates the Python environment and installs dependencies + Chromium
#   2. creates profile/ (your resume + answers) and config/criteria.yaml
#   3. creates ~/.jobpilot.env (your keys; private, chmod 600) if missing
#   4. installs 3 background jobs (macOS launchd):
#        - search:    Mon–Fri 9am, 2pm, 9pm  (emails new jobs)
#        - weekly:    Sunday 10am digest
#        - dashboard: always on at http://127.0.0.1:8765
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO"
say() { printf '\n\033[1m==> %s\033[0m\n' "$1"; }

# ---- 1. Python ---------------------------------------------------------------
PY=""
for cand in python3.13 python3.12 /opt/homebrew/bin/python3.13 /opt/homebrew/bin/python3.12 \
            /usr/local/bin/python3.13 /usr/local/bin/python3.12; do
  if command -v "$cand" >/dev/null 2>&1; then PY="$(command -v "$cand")"; break; fi
done
if [ -z "$PY" ]; then
  echo "Python 3.12+ not found. Install it first:  brew install python@3.12"
  exit 1
fi
say "Python: $PY"

if [ -x venv/bin/python ] && ! venv/bin/python -c 'import sys; sys.exit(sys.version_info < (3, 12))'; then
  say "Existing venv is older than Python 3.12; rebuilding it"
  rm -rf venv
fi
[ -x venv/bin/python ] || "$PY" -m venv venv
say "Installing Python packages"
venv/bin/pip install --quiet --upgrade pip
venv/bin/pip install --quiet -r requirements.txt
if [ -z "${JOBPILOT_SKIP_BROWSER_INSTALL:-}" ]; then
  say "Installing Chromium for PDF + assisted apply (one-time download)"
  venv/bin/python -m playwright install chromium
fi

# ---- 2. Your files -----------------------------------------------------------
mkdir -p profile "$HOME/job-digests"
if [ ! -f profile/answers.yaml ]; then
  cp config/answers.example.yaml profile/answers.yaml
  say "Created profile/answers.yaml (fill it in)"
fi
if [ ! -f config/criteria.yaml ]; then
  cp config/criteria.sailpoint.example.yaml config/criteria.yaml
  say "Created config/criteria.yaml (SailPoint search settings)"
fi

# ---- 3. Keys -----------------------------------------------------------------
ENVF="$HOME/.jobpilot.env"
if [ ! -f "$ENVF" ]; then
  cat > "$ENVF" <<'ENV'
# JobPilot keys. Private: never share this file or paste it into a chat.
# Fill in the values between the quotes, save, close.

# Adzuna (free): https://developer.adzuna.com  -> app id + key
export ADZUNA_APP_ID=""
export ADZUNA_APP_KEY=""

# JSearch via RapidAPI (LinkedIn/Indeed/ZipRecruiter): https://rapidapi.com -> JSearch
export RAPIDAPI_KEY=""

# Email digests. SMTP_PASS is a Gmail *App Password* (Google Account ->
# Security -> 2-Step Verification -> App passwords), not your normal password.
export SMTP_HOST="smtp.gmail.com"
export SMTP_PORT="587"
export SMTP_USER="you@gmail.com"
export SMTP_PASS=""
export NOTIFY_EMAIL="you@gmail.com"

export JOBPILOT_DB="$HOME/.jobpilot.db"
ENV
  say "Created $ENVF (fill in your keys)"
fi
chmod 600 "$ENVF"

# ---- 4. Background jobs (launchd) ----------------------------------------------
cat > "$REPO/run_jobpilot.sh" <<SH
#!/bin/bash
# Scheduled search (installed by scripts/setup_mac.sh).
source "$ENVF"
cd "$REPO"
"$REPO/venv/bin/python" -m jobpilot.cli --db "$HOME/.jobpilot.db" run --notify \\
  --digest-dir "$HOME/job-digests" >> "$HOME/job-digests/run.log" 2>&1
SH
cat > "$REPO/run_jobpilot_weekly.sh" <<SH
#!/bin/bash
# Sunday digest (installed by scripts/setup_mac.sh).
source "$ENVF"
cd "$REPO"
"$REPO/venv/bin/python" -m jobpilot.cli --db "$HOME/.jobpilot.db" weekly \\
  >> "$HOME/job-digests/weekly.log" 2>&1
SH
chmod +x "$REPO/run_jobpilot.sh" "$REPO/run_jobpilot_weekly.sh"

AGENTS="$HOME/Library/LaunchAgents"
mkdir -p "$AGENTS"
TOOLPATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"

plist_head() {  # label
  cat <<XML
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$1</string>
  <key>EnvironmentVariables</key>
  <dict><key>PATH</key><string>$TOOLPATH</string></dict>
XML
}

{ plist_head com.jobpilot.run
  cat <<XML
  <key>ProgramArguments</key>
  <array><string>/bin/bash</string><string>$REPO/run_jobpilot.sh</string></array>
  <key>StartCalendarInterval</key>
  <array>
XML
  for day in 1 2 3 4 5; do for hour in 9 14 21; do
    echo "    <dict><key>Weekday</key><integer>$day</integer><key>Hour</key><integer>$hour</integer><key>Minute</key><integer>0</integer></dict>"
  done; done
  cat <<XML
  </array>
  <key>StandardOutPath</key><string>$HOME/job-digests/launchd.log</string>
  <key>StandardErrorPath</key><string>$HOME/job-digests/launchd.log</string>
</dict>
</plist>
XML
} > "$AGENTS/com.jobpilot.run.plist"

{ plist_head com.jobpilot.weekly
  cat <<XML
  <key>ProgramArguments</key>
  <array><string>/bin/bash</string><string>$REPO/run_jobpilot_weekly.sh</string></array>
  <key>StartCalendarInterval</key>
  <dict><key>Weekday</key><integer>0</integer><key>Hour</key><integer>10</integer><key>Minute</key><integer>0</integer></dict>
  <key>StandardOutPath</key><string>$HOME/job-digests/launchd-weekly.log</string>
  <key>StandardErrorPath</key><string>$HOME/job-digests/launchd-weekly.log</string>
</dict>
</plist>
XML
} > "$AGENTS/com.jobpilot.weekly.plist"

{ plist_head com.jobpilot.dashboard
  cat <<XML
  <key>ProgramArguments</key>
  <array><string>$REPO/venv/bin/python</string><string>-m</string><string>jobpilot.cli</string>
    <string>--db</string><string>$HOME/.jobpilot.db</string><string>dashboard</string></array>
  <key>WorkingDirectory</key><string>$REPO</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>$HOME/job-digests/dashboard.log</string>
  <key>StandardErrorPath</key><string>$HOME/job-digests/dashboard.log</string>
</dict>
</plist>
XML
} > "$AGENTS/com.jobpilot.dashboard.plist"

if [ "$(uname)" = "Darwin" ] && [ -z "${JOBPILOT_SKIP_LAUNCHCTL:-}" ]; then
  for name in run weekly dashboard; do
    launchctl unload "$AGENTS/com.jobpilot.$name.plist" 2>/dev/null || true
    launchctl load "$AGENTS/com.jobpilot.$name.plist"
  done
  say "Background jobs installed: $(launchctl list | grep -c com.jobpilot) of 3 loaded"
fi

say "Done. Dashboard: http://127.0.0.1:8765"
cat <<TXT
Still to do (see README):
  open -e ~/.jobpilot.env          # your keys
  open -e profile/answers.yaml     # your application answers
  add profile/resume.md and profile/resume.pdf
  claude  ->  /login  ->  /exit    # Claude Code on your Pro plan (for Tailor)
TXT
