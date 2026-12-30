[CmdletBinding()]
param(
    [ValidateSet('Install', 'Uninstall', 'Status')] [string]$Mode = 'Install',
    [string]$CodexHomePath,
    [string]$StateDir,
    [string]$RegistrationDir = (Join-Path $env:LOCALAPPDATA 'CodexQuotaResume'),
    [string]$ShortcutDir,
    [string]$TaskName,
    [string]$PythonPath,
    [string]$PreviousEntry
)

$ErrorActionPreference = 'Stop'
$version = 'v0.1.6-alpha'
$product = 'codex-quota-resume'
$sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$entry = Join-Path $PSScriptRoot 'app\quota_switch.py'
$regDir = [IO.Path]::GetFullPath($RegistrationDir)
$metadata = Join-Path $regDir 'install.json'
$desktopName = 'Codex ' + (-join (0x989D,0x5EA6,0x7EED,0x8DD1 | ForEach-Object { [char]$_ })) + '.lnk'

function Quote-Arg([string]$Value) {
    if ($Value.Contains('"')) { throw 'A path or task name contains a double quote.' }
    '"' + ([regex]::Replace($Value, '(\\+)$', '$1$1')) + '"'
}

function Arguments-For($Program, $Data, $StatePath, $Name, $Operation, [switch]$Legacy) {
    $part = '-B ' + (Quote-Arg $Program) + ' --home ' + (Quote-Arg $Data) + ' --state ' + (Quote-Arg $StatePath)
    if (-not $Legacy) { $part = '-E -s ' + $part + ' --task-name ' + (Quote-Arg $Name) }
    $part + ' ' + $Operation
}

function Find-Task([string]$Name) {
    try { return (Get-ScheduledTask -TaskPath '\' -TaskName $Name -ErrorAction Stop) }
    catch { if ($_.CategoryInfo.Category.ToString() -ne 'ObjectNotFound') { throw } }
}

function Task-Sid($Principal) {
    if ($Principal -match '^S-[0-9-]+$') { return $Principal }
    ([Security.Principal.NTAccount]::new($Principal)).Translate([Security.Principal.SecurityIdentifier]).Value
}

function Wait-Writer([string]$StatePath) {
    $path = Join-Path $StatePath 'watcher.lock'
    if (-not [IO.File]::Exists($path)) { return }
    $until = (Get-Date).AddSeconds(15)
    do {
        $stream = $null
        try {
            $stream = [IO.File]::Open($path, 'Open', 'ReadWrite', 'ReadWrite')
            $stream.Lock(0,1)
            $stream.Unlock(0,1)
            return
        } catch [IO.IOException] {
            Start-Sleep -Milliseconds 250
        } finally {
            if ($stream) { $stream.Dispose() }
        }
    } while ((Get-Date) -lt $until)
    throw 'An active process still owns the recovery journal.'
}

function Resolve-Python([string]$Explicit) {
    if ($Explicit) { $command = $Explicit; $prefix = @() }
    else {
        $launcher = Get-Command py.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($launcher) { $command = $launcher.Path; $prefix = @('-3') }
        else { $command = (Get-Command python.exe -CommandType Application | Select-Object -First 1).Path; $prefix = @() }
    }
    $program = & $command @prefix -E -s -B -c 'import sys,tkinter; assert sys.version_info >= (3,10); print(sys.executable)'
    if ($LASTEXITCODE -ne 0 -or -not $program) { throw 'Install Python 3.10 or later with Tk support.' }
    [IO.Path]::GetFullPath([string]$program)
}

function Build-Definition($HostExe, $Arguments, $WorkingDir) {
    $package = Get-AppxPackage -Name OpenAI.Codex | Select-Object -First 1
    if (-not $package) { throw 'Install the Windows Codex desktop app for this user first.' }
    $apps = @(Get-StartApps | Where-Object { $_.AppID -like ($package.PackageFamilyName + '!*') })
    $main = $apps | Where-Object { $_.AppID -eq ($package.PackageFamilyName + '!App') } | Select-Object -First 1
    if (-not $main -and $apps.Count -eq 1) { $main = $apps[0] }
    if (-not $main -or $main.AppID -notmatch '^[a-zA-Z0-9._!-]+$') {
        throw 'Cannot identify the installed Codex desktop application entry.'
    }
    $service = New-Object -ComObject Schedule.Service
    $service.Connect()
    $def = $service.NewTask(0)
    $def.RegistrationInfo.Description = 'Codex Quota Resume: opt-in local desktop recovery'
    $def.Principal.UserId = $sid
    $def.Principal.LogonType = 3
    $def.Principal.RunLevel = 0
    $def.Settings.ExecutionTimeLimit = 'PT0S'
    $def.Settings.MultipleInstances = 2
    $def.Settings.RestartCount = 3
    $def.Settings.RestartInterval = 'PT1M'
    $def.Settings.DisallowStartIfOnBatteries = $false
    $def.Settings.StopIfGoingOnBatteries = $false
    $def.Settings.WakeToRun = $false
    $channel = 'Microsoft-Windows-AppModel-Runtime/Admin'
    $xpath = "*[System[(EventID=201)] and EventData[Data[@Name='ApplicationName']='$($main.AppID)']]"
    $event = $def.Triggers.Create(0)
    $event.Subscription = '<QueryList><Query Id="0" Path="{0}"><Select Path="{0}">{1}</Select></Query></QueryList>' -f $channel,$xpath
    $event.Delay = 'PT3S'
    $repair = $def.Triggers.Create(1)
    $repair.Id = 'QuotaWatcherRepair'
    $repair.StartBoundary = (Get-Date).AddMinutes(1).ToString('yyyy-MM-ddTHH:mm:ss')
    $repair.Repetition.Interval = 'PT1M'
    $action = $def.Actions.Create(0)
    $action.Path = $HostExe
    $action.Arguments = $Arguments
    $action.WorkingDirectory = $WorkingDir
    $def.XmlText
}

function Write-Metadata($Value, [string]$Path) {
    $staged = $Path + '.' + [guid]::NewGuid().ToString('N') + '.tmp'
    try {
        [IO.File]::WriteAllText($staged, ($Value | ConvertTo-Json) + [Environment]::NewLine, [Text.UTF8Encoding]::new($false))
        if ([IO.File]::Exists($Path)) {
            $backup = $staged + '.bak'
            [IO.File]::Replace($staged, $Path, $backup)
            [IO.File]::Delete($backup)
        } else { [IO.File]::Move($staged, $Path) }
    } finally { if ([IO.File]::Exists($staged)) { [IO.File]::Delete($staged) } }
}

$mutex = [Threading.Mutex]::new($false, ("Local\CodexQuotaResume-Setup-" + $sid))
$held = $false
try {
    try { $held = $mutex.WaitOne(10000) } catch [Threading.AbandonedMutexException] { $held = $true }
    if (-not $held) { throw 'Another quota recovery installer is running.' }
    $saved = $null
    if (Test-Path -LiteralPath $metadata -PathType Leaf) {
        $saved = Get-Content -Raw -Encoding UTF8 -LiteralPath $metadata | ConvertFrom-Json
        if ($saved.product -ne $product -or $saved.owner -ne $sid) { throw 'Registration belongs to another product or owner.' }
    }
    if (-not $saved -and $Mode -ne 'Install') {
        [pscustomobject]@{ installed=$false } | ConvertTo-Json -Compress
        return
    }
    if (-not $TaskName) { $TaskName = if ($saved) { $saved.task } else { 'Codex Quota Resume ' + $sid } }
    if ($TaskName -notmatch '^[a-zA-Z0-9][a-zA-Z0-9 ._-]{0,120}$') { throw 'Unsupported Windows task name.' }
    if (-not $CodexHomePath) {
        $CodexHomePath = if ($saved) { $saved.home } elseif ($env:CODEX_HOME) { $env:CODEX_HOME }
                         else { Join-Path ([Environment]::GetFolderPath('UserProfile')) '.codex' }
    }
    if (-not $StateDir) { $StateDir = if ($saved) { $saved.state } else { Join-Path $regDir 'state' } }
    if (-not $ShortcutDir) { $ShortcutDir = if ($saved) { [IO.Path]::GetDirectoryName($saved.link) }
                                          else { [Environment]::GetFolderPath('DesktopDirectory') } }
    $data = [IO.Path]::GetFullPath($CodexHomePath)
    $statePath = [IO.Path]::GetFullPath($StateDir)
    $sourcePrefix = [IO.Path]::GetFullPath($PSScriptRoot).TrimEnd('\') + '\'
    foreach ($privateDir in @($statePath,$regDir)) {
        if (($privateDir.TrimEnd('\') + '\').StartsWith($sourcePrefix,[StringComparison]::OrdinalIgnoreCase)) {
            throw 'Choose a private state and registration directory outside the source package.'
        }
    }
    $link = Join-Path ([IO.Path]::GetFullPath($ShortcutDir)) $desktopName
    if ($saved -and ($TaskName -ne $saved.task -or $link -ne $saved.link -or $data -ne $saved.home -or $statePath -ne $saved.state)) {
        throw 'This install already has a different registration. Uninstall it before changing its data or task identity.'
    }
    $task = Find-Task $TaskName
    $linkExists = [IO.File]::Exists($link)
    $shell = New-Object -ComObject WScript.Shell
    $oldExe = $null
    $oldWorker = $null
    $oldPanel = $null
    if ($saved) {
        $oldExe = $saved.hostExe
        $oldWorker = Arguments-For $saved.entry $data $statePath $TaskName 'run'
        $oldPanel = Arguments-For $saved.entry $data $statePath $TaskName 'panel'
    } elseif ($PreviousEntry) {
        $previous = (Resolve-Path -LiteralPath $PreviousEntry).ProviderPath
        if ([IO.Path]::GetFileName($previous) -ne 'quota_switch.py') { throw 'Unexpected previous entry point.' }
        $oldWorker = Arguments-For $previous $data $statePath $TaskName 'run' -Legacy
        $oldPanel = Arguments-For $previous $data $statePath $TaskName 'panel' -Legacy
        $oldExe = Join-Path ([IO.Path]::GetDirectoryName((Resolve-Python $PythonPath))) 'pythonw.exe'
    }
    if ($task -and (-not $oldExe -or (Task-Sid $task.Principal.UserId) -ne $sid -or
        @($task.Actions).Count -ne 1 -or $task.Actions[0].Execute -ne $oldExe -or $task.Actions[0].Arguments -ne $oldWorker)) {
        throw 'An unrelated task uses this name. Its settings were left intact.'
    }
    if ($linkExists) {
        $existingLink = $shell.CreateShortcut($link)
        if (-not $oldExe -or $existingLink.TargetPath -ne $oldExe -or $existingLink.Arguments -ne $oldPanel) {
            throw 'An unrelated shortcut uses this name. Its contents were left intact.'
        }
    }

    if ($Mode -eq 'Status') {
        $report = [ordered]@{ installed=$true; version=$saved.version; task=$TaskName; shortcut=$linkExists; runtime=$saved.entry; stateDirectory=$statePath }
        $report['taskState'] = if ($task) { $task.State.ToString() } else { 'Missing' }
        if ([IO.File]::Exists($saved.python) -and [IO.File]::Exists($saved.entry)) {
            $summary = & $saved.python -E -s -B $saved.entry --home $data --state $statePath status
            if ($LASTEXITCODE -eq 0) { $report['monitor'] = ($summary | ConvertFrom-Json) }
        }
        $report | ConvertTo-Json -Depth 6 -Compress
        return
    }

    if ($Mode -eq 'Uninstall') {
        if ($task) {
            $wasRunning = $task.State -eq 'Running'
            $null = Disable-ScheduledTask -InputObject $task
            if ($wasRunning) { Stop-ScheduledTask -InputObject $task }
            Wait-Writer $statePath
        }
        if ([IO.File]::Exists((Join-Path $statePath 'watcher.sqlite3')) -and [IO.File]::Exists($saved.python) -and [IO.File]::Exists($entry)) {
            $null = & $saved.python -E -s -B $entry --home $data --state $statePath disable
            if ($LASTEXITCODE -ne 0) { throw 'The journal could not be paused. The task remains disabled.' }
        }
        if ($task) { Unregister-ScheduledTask -TaskPath '\' -TaskName $TaskName -Confirm:$false }
        if ($linkExists) { Remove-Item -LiteralPath $link -ErrorAction Stop }
        [IO.File]::Delete($metadata)
        [pscustomobject]@{ installed=$false; retainedState=$statePath } | ConvertTo-Json -Compress
        return
    }

    $python = Resolve-Python $PythonPath
    $hostExe = Join-Path ([IO.Path]::GetDirectoryName($python)) 'pythonw.exe'
    if (-not [IO.File]::Exists($hostExe) -or -not [IO.File]::Exists($entry)) { throw 'The windowless Python or app entry is missing.' }
    $working = [IO.Path]::GetDirectoryName($entry)
    $workerArgs = Arguments-For $entry $data $statePath $TaskName 'run'
    $panelArgs = Arguments-For $entry $data $statePath $TaskName 'panel'
    $newXml = Build-Definition $hostExe $workerArgs $working
    $oldXml = if ($task) { Export-ScheduledTask -TaskName $TaskName -TaskPath '\' }
    $wasRunning = $task -and $task.State -eq 'Running'
    $oldLink = if ($linkExists) { [Convert]::ToBase64String([IO.File]::ReadAllBytes($link)) }
    $oldMetadata = if ([IO.File]::Exists($metadata)) { [IO.File]::ReadAllText($metadata) }
    $newTask = $false
    $touchedTask = $false
    $touchedLink = $false
    $touchedMetadata = $false
    try {
        if ($task) {
            $s = (& $python -E -s -B $entry --home $data --state $statePath status) | ConvertFrom-Json
            if ($LASTEXITCODE -ne 0 -or -not $s) { throw 'The existing journal is unavailable.' }
            if ($s.jobsThisActivation.sending) { throw 'A submission is in flight. Retry after the current queue operation.' }
            $null = Disable-ScheduledTask -InputObject $task
            $touchedTask = $true
            if ($wasRunning) { Stop-ScheduledTask -InputObject $task }
        }
        Wait-Writer $statePath
        $register = @{ TaskPath='\'; TaskName=$TaskName; Xml=$newXml }
        if ($task) { $register.Force = $true }
        $null = Register-ScheduledTask @register
        $newTask = $true
        $shortcut = $shell.CreateShortcut($link)
        $shortcut.TargetPath = $hostExe
        $shortcut.Arguments = $panelArgs
        $shortcut.WorkingDirectory = $working
        $shortcut.Description = 'Codex Quota Resume'
        $touchedLink = $true
        $shortcut.Save()
        $null = [IO.Directory]::CreateDirectory($regDir)
        $touchedMetadata = $true
        Write-Metadata ([ordered]@{product=$product;version=$version;owner=$sid;entry=$entry;python=$python;hostExe=$hostExe;home=$data;state=$statePath;task=$TaskName;link=$link}) $metadata
        $status = (& $python -E -s -B $entry --home $data --state $statePath status) | ConvertFrom-Json
        if ($LASTEXITCODE -ne 0 -or -not $status) { throw 'Could not read the selected monitoring state.' }
        if ($status.enabled) { Start-ScheduledTask -TaskPath '\' -TaskName $TaskName }
    } catch {
        if ($oldXml -and ($touchedTask -or $newTask)) {
            $null = Register-ScheduledTask -TaskPath '\' -TaskName $TaskName -Xml $oldXml -Force
            if ($wasRunning) { Start-ScheduledTask -TaskPath '\' -TaskName $TaskName }
        } elseif ($newTask) {
            Unregister-ScheduledTask -TaskPath '\' -TaskName $TaskName -Confirm:$false
        }
        if ($touchedLink) {
            if ($oldLink) { [IO.File]::WriteAllBytes($link,[Convert]::FromBase64String($oldLink)) }
            elseif ([IO.File]::Exists($link)) { [IO.File]::Delete($link) }
        }
        if ($touchedMetadata) {
            if ($oldMetadata) { [IO.File]::WriteAllText($metadata,$oldMetadata,[Text.UTF8Encoding]::new($false)) }
            elseif ([IO.File]::Exists($metadata)) { [IO.File]::Delete($metadata) }
        }
        throw
    }
    [pscustomobject]@{installed=$true;version=$version;shortcut=$link;task=$TaskName;stateDirectory=$statePath} | ConvertTo-Json -Compress
}
finally {
    if ($held) { $mutex.ReleaseMutex() }
    $mutex.Dispose()
}
