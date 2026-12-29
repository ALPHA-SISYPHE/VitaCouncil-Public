param(
    [switch]$ShowLocation
)

$ErrorActionPreference = 'Stop'
$credentialDir = Join-Path ([Environment]::GetFolderPath('LocalApplicationData')) 'VitaCouncil'
$credentialFile = Join-Path $credentialDir 'openai_api_key.dpapi'

if ($ShowLocation) {
    Write-Host "加密密钥位置：$credentialFile"
    Write-Host "是否存在：$(Test-Path -LiteralPath $credentialFile)"
    exit 0
}

Write-Host "请输入 ECNU API Key。输入内容会隐藏，不会写入命令历史或 Git 仓库。"
$secure = Read-Host 'API Key' -AsSecureString
$bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
try {
    $plain = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr)
    if ([string]::IsNullOrWhiteSpace($plain)) {
        throw 'API Key 不能为空。'
    }
    $plain = $plain.Trim()
    if ($plain -notmatch '^[A-Za-z0-9._\-]{16,}$') {
        throw 'API Key 格式无法安全识别，请确认复制的是完整单行密钥。'
    }
    $secure.Dispose()
    $secure = ConvertTo-SecureString $plain -AsPlainText -Force

    if (-not (Test-Path -LiteralPath $credentialDir)) {
        New-Item -ItemType Directory -Path $credentialDir -Force | Out-Null
    }
    $encrypted = ConvertFrom-SecureString $secure
    [IO.File]::WriteAllText($credentialFile, $encrypted, [Text.UTF8Encoding]::new($false))

    # 立刻做一次解密往返校验，不输出密钥内容。
    $checkSecure = ConvertTo-SecureString ([IO.File]::ReadAllText($credentialFile))
    $checkBstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($checkSecure)
    try {
        $checkPlain = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($checkBstr)
        if ($checkPlain -ne $plain) {
            throw '加密保存后的校验失败，请重新运行配置脚本。'
        }
    }
    finally {
        [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($checkBstr)
        $checkSecure.Dispose()
    }

    Write-Host "已使用 Windows DPAPI 加密保存到："
    Write-Host "  $credentialFile"
    Write-Host '该文件绑定当前 Windows 用户，仓库中不保存密钥明文。'
    Write-Host '以后运行：.\scripts\run_fitness_probe.ps1'
}
finally {
    [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
    $secure.Dispose()
}