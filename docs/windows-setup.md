# Read Workday job sites from your Windows PC

Workday blocks most requests from GitHub's shared servers, so sites such as Wells Fargo,
Bank of America, Walmart, Comcast, Visa and Dell can't be read by the daily GitHub run.
Your own internet connection isn't blocked. This sets up a small daily task on your PC that
reads the ~50 Workday sites and pushes the results to the repo
(`data/local/workday.json`). The push starts the GitHub run, which uses them.

- **What runs on your PC:** only `scripts/windows/run_workday.ps1` from your own copy of
  this repo. GitHub never sends code to your computer.
- **What it does:** `git pull`, read the Workday sites (about 10 minutes, one site at a time
  with pauses), save one file, `git push`.
- **If your PC is off or asleep:** Windows wakes it to run the task when it can (usually
  only when plugged in). Otherwise the task runs as soon as the PC is back on. Until then
  the GitHub run reads Workday itself as before, and anything it can't read waits a day.

## One-time setup (about 15 minutes)

1. **Install Python 3.12** from https://www.python.org/downloads/windows/ — on the first
   installer screen tick **"Add python.exe to PATH"**.
2. **Install Git** from https://git-scm.com/download/win (the default options are fine; they
   include Git Credential Manager, which handles signing in to GitHub).
3. Open **PowerShell** (Start menu → type `PowerShell`) and run, one at a time:

   ```powershell
   cd $HOME
   git clone https://github.com/joshshraddha597/h1b-job-tracker.git
   cd h1b-job-tracker
   python -m pip install -r requirements.txt
   ```

4. Tell git who you are for these commits (any name; use GitHub's private no-reply email so
   your real address isn't published in the public repo; find it at
   https://github.com/settings/emails):

   ```powershell
   git config user.name "Your Name"
   git config user.email "<id>+<username>@users.noreply.github.com"
   ```

5. **Test it once by hand.** The first push opens a browser window to sign in to GitHub;
   approve it.

   ```powershell
   powershell -NoProfile -ExecutionPolicy Bypass -File scripts\windows\run_workday.ps1
   ```

   The first runs can take up to 2 hours: each site is read in full once, with pauses so Workday
   doesn't turn it away. After that it reads only each site's newest jobs (stopping at jobs it has
   already seen, plus one full read per site a week), which takes about 15–30 minutes.
   The last lines should say `Workday from this computer: NN of MM sites read` and `Done`.
   On GitHub, a new commit "Workday sites read from my computer …" appears, and the
   **Daily job check** run starts under the Actions tab.

6. **Schedule it daily** (default 6:45 AM your time; pick a time your PC is usually on):

   ```powershell
   powershell -ExecutionPolicy Bypass -File scripts\windows\install_task.ps1 -Time "6:45AM"
   ```

7. Recommended: **Settings → System → Power & battery → Screen and sleep**, and in
   **Control Panel → Power Options → Change plan settings → Change advanced power settings →
   Sleep → Allow wake timers**, set *Plugged in* to **Enable**.

## If the push fails ("Invalid username or token")

Windows has an old or wrong GitHub sign-in saved, so the sign-in window never opens.
Sign in as the account that owns the repo, or one with write access to it.

1. Forget the saved sign-in and make sure Git uses the sign-in helper:

   ```powershell
   "protocol=https`nhost=github.com`n" | git credential reject
   git config --global credential.helper manager
   ```

2. Push again. A GitHub sign-in window (or browser tab) should open; approve it:

   ```powershell
   git push
   ```

3. If no window opens, use a token instead. On GitHub: **Settings → Developer settings →
   Personal access tokens → Fine-grained tokens → Generate new token**. Pick *Only select
   repositories* → this repo, and under *Repository permissions* set **Contents: Read and
   write**. Set the expiry as long as you like (up to a year). Copy the token, then run
   `git push`: when asked, the username is your GitHub username and the password is the
   token. Windows remembers it, so the scheduled task can push on its own afterwards.

A failed push loses nothing: the commit stays on your PC and goes up with the next run.

## Sites that refuse programs

A few employers (Walmart, Comcast, Dell, Cummins, Netflix, Intuit at last check) put their
Workday job feed behind bot protection that turns away any program, even from a home
connection: the log shows them as `BLOCKED`. The tracker doesn't try to get around that.
It skips them for 7 days, then tries again, and the daily email keeps them on the
check-by-hand list. Sites that only say "too many requests" (429) are put off to the end of the run (the log says "busy (429); will retry at the end") and retried then with waits.

## Checking on it

- Last run's log: `scripts\windows\last_run.log` in the repo folder.
- Task status: Start menu → **Task Scheduler** → *Task Scheduler Library* → **H1B Workday reader**
  (shows the last run time and result).
- Each daily report's health line says how many Workday sites were read on your computer.

## Turning it off

```powershell
Unregister-ScheduledTask -TaskName "H1B Workday reader" -Confirm:$false
```
