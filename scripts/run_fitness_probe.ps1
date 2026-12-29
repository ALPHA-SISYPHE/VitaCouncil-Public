$ErrorActionPreference = 'Stop'
$repoRoot = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $repoRoot

$credentialFile = Join-Path (Join-Path ([Environment]::GetFolderPath('LocalApplicationData')) 'VitaCouncil') 'openai_api_key.dpapi'
$previousKey = [Environment]::GetEnvironmentVariable('OPENAI_API_KEY', 'Process')
$previousBase = [Environment]::GetEnvironmentVariable('OPENAI_BASE_URL', 'Process')
$previousModel = [Environment]::GetEnvironmentVariable('OPENAI_MODEL', 'Process')
$secure = $null
$bstr = [IntPtr]::Zero
$exitCode = 0

try {
    # 优先使用 Windows DPAPI 加密文件；没有时，让 Python 探针自动读取项目根目录 APIkey.txt
    if (Test-Path -LiteralPath $credentialFile) {
        $encrypted = [IO.File]::ReadAllText($credentialFile, [Text.Encoding]::UTF8)
        $secure = ConvertTo-SecureString $encrypted
        $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
        $env:OPENAI_API_KEY = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr)
    }

    if ([string]::IsNullOrWhiteSpace($env:OPENAI_BASE_URL)) {
        $env:OPENAI_BASE_URL = 'https://chat.ecnu.edu.cn/open/api/v1'
    }
    if ([string]::IsNullOrWhiteSpace($env:OPENAI_MODEL)) {
        $env:OPENAI_MODEL = 'ecnu-max'
    }

    $venvPython = Join-Path $repoRoot '.venv\Scripts\python.exe'
    $python = if (Test-Path -LiteralPath $venvPython) { $venvPython } else { 'python' }
    & $python -m examples.fitness_live_probe @args
    $exitCode = $LASTEXITCODE
}
finally {
    if ($bstr -ne [IntPtr]::Zero) {
        [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
    }
    if ($null -ne $secure) {
        $secure.Dispose()
    }
    foreach ($entry in @(
        @('OPENAI_API_KEY', $previousKey),
        @('OPENAI_BASE_URL', $previousBase),
        @('OPENAI_MODEL', $previousModel)
    )) {
        if ($null -eq $entry[1]) {
            Remove-Item -Path "Env:$($entry[0])" -ErrorAction SilentlyContinue
        }
        else {
            [Environment]::SetEnvironmentVariable($entry[0], $entry[1], 'Process')
        }
    }
}

exit $exitCode