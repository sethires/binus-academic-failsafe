# Native per-user Task Scheduler definitions for the BINUS application.
[CmdletBinding()]
param(
    [Parameter(Mandatory)][ValidateSet('Install','Alarm','Remove','Notice','Load','Telegram','Listener','RunTelegram','RunListener','RunAcademic','Status','DashboardStatus')] [string]$Operation,
    [string]$Value
)
$ErrorActionPreference = 'Stop'
if ($Operation -eq 'Notice') {
    Add-Type -AssemblyName System.Windows.Forms,System.Drawing
    $icon = New-Object System.Windows.Forms.NotifyIcon
    try {
        $icon.Icon = [System.Drawing.SystemIcons]::Information
        $icon.Visible = $true
        $icon.ShowBalloonTip(5000, 'BINUS deadline check', $Value, [System.Windows.Forms.ToolTipIcon]::Warning)
        Start-Sleep -Seconds 5
    } finally { $icon.Dispose() }
    return
}
if ($Operation -eq 'Load') {
    # GPU engines are shared by processes. Sum each physical 3D engine's utilization (games and heavy graphics);
    # video decode, encode and copy engines do not indicate gaming. Every adapter is read, so the external GPU counts.
    $loads = @{}
    foreach ($engine in (Get-CimInstance Win32_PerfFormattedData_GPUPerformanceCounters_GPUEngine | Where-Object { $_.Name -match 'engtype_3D' })) {
        $key = $engine.Name -replace '^pid_\d+_', ''
        $loads[$key] += [double]$engine.UtilizationPercentage
    }
    if ($loads.Count) { [int][math]::Min(100, ($loads.Values | Measure-Object -Maximum).Maximum) }
    return
}
$root = Split-Path $PSScriptRoot -Parent
$python = Join-Path $root '.venv\Scripts\pythonw.exe'
$sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$owner = "BINUS Academic Fail-Safe | $root | $sid"
$service = New-Object -ComObject 'Schedule.Service'
$service.Connect()
$folder = $service.GetFolder('\')
$base = 'BINUS Academic Fail-Safe'
$anchor = "$base - Daily and Login"
$alarm = "$base - Deadline"
$telegram = "$base - Telegram"
$listener = "$base - Telegram Listener"

function Get-OwnedTask([string]$Name) {
    try { $existing = $folder.GetTask($Name) }
    catch {
        if ($_.Exception.GetBaseException().HResult -eq -2147024894) { return }
        throw
    }
    if ($existing.Definition.RegistrationInfo.Source -ne $owner) { throw "Task name already belongs to another installation: $Name" }
    return $existing
}
if ($Operation -in @('Status','DashboardStatus')) {
    $states = foreach ($name in @($anchor, $alarm, $telegram)) {
        $task = Get-OwnedTask $name
        if ($Operation -eq 'DashboardStatus') {
            $next = $null
            if ($task -and $task.Enabled -and $task.NextRunTime -gt (Get-Date)) {
                $next = ([datetimeoffset]$task.NextRunTime).ToString('o')
            }
            @{state=$(if ($task) { [int]$task.State } else { -1 }); next=$next}
            continue
        }
        if ($task) { [int]$task.State } else { -1 }
    }
    ConvertTo-Json -InputObject @($states) -Compress
    return
}
if ($Operation -eq 'Remove') {
    $owned = foreach ($candidate in @($anchor, $alarm, $telegram, $listener)) {
        if (Get-OwnedTask $candidate) { $candidate }
    }
    foreach ($name in $owned) { $folder.DeleteTask($name, 0) }
    return
}
if ($Operation -in @('RunTelegram','RunListener','RunAcademic')) {
    $target = if ($Operation -eq 'RunTelegram') { $telegram } elseif ($Operation -eq 'RunListener') { $listener } else { $anchor }
    $task = Get-OwnedTask $target
    if ($task) { $null = $task.Run($null) }
    return
}
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) { throw 'Project virtual environment missing.' }
$name = if ($Operation -eq 'Install') { $anchor } elseif ($Operation -eq 'Telegram') { $telegram } elseif ($Operation -eq 'Listener') { $listener } else { $alarm }
$existing = Get-OwnedTask $name
if ($Operation -eq 'Alarm' -and -not $Value) {
    if ($existing) { $folder.DeleteTask($name, 0) }
    return
}
$definition = $service.NewTask(0)
$definition.RegistrationInfo.Source = $owner
$definition.RegistrationInfo.Description = 'Refresh the signed-in student LMS when discovery or a deadline check is due.'
$definition.Principal.UserId = $sid
$definition.Principal.LogonType = 3 # InteractiveToken
$definition.Principal.RunLevel = 0
$settings = $definition.Settings
$settings.Enabled = $true
$settings.WakeToRun = $false
$settings.StartWhenAvailable = $true
$settings.DisallowStartIfOnBatteries = $false
$settings.StopIfGoingOnBatteries = $false
$settings.RunOnlyIfIdle = $false
$settings.MultipleInstances = 2 # IgnoreNew
$settings.ExecutionTimeLimit = 'PT30M'
$settings.Priority = 7 # Below normal
$settings.RestartInterval = 'PT5M'
$settings.RestartCount = 2
$action = $definition.Actions.Create(0)
$action.Path = $python
$action.Arguments = '-E -s -m binus_failsafe scheduled'
$action.WorkingDirectory = Join-Path $root 'src'
if ($Operation -eq 'Telegram') {
    $seconds = [int]$Value
    if ($seconds -lt 60 -or $seconds -gt 86400) { throw 'Invalid Telegram poll interval.' }
    $action.Arguments = '-E -s -m binus_failsafe telegram-poll'
    $definition.RegistrationInfo.Description = 'Check private Telegram deadlines and owner review responses.'
    $timer = $definition.Triggers.Create(1)
    $timer.StartBoundary = [DateTimeOffset]::Now.AddSeconds($seconds).ToString('yyyy-MM-ddTHH:mm:sszzz')
    $timer.Repetition.Interval = [System.Xml.XmlConvert]::ToString([TimeSpan]::FromSeconds($seconds))
} elseif ($Operation -eq 'Listener') {
    # One long-lived process. IgnoreNew plus the repeating trigger restarts it within 10 minutes if it ever exits.
    $action.Arguments = '-E -s -m binus_failsafe.telegram_listener'
    $definition.RegistrationInfo.Description = 'Answer private Telegram buttons and commands by long polling.'
    $settings.ExecutionTimeLimit = 'PT0S'
    $settings.RestartCount = 99
    $settings.RestartInterval = 'PT1M'
    $login = $definition.Triggers.Create(9)
    $login.UserId = $sid
    $login.Delay = 'PT30S'
    $timer = $definition.Triggers.Create(1)
    $timer.StartBoundary = [DateTimeOffset]::Now.AddMinutes(1).ToString('yyyy-MM-ddTHH:mm:sszzz')
    $timer.Repetition.Interval = 'PT10M'
} elseif ($Operation -eq 'Install') {
    $day = [DateTimeOffset]::UtcNow.ToOffset([TimeSpan]::FromHours(7)).ToString('yyyy-MM-dd')
    $daily = $definition.Triggers.Create(2)
    $daily.StartBoundary = "${day}T${Value}:00+07:00"
    $daily.DaysInterval = 1
    $login = $definition.Triggers.Create(9)
    $login.UserId = $sid
    $login.Delay = 'PT20S'
} else {
    $when = [DateTimeOffset]::Parse($Value, [cultureinfo]::InvariantCulture)
    $timer = $definition.Triggers.Create(1)
    $timer.StartBoundary = $when.ToString('yyyy-MM-ddTHH:mm:sszzz')
    $timer.EndBoundary = $when.AddDays(7).ToString('yyyy-MM-ddTHH:mm:sszzz')
}
$null = $folder.RegisterTaskDefinition($name, $definition, 6, $sid, $null, 3)
