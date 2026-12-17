#Requires -Version 7.2
[CmdletBinding()]
param(
    [ValidateRange(1, 32)][int]$Jobs = 2,
    [string]$WorkRoot,
    [switch]$VerifyInstaller
)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
if (-not $IsWindows -or [Runtime.InteropServices.RuntimeInformation]::ProcessArchitecture -ne 'X64') {
    throw 'Execute o build com PowerShell x64 no Windows nativo.'
}

$project = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$windows = Join-Path $PSScriptRoot 'windows'
$dist = Join-Path $project 'dist'
if (-not $WorkRoot) { $WorkRoot = Join-Path $dist '.build-windows' }
$work = [IO.Path]::GetFullPath($WorkRoot)
$downloads = Join-Path $work 'downloads'
[void][IO.Directory]::CreateDirectory($downloads)

function Invoke-Checked([string]$Program, [string[]]$Arguments) {
    & $Program @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$Program terminou com código $LASTEXITCODE." }
}

function Get-CheckedDownload([string]$Name, [string]$Sha256, [string]$Url) {
    $path = Join-Path $downloads $Name
    if (-not (Test-Path -LiteralPath $path) -or (Get-FileHash -LiteralPath $path).Hash -ne $Sha256) {
        Invoke-WebRequest -Uri $Url -OutFile "$path.part"
        if ((Get-FileHash -LiteralPath "$path.part").Hash -ne $Sha256) {
            throw "SHA-256 incorreto para $Name."
        }
        Move-Item -LiteralPath "$path.part" -Destination $path -Force
    }
    return $path
}

function Expand-Source([string]$Archive, [string]$Destination, [int]$Strip = 0) {
    $ready = Join-Path $Destination '.vaultgram-ready'
    if (-not (Test-Path -LiteralPath $ready)) {
        [void][IO.Directory]::CreateDirectory($Destination)
        Invoke-Checked 'tar.exe' @('-xf', $Archive, '-C', $Destination, '--strip-components', "$Strip")
        New-Item -Path $ready -ItemType File -Force | Out-Null
    }
}

. (Join-Path $windows 'verify.ps1')
$env:VCPKG_DISABLE_METRICS = '1'
$env:PYTHONHASHSEED = '0'
$env:SOURCE_DATE_EPOCH = '1797465600'
$env:PYTEST_DISABLE_PLUGIN_AUTOLOAD = '1'
$env:PYTHONPATH = $null
$env:PYTHONHOME = $null
$env:QT_PLUGIN_PATH = $null
$env:QT_QPA_PLATFORM_PLUGIN_PATH = $null
$env:VAULTGRAM_TDJSON_PATH = $null

$locked = @{}
foreach ($line in Get-Content -LiteralPath (Join-Path $windows 'sources.lock')) {
    $file, $digest, $url = $line -split ' ', 3
    $locked[$file] = Get-CheckedDownload $file $digest $url
}
$pythonRoot = Join-Path $work 'cpython-3.14.10'
$td = Join-Path $work 'td-13dc0eb'
$vcpkg = Join-Path $work 'vcpkg-2026.10.16'
Expand-Source $locked['cpython-3.14.10-win-x64.tar.gz'] $pythonRoot 1
Expand-Source $locked['td-13dc0eb.tar.gz'] $td 1
Expand-Source $locked['vcpkg-2026.10.16.tar.gz'] $vcpkg 1
$python = Join-Path $pythonRoot 'python.exe'
Invoke-Checked $python @(
    '-m', 'pip', 'install', '--index-url', 'https://pypi.org/simple', '--only-binary=:all:',
    '--require-hashes', '--no-deps', '--force-reinstall', '-r', (Join-Path $windows 'requirements.txt')
)
$cmake = Join-Path $work 'cmake-3.31.10-windows-x86_64/bin/cmake.exe'
if (-not (Test-Path -LiteralPath $cmake)) {
    Expand-Archive -Path $locked['cmake-3.31.10-windows-x86_64.zip'] -DestinationPath $work -Force
}
$inno = Join-Path $work 'inno-6.7.1'
$iscc = Join-Path $inno 'ISCC.exe'
# Só esta pasta recém-criada alimenta o instalador.
$stage = Join-Path $work ("stage-" + [Guid]::NewGuid().ToString('N'))
[void][IO.Directory]::CreateDirectory($stage)
$originalProfile = $env:LOCALAPPDATA
try {
    $env:LOCALAPPDATA = Join-Path $stage 'profile'
    [void][IO.Directory]::CreateDirectory($env:LOCALAPPDATA)
    $env:QT_QPA_PLATFORM = 'offscreen'
    $nativeReport = Join-Path $stage 'native-tests.xml'
    Invoke-Checked $python @('-m', 'pytest', '-q', (Join-Path $project 'tests/test_platform.py'),
        '-k', 'windows_native', "--junitxml=$nativeReport")
    $cases = @(([xml](Get-Content -Raw -LiteralPath $nativeReport)).SelectNodes('//testcase'))
    if ($cases.Count -ne 5 -or ($cases | Where-Object { $_.SelectSingleNode('skipped|failure|error') })) {
        throw 'Os cinco testes nativos Windows precisam passar.'
    }

    if (-not (Test-Path -LiteralPath $iscc)) {
        Invoke-WindowsProcess $locked['innosetup-6.7.1.exe'] @(
            '/CURRENTUSER', '/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', "/DIR=$inno"
        )
    }

    $env:VCPKG_ROOT = $vcpkg
    $vcpkgExe = Join-Path $vcpkg 'vcpkg.exe'
    if (-not (Test-Path -LiteralPath $vcpkgExe)) {
        Invoke-Checked (Join-Path $vcpkg 'bootstrap-vcpkg.bat') @('-disableMetrics')
    }
    Invoke-Checked $vcpkgExe @('install', '--classic', 'openssl:x64-windows-static', 'zlib:x64-windows-static', 'gperf:x64-windows')
    $gperf = Join-Path $vcpkg 'installed/x64-windows/tools/gperf/gperf.exe'
    Invoke-Checked $gperf @('--version')
    $tdBuild = Join-Path $work 'td-build'
    $toolchain = Join-Path $vcpkg 'scripts/buildsystems/vcpkg.cmake'

    Invoke-Checked $cmake @(
        '-S', $td, '-B', $tdBuild, '-G', 'Visual Studio 17 2022', '-A', 'x64', '-T', 'v143,version=14.44',
        "-DCMAKE_TOOLCHAIN_FILE=$toolchain", '-DVCPKG_TARGET_TRIPLET=x64-windows-static',
        '-DCMAKE_POLICY_DEFAULT_CMP0091=NEW', '-DCMAKE_MSVC_RUNTIME_LIBRARY=MultiThreaded',
        '-DTD_ENABLE_MULTI_PROCESSOR_COMPILATION=ON',
        "-DGPERF_EXECUTABLE:FILEPATH=$gperf"
    )
    Invoke-Checked $cmake @('--build', $tdBuild, '--config', 'Release', '--target', 'tdjson', '--parallel', "$Jobs")

    $version = & $python -c "import sys, tomllib; print(tomllib.load(open(sys.argv[1], 'rb'))['project']['version'])" (Join-Path $project 'pyproject.toml')
    if ($LASTEXITCODE -ne 0 -or $version -notmatch '^\d+\.\d+\.\d+$') { throw 'Versão inválida para o instalador.' }
    $icon = Join-Path $stage 'vaultgram.ico'
    $assets = Join-Path $windows 'package_assets.py'
    Invoke-Checked $python @($assets, 'icon', (Join-Path $project 'src/vaultgram/ui/assets/vaultgram.svg'), $icon)
    Push-Location $stage
    try {
        Invoke-Checked $python @('-m', 'PyInstaller', '--noconfirm', (Join-Path $windows 'vaultgram.spec'))
    } finally { Pop-Location }

    $payload = Join-Path $stage 'dist/vaultgram'
    [void][IO.Directory]::CreateDirectory((Join-Path $payload 'lib'))
    Copy-Item -LiteralPath (Join-Path $tdBuild 'Release/tdjson.dll') -Destination (Join-Path $payload 'lib')
    $site = Join-Path $pythonRoot 'Lib/site-packages'
    # CRT app-local do wheel Qt, independente do runtime instalado no host.
    foreach ($dll in @('concrt140.dll', 'msvcp140.dll', 'msvcp140_1.dll', 'msvcp140_2.dll',
        'msvcp140_codecvt_ids.dll', 'vcruntime140.dll', 'vcruntime140_1.dll')) {
        Copy-Item -LiteralPath (Join-Path $site "PySide6/$dll") -Destination (Join-Path $payload "_internal/$dll")
    }

    $doc = Join-Path $payload 'licenses'
    [void][IO.Directory]::CreateDirectory($doc)
    Copy-Item -LiteralPath (Join-Path $project 'LICENSE'), (Join-Path $windows 'THIRD-PARTY.md') -Destination $payload
    Copy-Item -LiteralPath $locked['Inno-Setup-LICENSE.txt'] -Destination $doc
    Copy-Item -LiteralPath (Join-Path $pythonRoot 'LICENSE.txt') -Destination (Join-Path $doc 'CPython.txt')
    Copy-Item -LiteralPath (Join-Path $td 'LICENSE_1_0.txt') -Destination (Join-Path $doc 'TDLib.txt')
    Copy-Item -LiteralPath (Join-Path $site 'pyinstaller-6.19.0.dist-info/licenses/COPYING.txt') -Destination (Join-Path $doc 'PyInstaller.txt')
    foreach ($port in @('openssl','zlib')) {
        Copy-Item -LiteralPath (Join-Path $vcpkg "installed/x64-windows-static/share/$port/copyright") -Destination (Join-Path $doc "$port.txt")
    }
    foreach ($wheel in @('pyside6_essentials','shiboken6')) {
        Get-ChildItem -Path (Join-Path $site "$wheel-6.12.1.dist-info/sboms/*.spdx.json") |
            Copy-Item -Destination $doc
    }
    $noticeArchives = foreach ($line in Get-Content -LiteralPath (Join-Path $PSScriptRoot 'appimage/notices.lock')) {
        $name, $hash, $url = $line -split ' ', 3
        if ($name -in @('qtbase.tar.gz','qtsvg.tar.gz','pyside.tar.gz','python.tar.gz')) {
            Get-CheckedDownload $name $hash $url
        }
    }
    Invoke-Checked $python (@($assets, 'notices', $doc) + $noticeArchives)
    Invoke-Checked $python @($assets, 'audit', $payload)
    Test-VaultGramPayload $payload

    $output = Join-Path $stage 'output'
    [void][IO.Directory]::CreateDirectory($output)
    Invoke-Checked $iscc @("/DVersion=$version", "/DOutputDir=$output", "/DPayload=$payload",
        "/DIconPath=$icon", (Join-Path $windows 'vaultgram.iss'))
    $name = "VaultGram-$version-windows-x64-setup.exe"
    $setup = Join-Path $output $name
    if ($VerifyInstaller) { Test-VaultGramInstaller $setup $stage }
    $hash = (Get-FileHash -LiteralPath $setup -Algorithm SHA256).Hash.ToLowerInvariant()
    [IO.File]::WriteAllText("$setup.sha256", "$hash  $name" + [char]10, [Text.Encoding]::ASCII)
    [void][IO.Directory]::CreateDirectory($dist)
    Move-Item -LiteralPath $setup, "$setup.sha256" -Destination $dist -Force
    Write-Output (Join-Path $dist $name)
} finally {
    $env:LOCALAPPDATA = $originalProfile
}
