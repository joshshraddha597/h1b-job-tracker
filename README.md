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
`Stripe, Inc.`, and writes two files:

- **`data/companies.csv`**: one row per employer, sorted by number of LCAs. Columns:
  - LCA count
  - median, min and max offered salary (annualized from `WAGE_RATE_OF_PAY_FROM`)
  - wage-level mix, e.g. `I:2501 II:6458 III:1839 IV:2136`
  - top sponsored job titles with counts
  - top worksites, HQ, NAICS code and FEIN
- **`data/company_roles.csv`**: one row per employer and job title. Columns:
  - LCA count
  - median, min and max salary
  - most common wage level and the full level mix
  - top worksite cities

  Use this file to see which roles a company actually sponsors, and at what level and pay.

Wage levels come from `PW_WAGE_LEVEL`: **I** = entry, **II** = qualified, **III** = experienced, **IV** = fully competent.
Salaries are the offered wage at the primary worksite. Implausible values (under $15k or over $2M a year) are dropped.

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
**Greenhouse, Lever, Ashby, SmartRecruiters**. Workable rate-limits bulk lookups, so Workable boards are found only through the Google search step. Results go to `data/boards.json`,
each with a `confidence`:

- `high`: the slug matches the full name and the board's own name agrees.
- `medium`: the match is partial.
- `low`: the board's name doesn't match, so it is probably a different company with the same word. Low matches are ignored by default.

Companies with no board found are probed again after 30 days.

### Company-website step (free, on by default)

For companies still without a board, the daily run visits up to 1,500 company websites, most relevant sponsors first. For each one it:

1. Guesses the domain from the name.
2. Confirms the page title contains a distinctive word from the company name, and rejects parked or for-sale domains.
3. Follows the Careers/Jobs link.
4. Picks up any Greenhouse, Lever, Ashby, SmartRecruiters, Workable, Workday or Oracle board linked there, and verifies it.

Other hiring platforms it sees (iCIMS, Taleo, SuccessFactors, and so on) are recorded, and `reports/coverage.md` counts them. That shows which fetchers are worth building next.
It honours robots.txt, identifies itself as `h1b-job-tracker`, and makes a few requests per company.
Each company gets at most 60 seconds (each page at most 20). A company that runs out of time is retried on the next run; after a second time-out it is marked checked, so one slow site can't hold up the rest. The step also stops at its overall time budget, and its result never fails the daily run: the job check that runs before it is what matters.
Run it by hand with `python -m h1b_tracker discover-sites --limit 800`. `python -m h1b_tracker coverage` prints the summary.

### Headless-browser step (free, on by default)

Many careers pages build their job list with JavaScript, so a plain download shows no job-board
link. For the top 500 sponsors of roles like yours that still aren't read automatically, the
daily run opens the careers page (or home page) in a headless Chromium, once per company, and
watches which addresses the page calls and which links and frames it shows.

- A readable board it finds (Greenhouse, Lever, Ashby, SmartRecruiters, Workable, Workday,
  Oracle) is verified and checked from the next day.
- Other platforms are recorded in `boards.json` (`platform_urls`, with a sample address) and
  counted in `reports/coverage.md`: iCIMS, Phenom, Avature, Taleo, SuccessFactors, and the
  staffing-firm systems JobDiva, Ceipal, Bullhorn, Zoho Recruit, JazzHR, Breezy and others.
  These counts decide which readers get built next.
- It honours robots.txt, identifies itself as `h1b-job-tracker`, skips images, fonts and video,
  opens at most two pages per company, and rechecks a company after 60 days.

Run it by hand with `pip install playwright && python -m playwright install chromium`, then
`python -m h1b_tracker detect-platforms --minutes 20`.

### Readers for platforms on company domains

Some hiring platforms run on the company's own domain, so they can't be found from the
company name. After the browser step identifies them, these readers take over:

- **Phenom** (U.S. Bank, Fiserv, Truist, Thermo Fisher, ...): the site's own job-search data.
- **Avature** (Bloomberg, ...): the site's search pages.
- **Job sitemap + JobPosting**: any site whose sitemap lists its job pages (Nike, Radancy sites
  such as Moody's, and many others). New job pages are opened to read the schema.org
  JobPosting block (title, location, date, description).

All of them honour robots.txt (Moody's job *search*, for example, is disallowed, so only its
sitemap is used) and are verified before a company is switched to them.

### Google search step (optional, paid)

Name-guessing can't find **Workday** sites, or boards whose slug differs from the legal name.
With a search API key set, discovery also searches Google for `"<company>" careers jobs` for
companies still unplaced, biggest sponsors first. From the results it picks out links to
Greenhouse, Lever, Ashby, SmartRecruiters, Workable or **Workday** boards and verifies each
one before using it. When none turns up, the company's own careers page is saved as
`careers_url` in `boards.json` for reference.

Set **one** of these, locally as environment variables or as GitHub Actions secrets:

| Provider | Variables | Notes |
|---|---|---|
| [Serper.dev](https://serper.dev) | `SERPER_API_KEY` | Real Google results; has a free tier |
| Google Programmable Search | `GOOGLE_CSE_KEY`, `GOOGLE_CSE_ID` | Google has been restricting this API for new sign-ups. Use it if you already have access |

The daily run makes at most 80 searches (`--search-limit`), and doesn't search the same company again for 90 days.
The step uses a search API rather than driving a browser on google.com. Scripted Google browsing gets
CAPTCHAs within a few queries, always from cloud and CI machines, and it is against Google's terms.

**Fix or add matches by hand** in `config/overrides.json`. This is the only way to add
**Workday** sites, and you can also use it to switch off a wrong match:

```json
{
  "Capital One, N.A.": [{"ats": "workday", "url": "https://capitalone.wd12.myworkdayjobs.com/en-US/Capital_One"}],
  "Rippling People Center Inc.": [{"ats": "ashby", "slug": "rippling"}],
  "Wrong Match LLC": null
}
```

### Big H-1B filers with their own career sites

`config/big_employers.json` lists the biggest filers and how to read their career sites:

| Platform | Companies |
|---|---|
| Custom fetchers | **Amazon** (all Amazon entities), **Google**, **Apple** |
| Eightfold | **Microsoft**, **Qualcomm** |
| Oracle Recruiting Cloud | **Oracle** |
| Workday | NVIDIA, Walmart, Fidelity, Salesforce, Intel, Adobe, Capital One, Citi, PayPal, HPE, GM, CVS, Accenture, PwC, Morgan Stanley, Cisco, Intuit, Cummins |

Workday lists each site's newest jobs first, so the daily read stops after two pages in a row of jobs already seen (usually 1–3 pages instead of up to 100), which keeps it under Workday's request limit. Each site still gets one full read a week, on a weekday fixed per site. Every read, including the first, also stops at a page holding only jobs "Posted 30+ Days Ago", since those are never new.

- Once a week, `verify-big` tests each candidate site and keeps the first one that returns jobs (in `data/big_boards.json`).
- A site that worked before stays in use, but is marked `failing` if its check fails, instead of quietly going silent.
- These sites hold thousands of jobs, so each day only the newest postings are read (`max_jobs`). That's enough to catch anything posted since yesterday.

Not covered: Meta, Cognizant, EY, Infosys, TCS, Deloitte, Tesla, Goldman Sachs, IBM, Wipro, HCL, Capgemini, Uber and JPMorgan. Their career sites have no feed this tool can read without disguising itself as a browser, which it doesn't do. Every report lists them so the gap stays visible.

The custom fetchers use the same public endpoints each career site's own pages call, at low volume. They identify themselves honestly (`h1b-job-tracker` user agent) and back off when a site answers 429. These endpoints are unofficial and can change. When one does, verification marks it failing, and the fetcher in `h1b_tracker/ats.py` needs an update.

Beyond the biggest filers, `config/big_employers.json` also lists the job sites of 40 more of the top sponsors of roles like yours. They were found by a one-time web search: 22 Workday, 4 Oracle, 3 Eightfold and 4 Greenhouse/SmartRecruiters sites, plus 7 on platforms without a reader yet (iCIMS, Avature, Taleo). Each site is tested on the daily run. To add a company yourself, append an entry in the same format; a wrong address only shows up as "failing" in the watchlist.

### Coverage, honestly

From the FY2026 data, name-guessing alone found boards for 209 of the top 3,000 sponsors,
with about 24,000 open jobs between them. That was with only Greenhouse, Lever and Ashby reachable; the full run also tries SmartRecruiters.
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
  - `reports/YYYY-MM-DD.md` and `reports/latest.md`: new jobs in two sections, **Direct
    employers** and **Staffing & consulting**, each **ranked by fit score**, best first; then a
    collapsed list of jobs dropped for red flags.
  - `data/new_jobs_latest.csv`, `data/new_jobs_history.csv` and `data/dropped_jobs_history.csv`.
  - `data/seen_jobs.json`: the state.
- **Retention:** the daily reports and history rows are kept for `keep_days` (7) days, set in
  `config/settings.json`. Older rows become counts per company and job title in
  `data/job_stats.csv` (found, dropped, first/last seen). `reports/stats.md` shows the
  top 50 companies.
- To leave an employer out entirely (not searched, reported, listed or queued for resumes), add it to `exclude_companies` in `config/settings.json`, e.g. `["Microsoft", "Oracle"]`. Employers that only use Oracle's hiring software (such as JPMorgan) are still searched.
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

### Personal role filter (`config/profile.json`)

When the profile is enabled, the daily report and alerts show every new job whose **title fits**. A fitting title matches `title_include` (software, backend, full-stack, data, integration, ML/GenAI and forward-deployed engineering, plus consulting titles such as Programmer Analyst and Technology Lead), or has a word from `title_include_if_tech` (consultant, associate) together with a tech word ("Java Consultant", "Senior Associate – Data Engineering", but not "Sales Associate"), and avoids `title_exclude` (interns and new grads, principal and director roles, managers, security-clearance roles, and hardware/firmware). The job must also be at any company that filed H-1B LCAs in FY2026.

To show only companies that sponsored roles *like yours* (a matching SOC occupation plus a matching job title, taken from `data/company_roles.csv`), set `"require_relevant_sponsor": true`. It is off by default: on a sample of 100 boards it removed about 6% of relevant jobs. A company's record of sponsoring similar roles still raises the fit score.

Each company in the report shows how many similar roles it sponsored, with their median salary and wage levels. Discovery also probes these companies first.
Set `"enabled": false` to fall back to the plain filters in `settings.json`.

### Watchlist: the top 500 sponsors of roles like yours

`reports/watchlist.md` ranks the companies that sponsored the most roles like yours.

- **Searched automatically:** companies whose job board the tracker can read.
- **Check by hand:** everyone else. Each row says why the company isn't automatic and links the company's own careers site: its known careers page, else a job board the tracker found (e.g. a Workday site it can't read daily), else its website, else a web search for its careers page.

### Direct employers and staffing & consulting firms

Every LCA says whether the worker will be placed at another company's site. A company that
does this for 5% or more of its filings, or is registered as a staffing agency, is labelled
**staffing & consulting** (Cognizant, TCS, Compunnel, Randstad, Kforce, IBM, Deloitte…);
everyone else is a **direct employer** (Google, Meta, Capital One, McKinsey…). The share is the
`client_placement_pct` column of `data/companies.csv`. The report and watchlist show both
groups separately, since staffing roles are often contract or client placements. To correct a
label, add the employer name to `config/company_types.json`.

Change `search_keywords` and `watchlist_size` in `config/profile.json`. A company moves to the automatic list once its job board is found, or once you add its board URL to `config/overrides.json`.

### Red flags and fit score

Each job that passes the filters is read in full, so the description text can be checked.
Lever, Ashby, Amazon, Apple and Google include the description in the job list. Greenhouse,
SmartRecruiters, Workday, Oracle, Microsoft/Eightfold and Workable need one extra request
per job, and only these few new jobs are fetched.

- **Red flags (dropped):** "no sponsorship" (unable to sponsor, no visa sponsorship, must work without current or future sponsorship). "US citizens only" (must be a U.S. citizen, citizens or green card holders, U.S. person/ITAR). "Security clearance" (active/obtain clearance, TS/SCI, polygraph).
  - Text like "we sponsor H-1B" or "no clearance required" is not flagged.
  - Dropped jobs appear in a collapsed section, with the sentence that triggered the drop. Set `"drop_red_flags": false` to keep them.
- **Fit score (0–100), from `config/profile.json`:**
  - `skills` found in the title or description: 5 points each, up to 45.
  - Title in `focus_titles`: 20 points (other matching titles get 10).
  - Seniority: Senior/II/III 10, mid 7, Staff 4, junior 3.
  - Company's record of sponsoring roles like yours: up to 15.
  - `preferred_locations`: 5.
  - Posting says it sponsors visas: 5.
- If a description can't be read, the job is kept and marked "red flags not checked".

## 5. Run it daily on GitHub Actions

`.github/workflows/daily.yml` runs every day at 13:17 UTC (and right after your PC pushes its
Workday results, see below). In order, each step's results committed back to the repo:

1. **Check for new jobs** (the point of the run): every known board, the report, the email.
2. **Extend coverage** (optional, 60 minutes): name-guessing and the company-website step.
3. **Find job platforms** (optional, 30 minutes): platform readers, the headless browser, then
   the readers again for what the browser found.

Steps 2 and 3 can never fail the run: a problem there shows as a warning. Start a run any time
from the **Actions** tab.

### Daily email

One email each morning: new jobs in two sections (direct employers, staffing & consulting),
best fit first, with the skills found and each company's H-1B record; how many were dropped for
red flags; the top 10 companies to **check by hand** with links to their careers
sites; and a health line (boards checked, failures, Workday from your PC). A quiet day still
sends one short email, so you know it ran. A second run on the same day emails only if it
found more jobs.

To turn it on with Gmail:

1. Turn on 2-Step Verification for your Google account, then create an **app password** at
   https://myaccount.google.com/apppasswords (name it e.g. "h1b tracker"). Copy the 16-letter password.
2. In the repo on GitHub: **Settings → Secrets and variables → Actions → New repository secret**.
   Add these five:

   | Name | Value |
   |---|---|
   | `SMTP_HOST` | `smtp.gmail.com` |
   | `SMTP_PORT` | `587` |
   | `SMTP_USER` | your Gmail address |
   | `SMTP_PASSWORD` | the app password |
   | `EMAIL_TO` | where to send it (can be the same address) |

Secrets stay private even though the repo is public, and the address never appears in logs.
Optional: Slack (`SLACK_WEBHOOK_URL`) and the paid Google search step (`SERPER_API_KEY`, or
`GOOGLE_CSE_KEY` + `GOOGLE_CSE_ID`).

### Workday sites from your own computer

Workday turns away many requests from GitHub's servers, so sites like Wells Fargo, Bank of
America, Walmart and Comcast are read by a small daily task on your Windows PC instead.
Setup takes about 15 minutes: see **[docs/windows-setup.md](docs/windows-setup.md)**. Without it,
those sites are simply skipped (the report says so).

### Tailored resumes on your own computer

Each morning a Claude task on your PC picks up to 30 of the week's new jobs with fit 50+, best first. A fresh helper per job tailors your resume from the experience bank, and the code saves a PDF and a Word file per job to Google Drive (`H1B applications/<date>/`), plus a tracker spreadsheet where you mark what you applied to. Steps are in [docs/apply-task.md](docs/apply-task.md). Your profile, resumes and tracker stay on your PC and in your private Drive, never in this repo. The daily run keeps the text of fit-50+ jobs in `data/job_text/` (public job postings, kept 7 days) so the PC doesn't need a browser.

## Commands

| Command | What it does |
|---|---|
| `extract [files…]` | Excel/CSV → `data/companies.csv` |
| `discover [--top N] [--limit N] [--search-limit N]` | Find boards → `data/boards.json` |
| `verify-big [--force]` | Test the big employers' career sites |
| `detect-platforms [--minutes N] [--top N]` | Platform readers + headless-browser detection (needs playwright) |
| `workday-local [--pause S]` | On your PC: read Workday sites into `data/local/workday.json` |
| `apply-queue [--min-fit 50] [--max 30]` | On your PC: pick today's jobs for tailored resumes |
| `apply-build` | On your PC: make the resume files in Drive and update the tracker |
| `check [--no-notify]` | Fetch jobs, diff, write the report, notify |
| `daily [--discover-batch N]` | `discover` a batch, then `check` (used by CI) |

## Tests

```bash
pip install pytest && python -m pytest -q
```
