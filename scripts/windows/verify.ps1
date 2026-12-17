function Invoke-WindowsProcess([string]$Program, [string[]]$Arguments, [int]$TimeoutSeconds = 300) {
    $info = [Diagnostics.ProcessStartInfo]::new($Program)
    $info.UseShellExecute = $false
    foreach ($argument in $Arguments) { $info.ArgumentList.Add($argument) }
    $process = [Diagnostics.Process]::Start($info)
    try {
        if (-not $process.WaitForExit(1000 * $TimeoutSeconds)) {
            $process.Kill($true)
            throw "$Program excedeu o limite de tempo."
        }
        if ($process.ExitCode -ne 0) { throw "$Program terminou com código $($process.ExitCode)." }
    } finally { $process.Dispose() }
}

function Test-VaultGramPayload([string]$Payload) {
    $exe = Join-Path $Payload 'vaultgram.exe'
    $savedPath = $env:PATH
    $savedPlatform = $env:QT_QPA_PLATFORM
    try {
        $env:PATH = "$env:SystemRoot\System32;$env:SystemRoot"
        $env:QT_QPA_PLATFORM = 'windows'
        Invoke-WindowsProcess $exe @('--check-package') 45
        $env:QT_QPA_PLATFORM = 'offscreen'
        Invoke-WindowsProcess $exe @('--check-ui') 45
    } finally {
        $env:PATH = $savedPath
        $env:QT_QPA_PLATFORM = $savedPlatform
    }
    Write-Output 'TDLib, FTS5, transporte simulado, plugin Windows e renderização do assistente passaram.'
}

function Test-VaultGramInstaller([string]$Setup, [string]$Stage) {
    $uninstallKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\io.github.i9Yuri.VaultGram_is1'
    if (Test-Path -LiteralPath $uninstallKey) {
        throw 'O teste de instalação requer um usuário de CI sem VaultGram registrado.'
    }
    $installed = Join-Path $Stage 'installed-check'
    $parameters = @('/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', "/DIR=$installed", '/TASKS=desktopicon')
    $sentinels = foreach ($area in @('config', 'data', 'cache')) {
        $folder = Join-Path $env:LOCALAPPDATA "VaultGram/$area"
        [void][IO.Directory]::CreateDirectory($folder)
        $file = Join-Path $folder 'preserve.txt'
        Set-Content -LiteralPath $file -Value 'VaultGram synthetic profile'
        $file
    }
    try {
        Invoke-WindowsProcess $Setup $parameters
        Invoke-WindowsProcess $Setup $parameters
        Test-VaultGramPayload $installed
        foreach ($shortcut in @(
            (Join-Path ([Environment]::GetFolderPath('Programs')) 'VaultGram/VaultGram.lnk'),
            (Join-Path ([Environment]::GetFolderPath('DesktopDirectory')) 'VaultGram.lnk')
        )) {
            if (-not (Test-Path -LiteralPath $shortcut -PathType Leaf)) { throw "Atalho ausente: $shortcut" }
        }
    } finally {
        $uninstaller = Get-ChildItem -LiteralPath $installed -Filter 'unins*.exe' -ErrorAction SilentlyContinue |
            Select-Object -First 1
        if ($uninstaller) {
            Invoke-WindowsProcess $uninstaller.FullName @('/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART')
        }
    }
    if ((Test-Path -LiteralPath $uninstallKey) -or (Test-Path -LiteralPath (Join-Path $installed 'vaultgram.exe'))) {
        throw 'O instalador não removeu seu registro ou executável.'
    }
    foreach ($file in $sentinels) {
        if ((Get-Content -LiteralPath $file) -ne 'VaultGram synthetic profile') {
            throw "O perfil temporário foi alterado: $file"
        }
    }
    Write-Output 'Instalação, reinstalação e desinstalação preservaram os dados temporários.'
}
