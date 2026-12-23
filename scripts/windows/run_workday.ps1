# Daily job for your Windows PC: read the Workday job sites from your own internet
# connection and push the result (data/local/workday.json) to GitHub.
# The scheduled task created by install_task.ps1 runs this. You can also run it by hand:
#   powershell -NoProfile -ExecutionPolicy Bypass -File scripts\windows\run_workday.ps1
$ErrorActionPreference = "Continue"  # git prints progress on stderr; exit codes are checked below
# Output of git and python is turned into plain text so the transcript (last_run.log) records it
# and Windows PowerShell 5 does not show their progress messages as red errors.
$repo = Resolve-Path (Join-Path $PSScriptRoot "..\..")
Set-Location $repo
$log = Join-Path $PSScriptRoot "last_run.log"
Start-Transcript -Path $log -Force | Out-Null
try {
    $python = (Get-Command python -ErrorAction SilentlyContinue).Source
    if (-not $python) { $python = (Get-Command py).Source }

    Write-Output "Start $(Get-Date)"
    # Some installers (e.g. PostgreSQL) leave certificate settings pointing to a missing file,
    # which breaks every HTTPS request from pip and Python. Ignore those for this run.
    foreach ($v in "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "SSL_CERT_FILE", "PIP_CERT") {
        $p = [Environment]::GetEnvironmentVariable($v)
        if ($p -and -not (Test-Path $p)) {
            Write-Output "Ignoring $v ($p does not exist)"
            Remove-Item "Env:$v"
        }
    }
    git pull --rebase --autostash 2>&1 | ForEach-Object { "$_" }
    if ($LASTEXITCODE -ne 0) { throw "git pull failed" }

    & $python -m pip install --quiet -r requirements.txt 2>&1 | ForEach-Object { "$_" }
    & $python -m h1b_tracker workday-local 2>&1 | ForEach-Object { "$_" }
    if ($LASTEXITCODE -ne 0) { throw "workday-local failed" }

    git add data/local/workday.json
    git diff --cached --quiet
    if ($LASTEXITCODE -ne 0) {
        git commit -m "Workday sites read from my computer $(Get-Date -Format yyyy-MM-dd)" 2>&1 | ForEach-Object { "$_" }
        for ($i = 1; $i -le 4; $i++) {
            git pull --rebase --autostash 2>&1 | ForEach-Object { "$_" }
            git push 2>&1 | ForEach-Object { "$_" }
            if ($LASTEXITCODE -eq 0) { break }
            Start-Sleep -Seconds (15 * $i)
        }
        if ($LASTEXITCODE -ne 0) { throw "git push failed" }
    }
    Write-Output "Done $(Get-Date)"
}
catch {
    Write-Output "FAILED: $_"
}
finally {
    Stop-Transcript | Out-Null
}
