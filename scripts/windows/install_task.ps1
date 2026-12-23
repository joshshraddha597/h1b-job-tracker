# Creates the Windows scheduled task "H1B Workday reader" that runs run_workday.ps1 daily.
# Run once, from the repo folder, in a normal (not admin) PowerShell window:
#   powershell -ExecutionPolicy Bypass -File scripts\windows\install_task.ps1
# Optional: -Time "6:30AM"   (your local time; default 6:45 AM)
# To remove it later:  Unregister-ScheduledTask -TaskName "H1B Workday reader" -Confirm:$false
param([string]$Time = "6:45AM")
$ErrorActionPreference = "Stop"
$script = Join-Path $PSScriptRoot "run_workday.ps1"
$action = New-ScheduledTaskAction -Execute "powershell.exe" `
    -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$script`""
$trigger = New-ScheduledTaskTrigger -Daily -At $Time
# Wake the PC from sleep if needed (works when plugged in on most laptops), run as soon as
# possible after a missed start (PC was off), and keep going on battery.
$settings = New-ScheduledTaskSettingsSet -WakeToRun -StartWhenAvailable `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Hours 1) -RestartCount 2 -RestartInterval (New-TimeSpan -Minutes 10)
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive
Register-ScheduledTask -TaskName "H1B Workday reader" -Action $action -Trigger $trigger `
    -Settings $settings -Principal $principal -Force | Out-Null
Write-Output "Scheduled 'H1B Workday reader' daily at $Time. Test it now with:"
Write-Output "  Start-ScheduledTask -TaskName 'H1B Workday reader'"
Write-Output "Its log is $PSScriptRoot\last_run.log"
