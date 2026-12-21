$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
. (Join-Path $root 'win\login-vault.ps1')

$tmp = Join-Path ([IO.Path]::GetTempPath()) ("bd-vault-test-" + [Guid]::NewGuid().ToString('N'))
$profile = Join-Path $tmp 'profile'
$login = Join-Path $tmp 'login'
$src = @('.codex/auth.json', 'AppData/Roaming/Codex/Network')
New-Item -ItemType Directory -Force -Path (Join-Path $profile '.codex') | Out-Null
New-Item -ItemType Directory -Force -Path (Join-Path $profile 'AppData\Roaming\Codex\Network') | Out-Null
[IO.File]::WriteAllText((Join-Path $profile '.codex\auth.json'), '{"tokens":"dummy-1"}')
[IO.File]::WriteAllText((Join-Path $profile 'AppData\Roaming\Codex\Network\Cookies'), 'cookie-dummy')

try {
    $saved = [int](Save-LoginState -UserName '' -ProfileDir $profile -LoginDir $login -AppId 'codex' -LoginSources $src -SkipAcl)
    if ($saved -ne 2) { throw "save count $saved != 2" }
    $bin = Join-Path $login 'login.bin'
    if (-not (Test-Path $bin)) { throw 'login.bin missing' }
    $raw = [Text.Encoding]::UTF8.GetString([IO.File]::ReadAllBytes($bin))
    if ($raw.Contains('dummy-1') -or $raw.Contains('cookie-dummy')) { throw 'login archive is plaintext' }
    $manifest = Get-Content (Join-Path $login 'manifest.json') -Raw | ConvertFrom-Json
    if ($manifest.files -ne 2 -or $manifest.encrypted -ne 'DPAPI-LocalMachine') { throw 'manifest mismatch' }
    $savedAgain = Save-LoginState -UserName '' -ProfileDir $profile -LoginDir $login -AppId 'codex' -LoginSources $src -SkipAcl
    if ($savedAgain -ne 2) { throw 'replace failed' }
    $hash = (Get-FileHash $bin).Hash
    $locked = [IO.File]::Open((Join-Path $profile '.codex\auth.json'), 'Open', 'ReadWrite', 'None')
    $rejected = $false
    try {
        $null = Save-LoginState -UserName '' -ProfileDir $profile -LoginDir $login -AppId 'codex' -LoginSources $src -SkipAcl
    } catch { $rejected = $true } finally { $locked.Dispose() }
    if (!$rejected -or $hash -ne (Get-FileHash $bin).Hash) { throw 'locked file overwrote snapshot' }

    Remove-Item (Join-Path $profile '.codex\auth.json') -Force
    Remove-Item (Join-Path $profile 'AppData\Roaming\Codex\Network') -Recurse -Force
    $restored = [int](Restore-LoginState -UserName '' -ProfileDir $profile -LoginDir $login -LoginSources $src)
    if ($restored -ne 2) { throw "restore count $restored != 2" }
    if ((Get-Content (Join-Path $profile '.codex\auth.json') -Raw) -ne '{"tokens":"dummy-1"}') { throw 'auth content mismatch' }
    if ((Get-Content (Join-Path $profile 'AppData\Roaming\Codex\Network\Cookies') -Raw) -ne 'cookie-dummy') { throw 'cookie content mismatch' }

    # 已存在的实时登录态优先，不被旧快照覆盖
    [IO.File]::WriteAllText((Join-Path $profile '.codex\auth.json'), '{"tokens":"new-login"}')
    Remove-Item (Join-Path $profile 'AppData\Roaming\Codex\Network') -Recurse -Force
    $restored2 = [int](Restore-LoginState -UserName '' -ProfileDir $profile -LoginDir $login -LoginSources $src)
    if ($restored2 -ne 1) { throw "partial restore count $restored2 != 1" }
    if ((Get-Content (Join-Path $profile '.codex\auth.json') -Raw) -ne '{"tokens":"new-login"}') { throw 'live auth was overwritten' }

    # 退出登录后无凭据时停止：清空旧快照
    Remove-Item (Join-Path $profile '.codex\auth.json') -Force
    Remove-Item (Join-Path $profile 'AppData\Roaming\Codex\Network') -Recurse -Force
    $saved0 = [int](Save-LoginState -UserName '' -ProfileDir $profile -LoginDir $login -AppId 'codex' -LoginSources $src -SkipAcl)
    if ($saved0 -ne 0) { throw "empty save count $saved0 != 0" }
    if (Test-Path $bin) { throw 'stale login.bin kept after logout' }
    Write-Output 'LOGIN_VAULT_OK'
} finally {
    if (Test-Path $tmp) { Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue }
}
