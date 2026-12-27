# Daily tailored resumes (runs on your PC)

Each morning, after the GitHub run (about 7:20 AM Central), a Claude task on your PC makes a
tailored resume for each of the day's best jobs and saves it to Google Drive. You apply
yourself (Simplify helps fill the forms) and mark what you applied to in the tracker.

Nothing personal goes in this public repo: your profile and the working files are in
`data/local/apply/` (git-ignored), and the resumes and tracker are in your Google Drive.

## One-time setup

1. Install **Google Drive for desktop** and sign in. It shows My Drive as a drive letter
   (usually `G:\My Drive`). If yours is somewhere else, create `data/local/apply/settings.json`
   with `{"drive_dir": "D:\\My Drive"}` (your path, with doubled backslashes).
2. In the repo folder: `git pull`, then `python -m pip install -r requirements.txt`.
3. Copy `config/apply_profile.example.json` to `data/local/apply/profile.json` and fill in the
   name, email, phone, location and links that go at the top of every resume.
4. In the Claude desktop app, open the Code tab, then Scheduled, then New task (Local). Name it
   `h1b-resumes`, pick the `h1b-job-tracker` folder, turn on **Only on this computer**, set a
   daily schedule (Edit, then Custom `0 9 * * *` for 9 AM) and permission mode **Accept edits**.
   Instructions: *Follow docs/apply-task.md for today.*
5. Click **Run now** once while at the PC and choose "always allow" for the commands it runs.

## Each day (what the task does)

1. In the repo folder run `git pull`, then `python -m h1b_tracker apply-queue`. It prints the
   jobs and writes `data/local/apply/<today>/queue.json`.
2. For every job in `queue.json` with `"has_text": true`, start the **resume-tailor** agent with
   its `job_file` and `content_file` paths. Start up to 5 at a time and wait for them. Each one
   starts fresh, so the day doesn't get more expensive as it goes. Do not read the job files or
   the experience bank yourself.
3. Run `python -m h1b_tracker apply-build`. It makes a PDF and a Word file for each job in
   `My Drive\H1B applications\<today>\`, writes `index.md` there, and updates
   `My Drive\H1B applications\Applications tracker.xlsx`.
4. Reply with the build's summary lines. Nothing else is needed.

If a helper fails, the job's status is "tailoring failed" and it is queued again tomorrow.

## Your part

- Open `index.md` or the tracker, apply on the job link with the matching resume.
- In the tracker, change Status to **applied** (or **skip**, or anything else you like, such as
  interview). Jobs you have marked are never queued again; "resume ready" jobs you haven't
  marked stay as they are.
- The Word file opens in Google Docs for edits; save a new PDF from there if you change it.

## Statuses the code sets

| Status | Meaning |
|---|---|
| resume ready | PDF and Word files are in that day's folder |
| tailoring failed | the helper wrote nothing usable; queued again tomorrow |
| no job text | the job page couldn't be read; tailor by hand from the link |
| queued | picked today, not finished; queued again tomorrow |
