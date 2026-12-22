# TypeAssist Desktop - Installation: venv anlegen, Abhaengigkeiten installieren,
# Verknuepfungen im Startmenue und (optional) im Autostart anlegen.
param([switch]$NoAutostart)
$ErrorActionPreference = "Stop"
$dir = $PSScriptRoot
if (-not (Test-Path "$dir\.venv")) { python -m venv "$dir\.venv" }
& "$dir\.venv\Scripts\python.exe" -m pip install -q --upgrade -r "$dir\requirements.txt"

$shell = New-Object -ComObject WScript.Shell
function New-Link($path) {
    $l = $shell.CreateShortcut($path)
    $l.TargetPath = "$dir\.venv\Scripts\pythonw.exe"
    $l.Arguments = "`"$dir\typeassist.py`""
    $l.WorkingDirectory = $dir
    $l.Description = "TypeAssist Desktop"
    $l.Save()
}
New-Link "$([Environment]::GetFolderPath('Programs'))\TypeAssist Desktop.lnk"
if (-not $NoAutostart) { New-Link "$([Environment]::GetFolderPath('Startup'))\TypeAssist Desktop.lnk" }
Write-Host "Fertig. Starten ueber Startmenue 'TypeAssist Desktop' (oder nach dem naechsten Login automatisch)."
