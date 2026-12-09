# JobPilot

A personal, **US-remote-first SailPoint job finder and apply assistant**.

1. **Find**: polls job boards (Adzuna, Remotive, JSearch → LinkedIn/Indeed/
   ZipRecruiter) and company boards, keeps SailPoint (IIQ/ISC) roles only, ranks
   them, and emails what's new 3×/day.
2. **Verify**: opens each new posting and checks it's a **direct employer**
   (consultancies are dropped), whether it's **really remote**, and the
   **salary**. Rule-based, free.
3. **Queue**: a local dashboard at http://127.0.0.1:8765. You approve or skip
   jobs and track Applied → Interview → Offer.
4. **Tailor**: one click rewrites your resume for the job using the Claude Code
   CLI on your **Claude Pro plan** (no API key, no extra cost). It only reorders
   and rephrases what's already true, and lists any words you should double-check.
5. **Apply**: a browser opens the application, fills it from your saved answers
   and uploads the tailored PDF. **You review and click Submit yourself.**

See [`DESIGN.md`](DESIGN.md) for the full architecture and cost breakdown.

## Setup on a Mac

Needs Homebrew, Python 3.12+, and the GitHub CLI. Then:

```bash
cd ~ && gh repo clone suraj187/my-side-project-job-apply
cd ~/my-side-project-job-apply && git checkout claude/sweet-bohr-hp31cm
bash scripts/setup_mac.sh
```

`scripts/setup_mac.sh` is safe to re-run and never overwrites your files. It
builds the Python environment, downloads Chromium, creates
`config/criteria.yaml` (SailPoint settings), `profile/answers.yaml` and
`~/.jobpilot.env` (keys, chmod 600), and installs three launchd jobs: the
Mon–Fri 9am/2pm/9pm search, the Sunday digest, and the always-on dashboard.

Then fill in `~/.jobpilot.env` and `profile/answers.yaml`, add
`profile/resume.md` (from Word: `textutil -convert txt -output profile/resume.md
your.docx`) and `profile/resume.pdf`, and sign Claude Code in to your Pro plan
(`claude`, then `/login`).

`profile/` is git-ignored: your resume and answers never get committed.

## Daily use

```bash
venv/bin/python -m jobpilot.cli --db ~/.jobpilot.db dashboard
# open http://127.0.0.1:8765
```

- **New** tab: Approve what's worth applying to, Skip the rest. If a company is
  really a consultancy, open it and click "Consultancy — hide this company";
  its jobs disappear now and in future runs.
- **Approved** tab: **Tailor resume** (about a minute; read the "check" words in
  the review), then **Apply ↗**. In the browser, open the application form, click
  **Fill this page** on each page, answer anything outlined in red, review
  everything, **Submit**, then click **I submitted it**. LinkedIn/Indeed pages
  won't autofill: click through to the company's own site first.
- **Workday**: create the account or sign in yourself (use your password
  manager). The browser remembers your sign-in, so it's one time per company.

Command-line equivalents: `list` (shows ids), `tailor <id>`, `apply <id>`.
Set `export JOBPILOT_DB=~/.jobpilot.db` to skip `--db`. To keep the dashboard
always running, see `docs/com.jobpilot.dashboard.plist.example`.

### Two people on one Mac

```bash
venv/bin/python -m jobpilot.cli add-person Mamata      # creates profile/mamata/
open -e profile/mamata/answers.yaml                    # her answers
textutil -convert txt -output profile/mamata/resume.md ~/path/to/her.docx
cp ~/path/to/her.pdf profile/mamata/resume.pdf
```

The job list and Approve/Skip are shared. Each approved job then has a line per
person (Tailor, **Apply as Suraj ↗** / **Apply as Mamata ↗**, Mark applied),
and each person's applied/interview/offer status is tracked separately. The
browser keeps separate sign-ins per person, its toolbar says "Applying as …",
and a person's resume is only ever taken from their own folder. On the command
line, add `--as mamata` to `tailor` / `apply`.

### What it won't do (on purpose)

- Click Submit, tick consent boxes, or overwrite something you typed.
- Create accounts, read your email for verification codes, or solve CAPTCHAs.
- Autofill on LinkedIn/Indeed (their terms prohibit automation).
- Invent resume content: the prompt forbids it, and the review lists every
  word that isn't in your base resume.
- Use the Anthropic API: tailoring strips `ANTHROPIC_API_KEY` from the CLI's
  environment so it always runs on your Pro plan (and counts toward its limits).

## Quick start

```bash
pip install -r requirements.txt

# 1. Configure
cp config/criteria.example.yaml  config/criteria.yaml
cp config/companies.example.yaml config/companies.yaml
# edit both to taste

# 2. Smoke test (offline, no keys, no cost)
python -m jobpilot.cli run --dry-run

# 3. Real run (free sources: company boards + Remotive)
python -m jobpilot.cli run

# 4. Browse what's stored
python -m jobpilot.cli list --status new
```

## Sources & cost

| Source | Channel | Key? | Cost |
|---|---|---|---|
| Greenhouse / Lever / Ashby | Company application pages | No | Free |
| Remotive | Remote job board | No | Free |
| Adzuna | Broad job board | Free key (`ADZUNA_APP_ID`/`ADZUNA_APP_KEY`) | Free tier |
| JSearch | LinkedIn + Indeed + Glassdoor via RapidAPI | `RAPIDAPI_KEY` | Free tier (~10 req/day) |
| LLM scoring (Claude Haiku) | Ranking refinement | `ANTHROPIC_API_KEY` | ~$5–15/mo, optional |

Adzuna, JSearch, and LLM scoring are **off until you provide keys** — the tool runs free
out of the box on company boards + Remotive.

### RapidAPI / JSearch setup (optional)

To enable LinkedIn + Indeed + Glassdoor integration:

1. **Sign up free at [RapidAPI](https://rapidapi.com/)** and subscribe to JSearch (free tier = ~10 requests/day).
2. **Get your API key** from the RapidAPI dashboard (under your profile).
3. **Export the key** in your shell:
   ```bash
   export RAPIDAPI_KEY=your_rapidapi_key_here
   ```
4. **Add JSearch queries** to `config/criteria.yaml`:
   ```yaml
   jsearch_queries:
     - remote sailpoint engineer
     - remote iam engineer
   ```
5. **Optional: Filter consulting firms** that often masquerade as direct-hire:
   ```yaml
   consulting_firm_keywords:
     - teksystems
     - cognizant
     - infosys
     - accenture
     - deloitte
     - wipro
     - tcs
   ```

## Notifications

`--notify` sends a **desktop ping every run** (so you know the cron fired) and
**emails the digest only when there are new matches**. Email needs these env
vars (Gmail: use an App Password):

```bash
export SMTP_HOST=smtp.gmail.com SMTP_PORT=587
export SMTP_USER=you@gmail.com SMTP_PASS=your_app_password
export NOTIFY_EMAIL=you@gmail.com
```

## Scheduling (3×/day: 9am, 2pm, 9pm)

```cron
0 9,14,21 * * *  cd /path/to/jobpilot && /usr/bin/python3 -m jobpilot.cli run --notify >> jobpilot.log 2>&1
```

### cron vs. launchd (macOS laptops)

We currently use **cron**. Trade-off worth knowing:

- **cron** only fires if the Mac is **awake at the exact time** (9/2/9). If the
  laptop is asleep/off at 9am, that run is **skipped** — it does *not* catch up
  on wake. No jobs are lost, though: each run pulls the last 7 days, so the next
  run that fires still surfaces everything new (dedup prevents repeats). Practical
  effect: open the laptop by ~10am and the 2pm run delivers the morning's jobs.
- **launchd** (`StartCalendarInterval`) **runs missed jobs the moment the Mac
  wakes**, so you never miss a slot. More setup; no Full Disk Access prompt.

Decision: keeping cron for now since the laptop is usually on during the day.
Revisit launchd after a few weeks if missed morning runs become annoying.

## Status

- [x] Phase 1 — fetch → filter → dedup → rank → store → daily digest + notifications
- [x] Phase 2 — posting verification (direct employer, remote, salary, ATS)
- [x] Phase 3 — local dashboard: approve/skip, applied/interview/offer tracking
- [x] Phase 4 — resume tailoring on the Claude Pro plan (Claude Code CLI)
- [x] Phase 5 — assisted apply (browser fills, you submit)
- [ ] Later — drafted answers for free-text questions; Notion sync of applied jobs
