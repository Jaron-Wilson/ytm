# Run once in PowerShell (no admin needed): start the external publisher at logon, quietly.
# Needs flowlink's mediactl module (or set the YTM_MEDIACTL environment variable to its path).
$d  = "$env:LOCALAPPDATA\ytm"
$py = "$d\venv\Scripts\pythonw.exe"
$a  = New-ScheduledTaskAction -Execute $py -Argument "`"$d\ytm_external.py`"" -WorkingDirectory $d
$t  = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$s  = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero)
Register-ScheduledTask -TaskName "ytm-external" -Action $a -Trigger $t -Settings $s -Force | Out-Null
Start-ScheduledTask -TaskName "ytm-external"
