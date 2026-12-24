# LinkedIn Job Referral Message Tool

A Python application for safely managing and sending **personalized job referral messages** to your LinkedIn connections — via a **local web dashboard** (`app.py`) or **CLI** (`cli.py`).

## Features

- **Zero required dependencies for core use** — Dashboard, CLI, SQLite tracking, CSV import, dry-run validation, and assisted Copy & Open mode run on standard Python 3.10+.
- **Supports both personalization styles**:
  - **Shared draft template** with placeholders (`{first_name}`, `{company}`, `{target_role}`, `{job_link}`, `{custom_note|fallback}`, or `{{double_brace}}` style), including nested fallbacks.
  - **Per-row pre-written messages** via a `Custom Message` / `Message` column (automatically prioritized when present).
- **Direct LinkedIn export support** — Automatically skips the `Notes:` preamble in LinkedIn's official `Connections.csv` and preserves any extra custom columns as template placeholders.
- **Three sending modes**:
  1. **`dry_run`** (default): Previews every personalized message and flags missing/unresolved placeholders.
  2. **`assisted`**: Copies each personalized message to your clipboard and opens the connection's LinkedIn profile so you click Send manually (zero automation-ban risk).
  3. **`playwright`** (optional): Persistent Chromium session automation (log in manually once — no password stored anywhere), per-message review confirmation, draft-only mode, randomized delays, daily send cap, and debug screenshots on errors.
- **SQLite duplicate protection & audit log** — Persists every contact, status (`pending`, `drafted`, `sent`, `skipped`, `failed`), timestamp, and CSV export report.

## Quick Start (Web Dashboard)

```powershell
python app.py
```

This opens **http://127.0.0.1:8765/** in your browser:

1. Click **Load Sample** to try it immediately, or **Import CSV / XLSX** with your connections list.
2. Open the **Message Draft** tab, paste your drafted personalized message, and check the live preview.
3. Click **Dry-Run Validate** on the **Outreach Queue** tab to ensure no placeholders are missing.
4. Use **Copy & Open** on each row for safe manual sending, or configure **Playwright** in **Settings & Safety**.

## Optional Packages

```powershell
# For browser automation (Playwright mode)
pip install playwright
playwright install chromium

# For Excel (.xlsx) import support
pip install openpyxl

# For cross-platform clipboard support (Windows also has built-in PowerShell/clip fallback)
pip install pyperclip
```

## CLI Usage

```powershell
# 1. Create config.json and SQLite DB
python cli.py init

# 2. Import your LinkedIn Connections.csv or custom CSV/XLSX
python cli.py import samples/connections_sample.csv

# 3. Load your personalized referral message draft
python cli.py template --file samples/referral_message.txt

# 4. Preview rendered messages
python cli.py preview --limit 5

# 5. Validate all pending contacts safely (dry run)
python cli.py run --mode dry_run

# 6. Assisted mode (copies message, opens LinkedIn profile, prompts you)
python cli.py run --mode assisted

# 7. Playwright mode (one-time manual login, then send with confirmation & daily cap)
python cli.py login
python cli.py run --mode playwright --limit 10

# Check status / reset failed / export CSV report
python cli.py status
python cli.py reset --from-status failed
python cli.py export data/referral_report.csv
```

## Exporting Your LinkedIn Connections

1. On LinkedIn, go to **Settings & Privacy → Data privacy → Get a copy of your data**.
2. Select **Connections** and request the archive.
3. Download `Connections.csv` and import it directly — the tool automatically skips LinkedIn's header notes and maps columns (`First Name`, `Last Name`, `URL`, `Company`, `Position`, `Email Address`, `Connected On`).
4. Optionally add `Target Role`, `Job Link`, `Custom Note`, or `Custom Message` columns for extra personalization.

## Placeholder Syntax

| Syntax | Behavior |
|---|---|
| `{first_name}` | Replaced with contact's first name; blocks sending if empty |
| `{greeting_name}` | Cleaned first name for greetings (strips prefixes like `Er.`, `Dr.`, `Adv.` and fixes `ALL CAPS` while keeping names like `Erik`/`Drew` intact) |
| `{company}` | Contact's company |
| `{target_role\|Software Engineer}` | Uses `target_role`, otherwise falls back to `Software Engineer` |
| `{custom_note\|I admire your work at {company}.}` | Nested fallback supported |
| `{{role}}` | Jinja-style double braces also supported (`role` aliases `target_role`, then `position`) |
| `{any_extra_column}` | Any extra column from your CSV/XLSX works automatically in `snake_case` |

## Troubleshooting (Playwright)

### `LinkedIn requires login or manual verification`
Playwright uses its own isolated browser profile (`data/browser_profile/`), so it does **not** share cookies with your regular Chrome browser.

1. Make sure no Playwright batch is running, then run this in the same terminal/environment you use for `python app.py`:
   ```powershell
   python cli.py login
   ```
2. A visible Chrome window will open at `https://www.linkedin.com/login`. **Sign in manually** and complete any 2FA / verification check until your LinkedIn **Feed** (`linkedin.com/feed/`) loads.
3. Return to the terminal and **press Enter** so the browser closes cleanly and saves your session in `data/browser_profile/`.
4. Retry **Run Playwright Batch** in the dashboard (or `python cli.py run --mode playwright --limit 5`).

**Tips:**
- Prefer `python cli.py login` over the dashboard's **Open LinkedIn Login Window** button, which currently keeps the profile open for up to 5 minutes (`timeout=300`) and can block a batch run started right afterward.
- Keep **Headless browser** unchecked in **Settings & Safety** (`"headless": false` in `config.json`).
- If you still hit the error after signing in, confirm you landed on `linkedin.com/feed/` (not `/login` or `/checkpoint/`) and that `python cli.py login` and `python app.py` are run from the same directory and Python environment.
- For zero login/session setup (and zero automation risk), use **Copy & Open** (`assisted` mode) in the dashboard instead.

### `Executable doesn't exist` (Chromium not downloaded)
The app automatically falls back in order: **Playwright Chromium → system Google Chrome (`chrome`) → system Microsoft Edge (`msedge`)**. If you still want Playwright's bundled Chromium, run this in the same Python environment used for `app.py`:
```powershell
python -m playwright install chromium
```

### `Missing fields: company` when importing LinkedIn's basic `Connections.csv`
Some LinkedIn exports only include `First Name`, `Last Name`, `URL`, and `Connected On`. Use a template that only relies on `{greeting_name}` or `{first_name}` — see `samples/referral_message_connections.txt`:
```powershell
python cli.py template --file samples/referral_message_connections.txt
```

## Safety & Responsible Use

- Keep your daily limit conservative (e.g., **10–20/day**) and use randomized delays.
- Never share or commit `config.json`, `data/referrals.db`, or `data/browser_profile/` (all are in `.gitignore`).
- Automated LinkedIn usage may violate LinkedIn's Terms of Service and carry account restriction risk. **Assisted mode (`Copy & Open`)** avoids automation entirely.
- If LinkedIn shows a login screen, MFA, or verification checkpoint, the tool stops immediately so you can handle it manually.

## Running Tests

```powershell
python -m unittest discover -s tests -v
```
