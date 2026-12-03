param(
    [string]$ConfigPath = "$env:USERPROFILE\.config\agent-chat-sync\config.json",
    [string]$TaskName = "AgentChatSync",
    [int]$IntervalMinutes = 30,
    [string]$PythonwPath = "",
    [switch]$RunNow,
    [switch]$Uninstall
)

$ErrorActionPreference = "Stop"

if ($Uninstall) {
    $existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($existing) {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        Write-Output "Removed scheduled task: $TaskName"
    } else {
        Write-Output "Scheduled task not found: $TaskName"
    }
    exit 0
}

if (-not (Test-Path $ConfigPath)) {
    throw "Config file not found: $ConfigPath. Copy config.example.json there and customize it first."
}

if (-not $PythonwPath) {
    $cmd = Get-Command pythonw.exe -ErrorAction SilentlyContinue
    if ($cmd) {
        $PythonwPath = $cmd.Source
    } else {
        $pyCmd = Get-Command python.exe -ErrorAction SilentlyContinue
        if ($pyCmd) {
            $candidate = Join-Path (Split-Path $pyCmd.Source -Parent) "pythonw.exe"
            if (Test-Path $candidate) {
                $PythonwPath = $candidate
            }
        }
    }
}

if (-not $PythonwPath -or -not (Test-Path $PythonwPath)) {
    throw "Could not locate pythonw.exe. Pass -PythonwPath explicitly."
}

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$RunnerScript = Join-Path $RepoRoot "scripts\run_silent.pyw"
if (-not (Test-Path $RunnerScript)) {
    throw "Runner script not found: $RunnerScript"
}

$ResolvedConfig = (Resolve-Path $ConfigPath).Path
$LogPath = Join-Path (Split-Path $ResolvedConfig -Parent) "sync.log"

$Action = New-ScheduledTaskAction `
    -Execute $PythonwPath `
    -Argument "`"$RunnerScript`" --config `"$ResolvedConfig`" --log-file `"$LogPath`"" `
    -WorkingDirectory $RepoRoot

$CurrentUser = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name

# Trigger 1: At logon (delayed 30s so Nutstore client is initialized after boot/login)
$LogonTrigger = New-ScheduledTaskTrigger -AtLogOn -User $CurrentUser
$LogonTrigger.Delay = "PT30S"

# Trigger 2: Repeating every IntervalMinutes indefinitely
$RepeatTrigger = New-ScheduledTaskTrigger `
    -Once `
    -At (Get-Date).AddMinutes(1) `
    -RepetitionInterval (New-TimeSpan -Minutes $IntervalMinutes)

$Settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 15) `
    -MultipleInstances IgnoreNew

$Principal = New-ScheduledTaskPrincipal `
    -UserId $CurrentUser `
    -LogonType Interactive `
    -RunLevel Limited

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $Action `
    -Trigger @($LogonTrigger, $RepeatTrigger) `
    -Settings $Settings `
    -Principal $Principal `
    -Description "Silent incremental sync of Codex, Hermes, and Antigravity chat logs to Nutstore" `
    -Force | Out-Null

Write-Output "Registered scheduled task '$TaskName' for user '$CurrentUser'"
Write-Output "  Execute : $PythonwPath"
Write-Output "  Script  : $RunnerScript"
Write-Output "  Config  : $ResolvedConfig"
Write-Output "  Log     : $LogPath"
Write-Output "  Schedule: AtLogOn (+30s) and every $IntervalMinutes minutes"

if ($RunNow) {
    Start-ScheduledTask -TaskName $TaskName
    Write-Output "Triggered immediate run for '$TaskName'; waiting for completion..."
    for ($i = 0; $i -lt 40; $i++) {
        Start-Sleep -Milliseconds 500
        $t = Get-ScheduledTask -TaskName $TaskName
        if ($t.State -ne "Running") {
            break
        }
    }
    $info = Get-ScheduledTaskInfo -TaskName $TaskName
    Write-Output "Task State=$((Get-ScheduledTask -TaskName $TaskName).State), LastRunTime=$($info.LastRunTime), LastTaskResult=$($info.LastTaskResult)"
}
