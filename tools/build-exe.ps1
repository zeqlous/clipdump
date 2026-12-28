<#
Builds clipdump as a Windows app that needs no Python: dist\clipdump\clipdump.exe, with everything
it needs beside it in the same folder. Keep the folder together; the exe does not work alone.

FFmpeg is not in it: the app uses the ffmpeg and ffprobe on your PATH, like the installed one.

After building, the app checks itself (src\clipdump\gui\check.py): no window opens. It gets a PATH
with only Windows and FFmpeg on it, so that a Python on this PC cannot help it along.
#>
$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
$python = Join-Path $repo '.venv\Scripts\python.exe'
$folder = Join-Path $repo 'dist\clipdump'
$exe = Join-Path $folder 'clipdump.exe'

if (-not (Test-Path $python)) { throw "$python is missing. See Install in README.md." }
& $python -c 'import PyInstaller'
if ($LASTEXITCODE -ne 0) { throw 'PyInstaller is missing: pip install -e ".[build]"' }
# The app takes its version from what pip noted when clipdump was installed, not from pyproject.toml.
$installed = & $python -c 'import clipdump; print(clipdump.__version__)'
$wanted = & $python -c 'import sys, tomllib; print(tomllib.load(open(sys.argv[1], "rb"))["project"]["version"])' `
    (Join-Path $repo 'pyproject.toml')
if ($installed -ne $wanted) {
    throw "Version $installed is installed, but this is $wanted. Run: pip install -e `".[dev,build]`""
}
if (Get-Process clipdump -ErrorAction Ignore | Where-Object Path -eq $exe) {
    throw 'The built app is open. Close it first: its files cannot be replaced while it runs.'
}

# --clean: PyInstaller's notes from the last build still name the files of the last version.
Write-Host 'Building (about a minute)...'
& $python -m PyInstaller (Join-Path $PSScriptRoot 'clipdump.spec') --clean --noconfirm --log-level WARN `
    --distpath (Join-Path $repo 'dist') --workpath (Join-Path $repo 'build')
if ($LASTEXITCODE -ne 0) { throw 'The build failed; see above.' }

Write-Host 'Checking the app...'
$tools = Get-Command ffmpeg, ffprobe -CommandType Application -ErrorAction Ignore |
    ForEach-Object { Split-Path $_.Source } | Select-Object -Unique
$report = Join-Path $repo 'build\check.txt'
Remove-Item $report -ErrorAction Ignore
$path = $env:PATH
try {
    $env:PATH = (@("$env:SystemRoot\System32", $env:SystemRoot) + $tools) -join ';'
    $run = Start-Process $exe -ArgumentList '--check', "`"$report`"" -PassThru
    if (-not $run.WaitForExit(180000)) {
        Stop-Process $run
        throw 'The check did not finish within 3 minutes.'
    }
} finally {
    $env:PATH = $path
}
if (Test-Path $report) { Get-Content $report }
if ($run.ExitCode -ne 0) { throw 'The app was built, but it does not work: see the lines above.' }

$size = (Get-ChildItem $folder -Recurse -File | Measure-Object Length -Sum).Sum / 1MB
Write-Host ('Made {0} (the folder is {1:N0} MB)' -f $exe, $size)
