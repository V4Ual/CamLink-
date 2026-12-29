.\start_camlink_pc.ps1$ErrorActionPreference = "Stop"
$ScriptPath = Join-Path $PSScriptRoot "python-receiver\desktop_gui.py"
python $ScriptPath
