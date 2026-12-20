#Requires -Version 5.1
[CmdletBinding()]
param([string]$OutputDirectory)

$ErrorActionPreference = 'Stop'
if ($env:OS -ne 'Windows_NT') { throw 'Build the Windows Agent on Windows.' }

$repoRoot = Split-Path -Parent $PSScriptRoot
$entry = Join-Path $PSScriptRoot 'agent_desktop_entry.py'
$lockedPackages = Join-Path $PSScriptRoot 'requirements-agent-exe.txt'
$buildRoot = Join-Path $repoRoot '.runtime/windows-agent-build'
$venv = Join-Path $buildRoot 'venv'
$buildPython = Join-Path $venv 'Scripts/python.exe'
$dist = if ($OutputDirectory) { [System.IO.Path]::GetFullPath($OutputDirectory) } else { Join-Path $repoRoot 'artifacts/windows-agent' }

if (!(Test-Path -LiteralPath $entry -PathType Leaf)) { throw "Agent entry script is missing: $entry" }
if (!(Test-Path -LiteralPath $buildPython -PathType Leaf)) {
    $pythonLauncher = Get-Command py.exe -CommandType Application -ErrorAction SilentlyContinue
    if ($pythonLauncher) {
        & $pythonLauncher.Source -3.13 -m venv $venv
    } else {
        $pythonCommand = Get-Command python.exe -CommandType Application -ErrorAction SilentlyContinue
        if (!$pythonCommand) { throw 'Install CPython 3.13 with Tcl/Tk to build the Windows Agent.' }
        & $pythonCommand.Source -c 'import sys; sys.exit(sys.version_info[:2] != (3, 13))'
        if ($LASTEXITCODE -ne 0) { throw 'Install CPython 3.13 with Tcl/Tk to build the Windows Agent.' }
        & $pythonCommand.Source -m venv $venv
    }
    if ($LASTEXITCODE -ne 0) { throw 'Could not create the Windows Agent build virtual environment.' }
}

& $buildPython -I -c 'import sys, tkinter; sys.exit(sys.version_info[:2] != (3, 13))'
if ($LASTEXITCODE -ne 0) { throw "The build environment at $venv requires CPython 3.13 with Tcl/Tk." }

& $buildPython -I -m pip --disable-pip-version-check install --no-input --only-binary=:all: -r $lockedPackages
if ($LASTEXITCODE -ne 0) { throw 'Could not install the locked Windows Agent build dependencies.' }

# Keep data explicit so runtime configs, recordings, and credentials cannot enter the executable.
$buildArgs = @(
    '--noconfirm', '--clean', '--onefile', '--windowed', '--noupx',
    '--name', 'EchoEvalAgent',
    '--paths', (Join-Path $repoRoot 'src'),
    '--distpath', $dist,
    '--workpath', (Join-Path $buildRoot 'work'),
    '--specpath', $buildRoot,
    '--add-data', ((Join-Path $repoRoot 'assets/wake.wav') + ':assets'),
    '--add-data', ((Join-Path $repoRoot 'src/echo_eval/runner/s50_voiceprint.dex') + ':echo_eval/runner'),
    '--hidden-import', 'echo_eval.runner.cloud_voice',
    '--hidden-import', 'echo_eval.runner.agent_task',
    '--hidden-import', 'echo_eval.cli',
    '--hidden-import', 'echo_eval.cloud_agent',
    '--add-data', ((Join-Path $repoRoot 'configs/device.yaml.example') + ':configs'),
    '--add-data', ((Join-Path $repoRoot 'configs/packages.yaml') + ':configs'),
    '--add-data', ((Join-Path $repoRoot 'assets/audio/beep_1s.wav') + ':assets/audio'),
    $entry
)

$previousCache = $env:PYINSTALLER_CONFIG_DIR
$env:PYINSTALLER_CONFIG_DIR = Join-Path $buildRoot 'cache'
try {
    & $buildPython -I -m PyInstaller @buildArgs
    if ($LASTEXITCODE -ne 0) { throw 'Windows Agent packaging failed.' }
} finally {
    $env:PYINSTALLER_CONFIG_DIR = $previousCache
}

Write-Host "Built $(Join-Path $dist 'EchoEvalAgent.exe')"
