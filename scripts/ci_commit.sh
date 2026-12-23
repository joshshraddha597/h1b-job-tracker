#!/usr/bin/env bash
# Commit the run's generated files (data/, reports/) and push, used by the daily workflow.
# If someone pushed meanwhile (code changes, or your PC's Workday file), rebase onto it; for
# conflicts in generated files keep this run's version (-X theirs = the commit being replayed),
# since it was produced from the newest data. Retries a few times if the push races.
set -u
msg="$1"
git config user.name "github-actions[bot]"
git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
git add data reports
git diff --cached --quiet && { echo "Nothing to commit"; exit 0; }
git commit -q -m "$msg"
for i in 1 2 3 4; do
  if git pull -q --rebase -X theirs --autostash && git push -q; then
    echo "Pushed: $msg"
    exit 0
  fi
  git rebase --abort 2>/dev/null || true
  sleep $((i * 10))
done
echo "Could not push after 4 tries" >&2
exit 1
