# H-1B Job Tracker

Builds a list of companies that filed H-1B Labor Condition Applications (LCAs) in
FY2026, using the U.S. Department of Labor's OFLC disclosure files. Once a day it checks those companies' public job boards and
reports **new postings**.

```
DOL LCA Excel files ──extract──▶ data/companies.csv ──discover──▶ data/boards.json
                                                                       │
              reports/YYYY-MM-DD.md, Slack/email ◀──check (daily)──────┘
```

## 1. Get the data

Download the FY2026 LCA files from the DOL OFLC
[Performance Data page](https://www.dol.gov/agencies/eta/foreign-labor/performance)
into `data/raw/`. You only need the main file, `LCA_Disclosure_Data_FY2026_Q*.xlsx`. If the
Worksites or Appendix A files are in the folder too, they are skipped automatically
because they have no `EMPLOYER_NAME` column. These files are large, so `.gitignore` keeps them out of git.

## 2. Set up and extract companies

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python -m h1b_tracker extract
```

By default this keeps **Certified H-1B** LCAs, merges spelling variants such as `STRIPE INC` and
`Stripe, Inc.`, and writes `data/companies.csv` sorted by number of LCAs. The file includes
each company's most common H-1B job titles, its HQ, and its FEIN.

A full year has roughly 60k employers, and most of them are small. Narrow the list to the ones you care about:

```bash
# Only tech jobs (SOC 15-xxxx), employers with 5+ certified LCAs
python -m h1b_tracker extract --soc 15- --min-lcas 5

# Specific states
python -m h1b_tracker extract --states CA,WA,NY,TX --min-lcas 3
```

Options: `--status` (default `Certified`; pass `''` for all), `--visa` (default `H-1B`;
pass `''` to include E-3/H-1B1), `--soc`, `--states`, `--min-lcas`.

## 3. Find each company's job board

```bash
python -m h1b_tracker discover --top 2000      # top 2000 sponsors by LCA count
```

For each company, `discover` guesses board slugs from the name (`Scale AI, Inc.` →
`scaleai`, `scale-ai`, `scale`) and probes these public APIs, which need no keys:
**Greenhouse, Lever, Ashby, SmartRecruiters, Workable**. Results go to `data/boards.json`,
each with a `confidence`:

- `high`: the slug matches the full name and the board's own name agrees.
- `medium`: the match is partial.
- `low`: the board's name doesn't match, so it is probably a different company with the same word. Low matches are ignored by default.

Companies with no board found are probed again after 30 days.

**Fix or add matches by hand** in `config/overrides.json`. This is the only way to add
**Workday** sites, and you can also use it to switch off a wrong match:

```json
{
  "Capital One, N.A.": [{"ats": "workday", "url": "https://capitalone.wd12.myworkdayjobs.com/en-US/Capital_One"}],
  "Rippling People Center Inc.": [{"ats": "ashby", "slug": "rippling"}],
  "Wrong Match LLC": null
}
```

### Coverage, honestly

Startups and mid-size tech companies are mostly on Greenhouse, Lever or Ashby, and discovery finds them well.
The biggest H-1B filers (Amazon, Google, Microsoft, Meta, Apple, and the IT consultancies like
Infosys, TCS and Cognizant) run their own career sites. Those aren't covered automatically. Workday
companies work once you add the URL to `overrides.json`. Check `data/boards.json` for
companies marked `not_found` that matter to you.

## 4. Check for new jobs

```bash
python -m h1b_tracker check
```

- The **first time a board is checked**, its current jobs are saved as a baseline and are not
  reported. After that, any job ID not seen before counts as **new**.
- Output:
  - `reports/YYYY-MM-DD.md` and `reports/latest.md`: new jobs grouped by company, with LCA counts.
  - `data/new_jobs_latest.csv` and `data/new_jobs_history.csv`.
  - `data/seen_jobs.json`: the state.
- Filters live in `config/settings.json` (case-insensitive, whole-word):

```json
"filters": {
  "us_only": true,
  "title_include": ["software", "data", "machine learning", "analyst"],
  "title_exclude": ["intern", "senior staff", "principal"],
  "location_include": [],
  "location_exclude": []
}
```

The filters only decide what gets reported. Every job is still recorded, so widening a filter later
won't flood you with old postings.

## 5. Run it daily on GitHub Actions

`.github/workflows/daily.yml` runs `python -m h1b_tracker daily` at 13:17 UTC every day. It
probes up to 300 more not-yet-discovered companies, checks all known boards, and commits
the report and state back to the repo. You can also start it from the **Actions** tab
(workflow_dispatch) with a bigger discovery batch.

Setup:

1. Run `extract` locally and commit `data/companies.csv`. Optionally run `discover` locally to get a head start.
2. Push to GitHub. Actions has write permission for its own commits through `permissions: contents: write`.
3. Optional notifications go in **Settings → Secrets and variables → Actions**:
   - Slack: `SLACK_WEBHOOK_URL`
   - Email: `SMTP_HOST`, `SMTP_PORT` (587), `SMTP_USER`, `SMTP_PASSWORD`, `EMAIL_TO`. For Gmail, use an App Password and set `SMTP_HOST=smtp.gmail.com`.

You can also skip the notifications and **Watch** the repo, or read `reports/latest.md`.

## Commands

| Command | What it does |
|---|---|
| `extract [files…]` | Excel/CSV → `data/companies.csv` |
| `discover [--top N] [--limit N]` | Find boards → `data/boards.json` |
| `check [--no-notify]` | Fetch jobs, diff, write the report, notify |
| `daily [--discover-batch N]` | `discover` a batch, then `check` (used by CI) |

## Tests

```bash
pip install pytest && python -m pytest -q
```
