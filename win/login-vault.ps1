# BuddyDock 登录态归档：压缩隔离用户登录凭据并用本机 DPAPI 加密保存，启动时按需恢复。
# 由 win/l2.ps1 点源加载；也可单独点源用于测试（ProfileDir 可注入）。
Add-Type -AssemblyName System.Security -ErrorAction SilentlyContinue

function Copy-FileShared {
    param([string]$Source, [string]$Destination)
    $dir = Split-Path -Parent $Destination
    if (-not (Test-Path -LiteralPath $dir)) {
        New-Item -ItemType Directory -Force -Path $dir | Out-Null
    }
    $in = [IO.File]::Open($Source, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::ReadWrite)
    try {
        $out = [IO.File]::Create($Destination)
        try { $in.CopyTo($out) } finally { $out.Close() }
    } finally {
        $in.Close()
    }
}

function Get-ProfileDirectory {
    param([string]$UserName)
    return (Join-Path $env:SystemDrive ("Users\" + $UserName))
}

function Grant-UserAccess {
    param([string]$Path, [string]$UserName, [string]$Rights = '(OI)(CI)F')
    if (-not (Test-Path -LiteralPath $Path)) { return }
    $grant = "$env:COMPUTERNAME\${UserName}:$Rights"
    & icacls.exe $Path /grant $grant /T /C /Q | Out-Null
    $global:LASTEXITCODE = 0
}

function Save-LoginState {
    # 收集隔离用户的登录凭据文件，压缩后用本机 DPAPI 加密归档。返回保存的文件数。
    param(
        [string]$UserName,
        [string]$LoginDir,
        [string]$AppId,
        $LoginSources,
        [string]$ProfileDir = '',
        [switch]$SkipAcl
    )
    $ProgressPreference = 'SilentlyContinue'
    if (-not $ProfileDir) { $ProfileDir = Get-ProfileDirectory -UserName $UserName }
    if (-not (Test-Path -LiteralPath $ProfileDir)) { return 0 }

    $stage = Join-Path ([IO.Path]::GetTempPath()) ("buddydock-login-" + [Guid]::NewGuid().ToString('N'))
    $zip = $stage + ".zip"
    New-Item -ItemType Directory -Force -Path $stage | Out-Null
    $count = 0
    try {
        foreach ($relRaw in @($LoginSources)) {
            $rel = ([string]$relRaw).Trim().TrimStart('\').Replace('/', '\').TrimEnd('\')
            if (-not $rel) { continue }
            $src = Join-Path $ProfileDir $rel
            if (Test-Path -LiteralPath $src -PathType Leaf) {
                Copy-FileShared -Source $src -Destination (Join-Path $stage $rel)
                $count++
            } elseif (Test-Path -LiteralPath $src -PathType Container) {
                $files = Get-ChildItem -LiteralPath $src -Recurse -File -Force -ErrorAction Stop
                foreach ($f in $files) {
                    $relFile = $f.FullName.Substring($ProfileDir.Length).TrimStart('\')
                    Copy-FileShared -Source $f.FullName -Destination (Join-Path $stage $relFile)
                    $count++
                }
            }
        }

        if (-not (Test-Path -LiteralPath $LoginDir)) {
            New-Item -ItemType Directory -Force -Path $LoginDir | Out-Null
        }
        $bin = Join-Path $LoginDir 'login.bin'
        $manifestPath = Join-Path $LoginDir 'manifest.json'
        if ($count -eq 0) {
            if (Test-Path -LiteralPath $bin) { Remove-Item -LiteralPath $bin -Force -ErrorAction Stop }
            $emptyManifest = @{ savedAt = $null; appId = $AppId; files = 0; encrypted = 'DPAPI-LocalMachine' } |
                ConvertTo-Json -Compress
            [IO.File]::WriteAllText($manifestPath, $emptyManifest, (New-Object Text.UTF8Encoding($false)))
            return 0
        }

        Add-Type -AssemblyName System.IO.Compression.FileSystem -ErrorAction SilentlyContinue
        if (Test-Path -LiteralPath $zip) { Remove-Item -LiteralPath $zip -Force }
        Compress-Archive -Path (Join-Path $stage '*') -DestinationPath $zip -Force
        $bytes = [IO.File]::ReadAllBytes($zip)
        $blob = [Security.Cryptography.ProtectedData]::Protect(
            $bytes, $null, [Security.Cryptography.DataProtectionScope]::LocalMachine)
        if (-not $SkipAcl) {
            & icacls.exe $LoginDir /inheritance:r /grant:r '*S-1-5-18:(OI)(CI)F' '*S-1-5-32-544:(OI)(CI)F' /Q | Out-Null
            if ($LASTEXITCODE -ne 0) { throw '无法设置登录存档目录权限' }
        }
        $pending = Join-Path $LoginDir ([guid]::NewGuid().ToString('N') + '.tmp')
        try {
            [IO.File]::WriteAllBytes($pending, $blob)
            if ([IO.File]::Exists($bin)) {
                [IO.File]::Replace($pending, $bin, [NullString]::Value)
            } else {
                [IO.File]::Move($pending, $bin)
            }
        } finally {
            if ([IO.File]::Exists($pending)) { [IO.File]::Delete($pending) }
        }

        $manifest = @{
            savedAt = (Get-Date).ToString('o')
            appId = $AppId
            files = $count
            sources = @($LoginSources)
            encrypted = 'DPAPI-LocalMachine'
        } | ConvertTo-Json -Depth 4 -Compress
        [IO.File]::WriteAllText($manifestPath, $manifest, (New-Object Text.UTF8Encoding($false)))
        return $count
    } finally {
        if (Test-Path -LiteralPath $stage) { Remove-Item -LiteralPath $stage -Recurse -Force -ErrorAction SilentlyContinue }
        if (Test-Path -LiteralPath $zip) { Remove-Item -LiteralPath $zip -Force -ErrorAction SilentlyContinue }
    }
}

function Restore-LoginState {
    # 启动前恢复缺失的登录凭据文件；已存在的实时文件优先，不覆盖用户新登录或退出后的状态。返回恢复的文件数。
    param(
        [string]$UserName,
        [string]$LoginDir,
        $LoginSources,
        [string]$ProfileDir = ''
    )
    $bin = Join-Path $LoginDir 'login.bin'
    if (-not (Test-Path -LiteralPath $bin)) { return 0 }
    if (-not $ProfileDir) { $ProfileDir = Get-ProfileDirectory -UserName $UserName }

    if (-not (Test-Path -LiteralPath $ProfileDir)) {
        New-Item -ItemType Directory -Force -Path $ProfileDir | Out-Null
        if ($env:COMPUTERNAME) { Grant-UserAccess -Path $ProfileDir -UserName $UserName }
    }

    $stage = Join-Path ([IO.Path]::GetTempPath()) ("buddydock-login-restore-" + [Guid]::NewGuid().ToString('N'))
    $zip = $stage + ".zip"
    New-Item -ItemType Directory -Force -Path $stage | Out-Null
    $restored = 0
    try {
        $blob = [IO.File]::ReadAllBytes($bin)
        $bytes = [Security.Cryptography.ProtectedData]::Unprotect(
            $blob, $null, [Security.Cryptography.DataProtectionScope]::LocalMachine)
        [IO.File]::WriteAllBytes($zip, $bytes)
        Add-Type -AssemblyName System.IO.Compression.FileSystem -ErrorAction SilentlyContinue
        Expand-Archive -Path $zip -DestinationPath $stage -Force

        $allowed = @()
        foreach ($relRaw in @($LoginSources)) {
            $rel = ([string]$relRaw).Trim().TrimStart('\').Replace('/', '\').TrimEnd('\')
            if ($rel) { $allowed += $rel }
        }
        $files = Get-ChildItem -LiteralPath $stage -Recurse -File -Force -ErrorAction SilentlyContinue
        foreach ($f in $files) {
            $rel = $f.FullName.Substring($stage.Length).TrimStart('\')
            $ok = $false
            foreach ($a in $allowed) {
                if ($rel -ieq $a -or $rel.StartsWith(($a + '\'), [StringComparison]::OrdinalIgnoreCase)) {
                    $ok = $true
                    break
                }
            }
            if (-not $ok) { continue }
            $dst = Join-Path $ProfileDir $rel
            if (Test-Path -LiteralPath $dst) { continue }
            $parent = Split-Path -Parent $dst
            if (-not (Test-Path -LiteralPath $parent)) {
                New-Item -ItemType Directory -Force -Path $parent | Out-Null
            }
            Copy-Item -LiteralPath $f.FullName -Destination $dst -Force
            $restored++
        }

        if ($restored -gt 0 -and $UserName) {
            foreach ($a in $allowed) {
                $top = $a
                if ($a -imatch '^AppData\\Roaming\\([^\\]+)') {
                    $top = "AppData\Roaming\" + $Matches[1]
                } else {
                    $top = ($a -split '\\')[0]
                }
                $grantPath = Join-Path $ProfileDir $top
                Grant-UserAccess -Path $grantPath -UserName $UserName
            }
        }
        return $restored
    } finally {
        if (Test-Path -LiteralPath $stage) { Remove-Item -LiteralPath $stage -Recurse -Force -ErrorAction SilentlyContinue }
        if (Test-Path -LiteralPath $zip) { Remove-Item -LiteralPath $zip -Force -ErrorAction SilentlyContinue }
    }
}
