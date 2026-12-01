<#
.SYNOPSIS
    Puts a "Liquidity Pulse" icon on the desktop (and in the Start menu) that opens the
    dashboard as an app window, with no console windows.

.DESCRIPTION
    The shortcut runs src\desktop_app.py under the virtual environment's pythonw.exe,
    which has no console. The launcher starts the dashboard server (and the live feed,
    unless the Record Depth task is already running one) hidden, opens the dashboard in
    an Edge app window, and stops what it started when that window is closed.

    Re-running replaces the shortcuts. Nothing else on the system is changed.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts\install_desktop_shortcut.ps1
#>

[CmdletBinding()]
param(
    [string]$Name = 'Liquidity Pulse',
    [switch]$NoStartMenu
)

$ErrorActionPreference = 'Stop'

$Root    = Split-Path -Parent $PSScriptRoot
$PythonW = Join-Path $Root 'venv\Scripts\pythonw.exe'
$Script  = Join-Path $Root 'src\desktop_app.py'
$Icon    = Join-Path $Root 'assets\liquidity_pulse.ico'

foreach ($p in @($PythonW, $Script, $Icon)) {
    if (-not (Test-Path $p)) { throw "Missing $p" }
}

$shell = New-Object -ComObject WScript.Shell
$targets = @([Environment]::GetFolderPath('Desktop'))
if (-not $NoStartMenu) {
    $targets += Join-Path ([Environment]::GetFolderPath('Programs')) ''
}

foreach ($dir in $targets) {
    $path = Join-Path $dir "$Name.lnk"
    $lnk = $shell.CreateShortcut($path)
    $lnk.TargetPath       = $PythonW
    $lnk.Arguments        = '"' + $Script + '"'
    $lnk.WorkingDirectory = $Root
    $lnk.IconLocation     = "$Icon,0"
    $lnk.Description      = 'Liquidity Pulse dashboard'
    $lnk.WindowStyle      = 7   # minimised; pythonw has no window anyway
    $lnk.Save()
    Write-Host "  created $path" -ForegroundColor Green
}
