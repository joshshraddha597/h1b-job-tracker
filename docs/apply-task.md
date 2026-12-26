# Daily apply task (runs on your PC)

This is the step-by-step a Claude session on your PC follows each morning, after the Workday
reader (6:45 AM) and the GitHub run (about 7:20 AM Central). It applies on each company's own
website in your Chrome, using Claude in Chrome and the Simplify extension.

Your answers, the record of where you applied and the resumes never go in this public repo:
answers and the record live in `data/local/apply/` (git-ignored) and resumes in your private
Google Drive.

## One-time setup

1. Claude desktop app on the PC, with **Claude in Chrome** turned on and the **Google Drive** and
   **Gmail** connectors connected.
2. Simplify extension in that Chrome, with your profile filled in.
3. Copy `config/apply_answers.example.json` to `data/local/apply/answers.json` and fill it in.
4. Optional: no need to stay signed in to career sites. Many (Greenhouse, Lever, Ashby) take
   applications without an account. Sites that ask you to sign in or make an account (most
   Workday sites) come back as pending with "needs sign-in" or "needs your account", and you
   finish those yourself from the summary's links. Saving those passwords in Chrome's password
   manager makes that quick.
5. In the Claude desktop app, schedule a daily task at 9:00 AM in the `h1b-job-tracker` folder
   with the prompt: *Follow docs/apply-task.md for today.*

## Each day

1. **Queue.** In the repo folder run `git pull`, then `python -m h1b_tracker apply-queue`.
   Read `data/local/apply/<today>/queue.json`: its `mode` (review or submit), `earliest_start`,
   `drive_folder` and the jobs, best first. Load `data/local/apply/answers.json`.
2. **For each job in order** (stop starting new ones at 5:00 PM; the rest come back tomorrow):
   1. Open the job's `url` in a new Chrome tab. If the page is gone or the job is closed:
      `apply-record <job_id> skipped --company-key <key> --reason "dead link"`.
      If the page says no sponsorship, US citizens only or a clearance is required: skipped with
      that reason.
   2. **Tailor the resume** with the shraddha-experience-bank skill against the job description
      on the page: true facts only, reordered and reworded to match the job's skills. Save the PDF
      on this computer as `data/local/apply/<today>/<resume>.pdf` (that copy is what gets
      uploaded), then put it in Google Drive as `<drive_folder>/<resume>.pdf` and as an editable
      Google Doc with the same name.
   3. Click Apply. If the site asks you to sign in: pending, reason "needs sign-in" (unless
      Chrome is already signed in to it). If it needs a new account, an email code or a CAPTCHA:
      pending, with that as the reason. Never type a password and never try to get past it. Move
      on quickly: a sign-in page should cost under a minute.
   4. Let Simplify autofill. Then check every field against the resume and `answers.json`, put
      `earliest_start` in start-date fields, and upload the local tailored PDF in place of any
      resume Simplify attached.
   5. A required question with no answer in `answers.json` or the resume: pending, with the
      question as the reason. Never guess, and never answer a legal attestation differently from
      `answers.json`.
   6. **Review mode:** stop before Submit, leave the tab open, record `review`.
      **Submit mode:** press Submit, wait for the confirmation page, record `applied`. If there is
      no confirmation, record pending with "no confirmation shown".
   7. Record with the Drive links:
      `python -m h1b_tracker apply-record <job_id> <status> --company-key <key> --reason "..." --resume-pdf <link> --resume-doc <link>`
3. **End of day.** Run `python -m h1b_tracker apply-summary`. Add its rows to the Google Sheet
   `H1B applications tracker` in Drive (one row per job: date, status, company, role, link,
   reason, resume links) and email the summary to yourself with Gmail, subject
   `Applications <date>: N applied, M pending`.

## Statuses

| Status | Meaning |
|---|---|
| applied | Submitted, confirmation seen |
| review | Filled, stopped before Submit (review mode): press Submit yourself |
| pending | Needs you: account, CAPTCHA, unknown question, no confirmation |
| skipped | Dead link, closed, red flag on the page, duplicate |
| not_reached | The day ran out; queued again tomorrow |

The first 7 days are review mode. To change it, edit `data/local/apply/settings.json`:
`{"mode": "review"}` or `{"mode": "submit"}`, or a later `"review_until"` date.
