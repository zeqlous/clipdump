<#
Puts two shortcuts on the desktop, to open the app with a double-click:

  clipdump          the app as you use it
  clipdump (test)   the same app with settings of its own, so trying something out does not open
                    your real library

Both start .venv\Scripts\clipdump-gui.exe, which pip makes when clipdump is installed. It opens no
console window and always runs the code that is in this folder now: nothing has to be built again
after a change. Run this script again if the folder is moved.

A clip dropped on a shortcut opens in Clip editing: Windows passes its path to the app.
#>
param(
    # Where the shortcuts go. The desktop, unless you say otherwise.
    [string]$Folder = [Environment]::GetFolderPath('Desktop')
)

$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
$app = Join-Path $repo '.venv\Scripts\clipdump-gui.exe'
if (-not (Test-Path $app)) {
    throw "$app is missing. Install the app first: pip install -e `".[gui]`""
}

$icon = Join-Path $repo 'src\clipdump\gui\icons\clipdump.ico'

$shell = New-Object -ComObject WScript.Shell
$shortcuts = [ordered]@{
    'clipdump'        = ''
    'clipdump (test)' = '--profile test'
}
foreach ($name in $shortcuts.Keys) {
    $path = Join-Path $Folder "$name.lnk"
    $link = $shell.CreateShortcut($path)
    $link.TargetPath = $app
    $link.Arguments = $shortcuts[$name]
    $link.WorkingDirectory = $repo
    $link.IconLocation = "$icon,0"
    $link.Description = 'Make clips smaller, and cut, share or join them'
    $link.Save()
    Write-Host "Made $path"
}
