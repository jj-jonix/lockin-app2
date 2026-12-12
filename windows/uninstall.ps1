# Removes lockin from Windows: the scheduled task, the `lockin` command and the app files.
# Your config, settings and history stay (in %APPDATA%\lockin and %LOCALAPPDATA%\lockin\state)
# unless you add -Everything. It won't run while a session is running.
#   powershell -ExecutionPolicy Bypass -File windows\uninstall.ps1 [-Everything]
param([switch]$Everything)
$ErrorActionPreference = "Stop"
$root = Join-Path $env:LOCALAPPDATA "lockin"
$bin = Join-Path $root "bin"

try {
    $status = Invoke-RestMethod -TimeoutSec 2 "http://127.0.0.1:7777/api/status?lite=1"
    if ($status.session) {
        Write-Host "A session is running. Finish it (or end it with: lockin stop) and run this again." -ForegroundColor Yellow
        exit 1
    }
} catch { }  # lockin isn't running: nothing to protect

Unregister-ScheduledTask -TaskName "lockin" -Confirm:$false -ErrorAction SilentlyContinue
Get-CimInstance Win32_Process -Filter "Name = 'pythonw.exe' OR Name = 'python.exe'" |
    Where-Object { $_.CommandLine -like "*lockin.py*daemon*" } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }

foreach ($dir in @((Join-Path $root "app"), $bin)) {
    if (Test-Path -LiteralPath $dir) { Remove-Item -LiteralPath $dir -Recurse -Force }
}

$envKey = [Microsoft.Win32.Registry]::CurrentUser.OpenSubKey("Environment", $true)
$rawPath = [string]$envKey.GetValue("Path", "", [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames)
$kept = ($rawPath -split ";") | Where-Object { $_ -and $_ -ne $bin }
$envKey.SetValue("Path", ($kept -join ";"), [Microsoft.Win32.RegistryValueKind]::ExpandString)
$envKey.Close()

if ($Everything) {
    foreach ($dir in @($root, (Join-Path $env:APPDATA "lockin"))) {
        if (Test-Path -LiteralPath $dir) { Remove-Item -LiteralPath $dir -Recurse -Force }
    }
    Write-Host "lockin and all its data are removed."
} else {
    Write-Host "lockin is removed. Your settings and history are still in $env:APPDATA\lockin and $root\state."
}
Write-Host "Remove the browser extension from your browser's extensions page."
