# lockin installer for Windows 10/11. Double-click install.cmd, or run:
#   powershell -ExecutionPolicy Bypass -File windows\install.ps1
# Run it again any time to update. Your config, settings and history are kept,
# and a running session carries on after the update.
$ErrorActionPreference = "Stop"
$src = Split-Path -Parent $PSScriptRoot
$root = Join-Path $env:LOCALAPPDATA "lockin"
$app = Join-Path $root "app"
$bin = Join-Path $root "bin"
$cfgDir = Join-Path $env:APPDATA "lockin"
$cfg = Join-Path $cfgDir "config.toml"
$port = 7777

function Find-Python {
    $probe = "import sys; print(sys.executable if sys.version_info >= (3, 11) else '')"
    foreach ($try in @(@("py", "-3"), @("python"), @("python3"))) {
        try {
            $out = & $try[0] @($try | Select-Object -Skip 1) -c $probe 2>$null | Select-Object -Last 1
            if ($out -and (Test-Path -LiteralPath $out.Trim())) { return $out.Trim() }
        } catch { }
    }
    return $null
}

$python = Find-Python
if (-not $python) {
    Write-Host "lockin needs Python 3.11 or newer." -ForegroundColor Red
    Write-Host "Install it with:  winget install Python.Python.3.13   (or from python.org), then run this again."
    exit 1
}
$pythonw = Join-Path (Split-Path $python) "pythonw.exe"   # runs without a console window
if (-not (Test-Path -LiteralPath $pythonw)) { $pythonw = $python }
if ($python -like "*\WindowsApps\*") {
    Write-Host "This is the Microsoft Store Python. It keeps the files it writes in a private folder," -ForegroundColor Red
    Write-Host "so lockin's settings and sessions would end up out of reach. Install Python from python.org instead:"
    Write-Host "    winget install Python.Python.3.13"
    Write-Host "then run this again."
    exit 1
}
Write-Host "Using Python: $python"

# Stop the old version so the new code loads. A running session resumes by itself.
Stop-ScheduledTask -TaskName "lockin" -ErrorAction SilentlyContinue
Get-CimInstance Win32_Process -Filter "Name = 'pythonw.exe' OR Name = 'python.exe'" |
    Where-Object { $_.CommandLine -like "*lockin.py*daemon*" } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }

# Copy the app. Only app\ is replaced; state\ and the session copy next to it stay.
New-Item -ItemType Directory -Force -Path $app, $bin, $cfgDir | Out-Null
foreach ($dir in @("web", "extension")) {
    $target = Join-Path $app $dir
    if (Test-Path -LiteralPath $target) { Remove-Item -LiteralPath $target -Recurse -Force }
    Copy-Item -LiteralPath (Join-Path $src $dir) -Destination $target -Recurse
}
Copy-Item -LiteralPath (Join-Path $src "lockin.py") -Destination $app -Force
$firstInstall = -not (Test-Path -LiteralPath $cfg)
if ($firstInstall) { Copy-Item -LiteralPath (Join-Path $PSScriptRoot "config.toml") -Destination $cfg }

# The `lockin` command: a small .cmd on your PATH.
$pyRef = $python.Replace($env:LOCALAPPDATA, "%LOCALAPPDATA%")
$appRef = $app.Replace($env:LOCALAPPDATA, "%LOCALAPPDATA%")
$cmdText = "@echo off`r`n`"$pyRef`" `"$appRef\lockin.py`" %*`r`n"
[IO.File]::WriteAllText((Join-Path $bin "lockin.cmd"), $cmdText, [Text.Encoding]::ASCII)

# Add bin to the user PATH without flattening entries like %USERPROFILE% (keep it REG_EXPAND_SZ).
$envKey = [Microsoft.Win32.Registry]::CurrentUser.OpenSubKey("Environment", $true)
$rawPath = [string]$envKey.GetValue("Path", "", [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames)
$pathNote = ""
if (($rawPath -split ";") -notcontains $bin) {
    $newPath = (@($rawPath.TrimEnd(";"), $bin) | Where-Object { $_ }) -join ";"
    $envKey.SetValue("Path", $newPath, [Microsoft.Win32.RegistryValueKind]::ExpandString)
    # Setting any user variable through .NET tells Explorer that the environment changed.
    [Environment]::SetEnvironmentVariable("LOCKIN_PATH_REFRESH", "1", "User")
    [Environment]::SetEnvironmentVariable("LOCKIN_PATH_REFRESH", $null, "User")
    $pathNote = "   (open a new terminal first)"
}
$envKey.Close()

# Start at sign-in, and check every minute: if lockin was closed, it starts again.
$user = "$env:USERDOMAIN\$env:USERNAME"
$action = New-ScheduledTaskAction -Execute $pythonw -Argument "`"$app\lockin.py`" daemon" -WorkingDirectory $app
$atLogon = New-ScheduledTaskTrigger -AtLogOn -User $user
$everyMinute = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 1)
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -DontStopOnIdleEnd -StartWhenAvailable
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName "lockin" -Action $action -Trigger $atLogon, $everyMinute -Settings $settings `
    -Principal $principal -Force `
    -Description "lockin study tracker. Starts when you sign in, and again within a minute if it's closed." | Out-Null
Start-ScheduledTask -TaskName "lockin"

$up = $false
for ($i = 0; $i -lt 30; $i++) {
    try {
        Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 "http://127.0.0.1:$port/api/status?lite=1" | Out-Null
        $up = $true
        break
    } catch { Start-Sleep -Milliseconds 500 }
}

Write-Host ""
if ($up) {
    Write-Host "lockin is installed and running." -ForegroundColor Green
} else {
    Write-Host "lockin is installed, but it didn't answer yet." -ForegroundColor Yellow
    Write-Host "Look at $root\state\daemon.log, or start it with:  schtasks /run /tn lockin"
}
Write-Host "  Dashboard:  http://127.0.0.1:$port   (bookmark it)"
Write-Host "  Settings:   http://127.0.0.1:$port/settings"
Write-Host "  Extension:  $app\extension"
Write-Host "              Chrome, Edge, Brave: open chrome://extensions (edge://extensions in Edge),"
Write-Host "              turn on Developer mode, click Load unpacked and pick that folder."
Write-Host "              After an update, press the reload icon on lockin there."
Write-Host "  Config:     $cfg"
Write-Host "  Command:    lockin timer 50$pathNote"
if ($up -and $firstInstall) { Start-Process "http://127.0.0.1:$port/" }
