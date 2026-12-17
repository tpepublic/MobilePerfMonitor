param([string]$PythonExe = $env:IOS_BUILD_PYTHON)

$ErrorActionPreference = 'Stop'
$projectDir = Split-Path -Parent $PSScriptRoot
$buildRoot = $env:MOBILEPERFMONITOR_BUILD_DIR
if (-not $buildRoot) { $buildRoot = Join-Path $env:LOCALAPPDATA 'MobilePerfMonitor' }
$distDir = Join-Path $buildRoot 'dist'
$workDir = Join-Path $buildRoot 'build\ios'
$venvDir = Join-Path $buildRoot '.ios_build'
$entry = Join-Path $projectDir 'src\ios_helper.py'

if (-not $PythonExe) {
    $PythonExe = (Get-Command python -ErrorAction Stop).Source
}
& $PythonExe -c 'import sys; assert sys.version_info >= (3, 10), "Python 3.10+ required"'
if ($LASTEXITCODE -ne 0) { throw 'iOS helper build requires Python 3.10 or newer.' }

$venvPython = Join-Path $venvDir 'Scripts\python.exe'
if (-not (Test-Path -LiteralPath $venvPython)) {
    & $PythonExe -m venv $venvDir
    if ($LASTEXITCODE -ne 0) { throw 'Could not create the iOS build environment.' }
}
& $venvPython -m pip install --disable-pip-version-check 'pymobiledevice3==11.40.3' 'pyinstaller==6.22.3'
if ($LASTEXITCODE -ne 0) { throw 'Could not install iOS build dependencies.' }

$wintun = Join-Path $venvDir 'Lib\site-packages\pytun_pmd3\wintun\bin\amd64\wintun.dll'
if (-not (Test-Path -LiteralPath $wintun)) { throw 'The Wintun DLL is missing from pytun_pmd3.' }
& $venvPython -m PyInstaller --noconfirm --onedir --console --name MyPerfdogIOS `
    --distpath $distDir --workpath $workDir --specpath $workDir `
    --collect-all pymobiledevice3 --collect-all pykdebugparser --copy-metadata pyimg4 `
    --add-binary "$wintun;pytun_pmd3/wintun/bin/amd64" $entry
if ($LASTEXITCODE -ne 0) { throw 'iOS helper packaging failed.' }

Write-Output "Built $distDir\MyPerfdogIOS\MyPerfdogIOS.exe"
