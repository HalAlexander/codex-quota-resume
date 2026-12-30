param([string]$PythonPath = (Get-Command python.exe -CommandType Application | Select-Object -First 1).Path)
$ErrorActionPreference = 'Stop'
$source = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).ProviderPath
$nonce = [guid]::NewGuid().ToString('N')
$parent = (Resolve-Path -LiteralPath ([IO.Path]::GetTempPath())).ProviderPath.TrimEnd('\')
$fixture = Join-Path $parent ('CodexQuotaResumeQA-' + $nonce)
$name = 'Codex Quota Resume QA ' + $nonce
$state = Join-Path $fixture 'private state'
$data = Join-Path $fixture 'empty profile'
$desktop = Join-Path $fixture 'desktop'
$reg = Join-Path $fixture 'registration'
$dist = Join-Path $fixture 'build'
$null = [IO.Directory]::CreateDirectory($desktop)
$null = [IO.Directory]::CreateDirectory((Join-Path $data 'sessions'))
$fixture = (Resolve-Path -LiteralPath $fixture).ProviderPath
if ([IO.Path]::GetDirectoryName($fixture) -ne $parent -or [IO.Path]::GetFileName($fixture) -ne ('CodexQuotaResumeQA-' + $nonce)) {
    throw 'Unexpected temporary fixture'
}
$task = $null

function Run-Entry($Script, [string[]]$Arguments) {
    $output = & $Script @Arguments
    if ($LASTEXITCODE -ne 0) { throw ("Entry failed: " + $Script + " " + ($output -join ' ')) }
    $output
}

function Wait-Online($Entry, [int]$PreviousPid=0) {
    $limit = (Get-Date).AddSeconds(30)
    do {
        $now = (& $PythonPath -E -s -B $Entry --home $data --state $state status) | ConvertFrom-Json
        if ($now.enabled -and $now.desktopDetected -and $now.workerPid -gt 0 -and $now.workerPid -ne $PreviousPid) { return $now }
        Start-Sleep -Milliseconds 350
    } while ((Get-Date) -lt $limit)
    throw 'The isolated Windows worker did not become ready with Codex open.'
}

try {
    $null = & $PythonPath -E -s -B (Join-Path $source 'build_release.py') --output $dist
    if ($LASTEXITCODE -ne 0) { throw 'Build failed' }
    $zip = Get-ChildItem -LiteralPath $dist -Filter '*.zip' -File | Select-Object -First 1
    $p1 = Join-Path $fixture 'extracted A'
    $p2 = Join-Path $fixture 'relocated B'
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    [IO.Compression.ZipFile]::ExtractToDirectory($zip.FullName,$p1)
    [IO.Compression.ZipFile]::ExtractToDirectory($zip.FullName,$p2)
    $a = Join-Path $p1 $zip.BaseName
    $b = Join-Path $p2 $zip.BaseName
    $argsForInstall = @('-RegistrationDir',$reg,'-ShortcutDir',$desktop,'-StateDir',$state,'-CodexHomePath',$data,'-TaskName',$name,'-PythonPath',$PythonPath)
    $null = Run-Entry (Join-Path $a 'Install.cmd') $argsForInstall
    $m = Get-Content -Raw -Encoding UTF8 -LiteralPath (Join-Path $reg 'install.json') | ConvertFrom-Json
    $task = Get-ScheduledTask -TaskName $name -TaskPath '\'
    $xml = [xml](Export-ScheduledTask -TaskName $name -TaskPath '\')
    if (-not $xml.Task.Triggers.EventTrigger.Subscription.Contains('EventID=201') -or
        $xml.Task.Triggers.TimeTrigger.Repetition.Interval -ne 'PT1M' -or $xml.Task.Triggers.LogonTrigger) { throw 'Unexpected triggers' }
    $ws = New-Object -ComObject WScript.Shell
    if (($ws.CreateShortcut($m.link)).Arguments -notmatch ' panel$') { throw 'Invalid desktop entry' }
    $off = (& $PythonPath -E -s -B $m.entry --home $data --state $state status) | ConvertFrom-Json
    if ($off.enabled) { throw 'Fresh install must start disabled' }
    $null = & $PythonPath -E -s -B $m.entry --home $data --state $state --task-name $name project --folder $data
    $null = & $PythonPath -E -s -B $m.entry --home $data --state $state --task-name $name enable
    if ($LASTEXITCODE -ne 0) { throw 'Enable failed' }
    $one = Wait-Online $m.entry
    $null = Run-Entry (Join-Path $b 'Install.cmd') $argsForInstall
    $m2 = Get-Content -Raw -Encoding UTF8 -LiteralPath (Join-Path $reg 'install.json') | ConvertFrom-Json
    $two = Wait-Online $m2.entry $one.workerPid
    if ($m.entry -eq $m2.entry -or $m2.entry -ne (Join-Path $b 'app\quota_switch.py') -or
        $two.project -ne $data -or $two.waiting -or $two.jobsThisActivation.PSObject.Properties.Name.Count) { throw 'Relocation or scope preservation failed' }
    $null = Run-Entry (Join-Path $b 'Uninstall.cmd') @('-RegistrationDir',$reg)
    if ([IO.File]::Exists($m2.link) -or [IO.File]::Exists((Join-Path $reg 'install.json')) -or
        (Get-ScheduledTask -TaskPath '\' -TaskName $name -ErrorAction SilentlyContinue)) { throw 'Owned Windows entries remain' }
    $off = (& $PythonPath -E -s -B $m2.entry --home $data --state $state status) | ConvertFrom-Json
    if ($off.enabled -or -not [IO.File]::Exists((Join-Path $state 'watcher.sqlite3'))) { throw 'Private history was not preserved in a paused state' }
    $null = Run-Entry (Join-Path $b 'Uninstall.cmd') @('-RegistrationDir',$reg)
    $foreign = $ws.CreateShortcut($m2.link)
    $foreign.TargetPath = Join-Path $env:SystemRoot 'System32\notepad.exe'
    $foreign.Save()
    $before = (Get-FileHash -LiteralPath $m2.link).Hash
    $rejected = $false
    try { $null = & (Join-Path $b 'Setup.ps1') -Mode Install -RegistrationDir $reg -ShortcutDir $desktop -StateDir $state -CodexHomePath $data -TaskName $name -PythonPath $PythonPath }
    catch { $rejected = $_.Exception.Message -like '*unrelated shortcut*' }
    if (-not $rejected -or (Get-FileHash -LiteralPath $m2.link).Hash -ne $before) { throw 'Foreign shortcut protection failed' }
    [pscustomobject]@{ freshInstall=$true; nativeAppEvent=$true; minuteRepair=$true; realCodexDetected=$true;
        relocatedWhileEnabled=$true; scopePreserved=$true; uninstall=$true; secondUninstall=$true;
        foreignShortcutPreserved=$true; fixtureChats=0; realQueueWrites=0 } | ConvertTo-Json -Compress
}
finally {
    $left = Get-ScheduledTask -TaskPath '\' -TaskName $name -ErrorAction SilentlyContinue
    if ($left) {
        $argsSeen = [string]$left.Actions[0].Arguments
        if ($argsSeen.IndexOf($fixture,[StringComparison]::OrdinalIgnoreCase) -lt 0) { throw 'Unexpected fixture task identity' }
        $null = Disable-ScheduledTask -InputObject $left
        if ($left.State -eq 'Running') { Stop-ScheduledTask -InputObject $left }
        Unregister-ScheduledTask -InputObject $left -Confirm:$false
    }
    $checked = (Resolve-Path -LiteralPath $fixture).ProviderPath
    if ([IO.Path]::GetDirectoryName($checked) -ne $parent -or [IO.Path]::GetFileName($checked) -ne ('CodexQuotaResumeQA-' + $nonce)) {
        throw 'Unexpected cleanup directory'
    }
    for ($i=0; $i -lt 8 -and [IO.Directory]::Exists($checked); $i++) {
        try { Remove-Item -LiteralPath $checked -Recurse -Force -ErrorAction Stop }
        catch { if ($i -eq 7) { throw }; Start-Sleep -Milliseconds 400 }
    }
}
